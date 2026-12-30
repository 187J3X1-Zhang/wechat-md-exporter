"""Windows 微信 4.x（Weixin.exe）本地数据库探测、密钥提取与多模态资源索引模块。

完全只读，不修改微信任何进程内存或原始数据库文件，不将明文密钥写入用户目录；
解密后的临时 SQLite 数据库仅存放在系统临时目录，会话关闭时自动清理。
"""

from __future__ import annotations

import ctypes
import datetime
import glob
import hashlib
import os
import re
import shutil
import sqlite3
import struct
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional, Tuple

from .crypto import (
    AES256CBCDecryptor,
    PAGE_SZ,
    decrypt_sqlcipher4_page,
    derive_sqlcipher4_mac_key,
    verify_sqlcipher4_key,
    verify_sqlcipher4_page_hmac,
)
from .media import DAT_V2_MAGIC, derive_v2_image_keys
from .parser import extract_protobuf_nested_str, iter_protobuf_fields

WAL_HEADER_SZ = 32
WAL_FRAME_SZ = 4120

CONFIG_CIPHER_NAME = b"com.Tencent.WCDB.Config.Cipher"
CONFIG_XOR_MASK = bytes.fromhex(
    "d2c7442458020000004889442450488b"
    "450048844c2448488944254048584c24"
)
HEX_LITERAL_RE = re.compile(rb"[xX]'([0-9a-fA-F]{64,192})'")

SYSTEM_USERNAMES = {
    "weixin",
    "filehelper",
    "fmessage",
    "qmessage",
    "qqmail",
    "newsapp",
    "mphelper",
    "notifymessage",
    "brandsessionholder",
    "brandservicesessionholder",
    "floatbottle",
    "shakeapp",
    "medianote",
    "qbrowser",
    "tmessage",
    "lbsapp",
    "weibo",
    "qqsync",
    "feedsapp",
    "blogapp",
    "masssendapp",
    "voiceinputapp",
    "linkedinplugin",
    "facebookapp",
    "qqfriend",
    "officialaccounts",
    "service_officialaccounts",
}


if sys.platform == "win32":
    import ctypes.wintypes as wt

    class _MBI(ctypes.Structure):
        _fields_ = [
            ("BaseAddress", ctypes.c_void_p),
            ("AllocationBase", ctypes.c_void_p),
            ("AllocationProtect", wt.DWORD),
            ("__align1", wt.DWORD),
            ("RegionSize", ctypes.c_size_t),
            ("State", wt.DWORD),
            ("Protect", wt.DWORD),
            ("Type", wt.DWORD),
            ("__align2", wt.DWORD),
        ]

    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _k32.OpenProcess.restype = wt.HANDLE
    _k32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
    _k32.VirtualQueryEx.argtypes = [
        wt.HANDLE, ctypes.c_void_p, ctypes.POINTER(_MBI), ctypes.c_size_t,
    ]
    _k32.VirtualQueryEx.restype = ctypes.c_size_t
    _k32.ReadProcessMemory.argtypes = [
        wt.HANDLE, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t,
        ctypes.POINTER(ctypes.c_size_t),
    ]
    _k32.ReadProcessMemory.restype = wt.BOOL
    _k32.CloseHandle.argtypes = [wt.HANDLE]


@dataclass
class ChatSummary:
    username: str
    md5: str
    display_name: str
    remark: str
    nick_name: str
    category: str  # private | group | openim | system
    message_count: int
    first_ts: int
    last_ts: int
    first_date: str
    last_date: str

    def to_dict(self) -> dict:
        return {
            "username": self.username,
            "md5": self.md5,
            "display_name": self.display_name,
            "remark": self.remark,
            "nick_name": self.nick_name,
            "category": self.category,
            "message_count": self.message_count,
            "first_ts": self.first_ts,
            "last_ts": self.last_ts,
            "first_date": self.first_date,
            "last_date": self.last_date,
        }


@dataclass
class RawMessage:
    local_id: int
    server_id: int
    local_type: int
    sender_wxid: str
    create_time: int
    message_content: object
    compress_content: object
    packed_info_data: Optional[bytes] = None


def classify_username(username: str) -> str:
    if not username:
        return "system"
    if username.endswith("@chatroom"):
        return "group"
    if "@openim" in username:
        return "openim"
    if username.startswith("gh_") or username in SYSTEM_USERNAMES:
        return "system"
    return "private"


def parse_chatroom_member_nicks(ext_buffer: Optional[bytes]) -> Dict[str, str]:
    """解析 contact.db 中 chat_room.ext_buffer 的群成员群昵称映射 {wxid: group_nick}。"""
    if not ext_buffer:
        return {}
    raw = bytes(ext_buffer) if not isinstance(ext_buffer, bytes) else ext_buffer
    nicks: Dict[str, str] = {}
    for fnum, wtype, val in iter_protobuf_fields(raw):
        if fnum != 1 or wtype != 2 or not isinstance(val, bytes):
            continue
        member_wxid = ""
        group_nick = ""
        for sfnum, swtype, sval in iter_protobuf_fields(val):
            if swtype != 2 or not isinstance(sval, bytes):
                continue
            if sfnum == 1:
                member_wxid = sval.decode("utf-8", "replace").strip()
            elif sfnum == 2:
                group_nick = sval.decode("utf-8", "replace").strip()
        if member_wxid and group_nick:
            nicks[member_wxid] = group_nick
    return nicks


def find_weixin_pids() -> List[int]:
    """查找运行中的 Weixin.exe 进程，按内存占用降序排列（主进程优先扫描）。"""
    if sys.platform != "win32":
        return []
    r = subprocess.run(
        ["tasklist", "/FI", "IMAGENAME eq Weixin.exe", "/FO", "CSV", "/NH"],
        capture_output=True, text=True, encoding="gbk", errors="replace",
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    entries: List[Tuple[int, int]] = []
    for line in (r.stdout or "").strip().splitlines():
        parts = line.strip('"').split('","')
        if len(parts) >= 2 and parts[1].isdigit():
            pid = int(parts[1])
            mem_kb = 0
            if len(parts) >= 5:
                digits = re.sub(r"\D", "", parts[4])
                if digits:
                    mem_kb = int(digits)
            entries.append((mem_kb, pid))
    entries.sort(key=lambda x: x[0], reverse=True)
    return [pid for _, pid in entries]


def detect_db_storages() -> List[dict]:
    """扫描本机所有微信 4.x 账号数据库目录，按最近活跃时间降序返回。"""
    appdata = os.environ.get("APPDATA", "")
    config_dir = os.path.join(appdata, "Tencent", "xwechat", "config")
    roots: List[str] = []
    if os.path.isdir(config_dir):
        for ini in glob.glob(os.path.join(config_dir, "*.ini")):
            for enc in ("utf-8", "gbk"):
                try:
                    with open(ini, "r", encoding=enc) as f:
                        val = f.read(1024).strip()
                    if val and os.path.isdir(val) and val not in roots:
                        roots.append(val)
                    break
                except UnicodeDecodeError:
                    continue
    for fallback in (
        os.path.expanduser("~"),
        os.path.join(os.path.expanduser("~"), "Documents"),
    ):
        if os.path.isdir(fallback) and fallback not in roots:
            roots.append(fallback)

    found: List[dict] = []
    seen = set()
    for root in roots:
        for db_dir in glob.glob(os.path.join(root, "xwechat_files", "*", "db_storage")):
            norm = os.path.normcase(os.path.abspath(db_dir))
            if norm in seen or not os.path.isdir(db_dir):
                continue
            seen.add(norm)
            acct = os.path.basename(os.path.dirname(db_dir))
            recent = max(
                (
                    os.path.getmtime(os.path.join(r, fn))
                    for r, _, fns in os.walk(db_dir)
                    for fn in fns
                    if fn.endswith(".db")
                ),
                default=0.0,
            )
            found.append({
                "db_dir": os.path.abspath(db_dir),
                "account": acct,
                "wxid": re.sub(r"_\w{4}$", "", acct),
                "mtime": recent,
            })
    found.sort(key=lambda x: x["mtime"], reverse=True)
    return found


def auto_detect_db_storage() -> Tuple[str, str]:
    items = detect_db_storages()
    if not items:
        raise RuntimeError(
            "未自动检测到微信 4.x 数据库目录（xwechat_files/*/db_storage），请手动指定 db_storage 路径。"
        )
    return items[0]["db_dir"], items[0]["account"]


def extract_db_keys(
    db_dir: str,
    rel_paths: List[str],
    optional_rel_paths: Optional[List[str]] = None,
) -> Dict[str, bytes]:
    """从运行中的 Weixin.exe 进程只读扫描 WCDB Config.Cipher 对象获取各库独立密钥。

    rel_paths 中的必需库若未全部提取会抛出 RuntimeError；
    optional_rel_paths（如 media_*.db、hardlink.db）在同一次扫描中顺带提取，缺失不会阻断主流程。
    """
    if sys.platform != "win32":
        raise RuntimeError("当前实时解密功能仅支持 Windows 平台微信 4.x（Weixin.exe）。")

    required_set = set(rel_paths)
    all_targets = list(rel_paths) + [
        r for r in (optional_rel_paths or []) if r not in required_set
    ]

    db_page1: Dict[str, bytes] = {}
    for rel in all_targets:
        p = os.path.join(db_dir, rel)
        if not os.path.isfile(p):
            continue
        with open(p, "rb") as f:
            p1 = f.read(PAGE_SZ)
        if len(p1) == PAGE_SZ:
            db_page1[rel] = p1

    pids = find_weixin_pids()
    if not pids:
        raise RuntimeError("未检测到正在运行的微信 4.x（Weixin.exe），请先登录电脑版微信后重试。")

    keys: Dict[str, bytes] = {}
    tested = set()
    open_failed = 0

    for pid in pids:
        if len(keys) == len(db_page1):
            break
        h = _k32.OpenProcess(0x0410, False, pid)
        if not h:
            open_failed += 1
            continue
        try:
            def read_mem(addr: int, sz: int) -> Optional[bytes]:
                buf = ctypes.create_string_buffer(sz)
                n = ctypes.c_size_t(0)
                if _k32.ReadProcessMemory(h, ctypes.c_void_p(addr), buf, sz, ctypes.byref(n)) and n.value:
                    return buf.raw[:n.value]
                return None

            regions: List[Tuple[int, int]] = []
            addr = 0
            while True:
                mbi = _MBI()
                if not _k32.VirtualQueryEx(h, ctypes.c_void_p(addr), ctypes.byref(mbi), ctypes.sizeof(mbi)):
                    break
                if (
                    mbi.State == 0x1000
                    and ((mbi.Protect & 0xFF) & 0xE6)
                    and not (mbi.Protect & 0x100)
                    and 0 < mbi.RegionSize < 500 * 1024 * 1024
                ):
                    regions.append((mbi.BaseAddress or 0, mbi.RegionSize))
                nxt = (mbi.BaseAddress or 0) + mbi.RegionSize
                if nxt <= addr:
                    break
                addr = nxt

            needles: List[int] = []
            for base_a, sz in regions:
                data = read_mem(base_a, sz)
                if not data:
                    continue
                pos = data.find(CONFIG_CIPHER_NAME)
                while pos >= 0:
                    needles.append(base_a + pos)
                    pos = data.find(CONFIG_CIPHER_NAME, pos + 1)

            if not needles:
                continue

            pairs = [
                struct.pack("<Q", a) + struct.pack("<Q", len(CONFIG_CIPHER_NAME))
                for a in needles
            ]

            for base_a, sz in regions:
                if len(keys) == len(db_page1):
                    break
                data = read_mem(base_a, sz)
                if not data:
                    continue
                for pair in pairs:
                    pos = data.find(pair)
                    while pos >= 0:
                        qaddr = base_a + pos
                        node = read_mem(qaddr - 0x10, 0x50)
                        if node and len(node) >= 0x40:
                            cfg_ptr = struct.unpack_from("<Q", node, 0x28)[0]
                            if 0x10000 <= cfg_ptr < 0x800000000000:
                                obj = read_mem(cfg_ptr + 0x88, 0x28)
                                if obj and len(obj) >= 0x18:
                                    dptr = struct.unpack_from("<Q", obj, 0x8)[0]
                                    dlen = struct.unpack_from("<Q", obj, 0x10)[0]
                                    if 0 < dlen <= 1024 and 0x10000 <= dptr < 0x800000000000:
                                        blob = read_mem(dptr, int(dlen))
                                        if blob and len(blob) == dlen:
                                            decoded = bytes(
                                                v ^ CONFIG_XOR_MASK[i % len(CONFIG_XOR_MASK)]
                                                for i, v in enumerate(blob)
                                            )
                                            for m in HEX_LITERAL_RE.finditer(decoded):
                                                run = m.group(1).decode("ascii").lower()
                                                cand = bytes.fromhex(run[:64])
                                                if cand in tested:
                                                    continue
                                                tested.add(cand)
                                                explicit = bytes.fromhex(run[64:96]) if len(run) >= 96 else None
                                                for rel, p1 in db_page1.items():
                                                    if rel in keys:
                                                        continue
                                                    if verify_sqlcipher4_key(cand, p1):
                                                        keys[rel] = cand
                                                        break
                                                    if explicit and verify_sqlcipher4_key(cand, p1, salt=explicit):
                                                        keys[rel] = cand + explicit
                                                        break
                        pos = data.find(pair, pos + 1)
        finally:
            _k32.CloseHandle(h)

    missing_required = [r for r in rel_paths if r in db_page1 and r not in keys]
    if missing_required:
        hint = (
            "（检测到微信进程拒绝只读访问，如微信以管理员身份运行，请同样以管理员身份启动本工具）"
            if open_failed
            else "（请确认微信已处于登录状态且选择了正确的账号目录）"
        )
        raise RuntimeError(f"未能提取全部数据库密钥（缺失：{', '.join(missing_required)}）{hint}")
    return keys


def quick_check_sqlite(path: str) -> bool:
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            rows = conn.execute("PRAGMA quick_check").fetchall()
        finally:
            conn.close()
        saw_ok = False
        for r in rows:
            for line in str(r[0]).splitlines():
                line = line.strip()
                if not line or line.startswith("*** in database main ***"):
                    continue
                if line == "ok" or re.match(r"^Page \d+(?::| is) never used$", line):
                    saw_ok = True
                    continue
                return False
        return saw_ok
    except sqlite3.Error:
        return False


def decrypt_db_with_wal(src: str, dst: str, key: bytes) -> int:
    """解密单个 SQLCipher 4 数据库并基于逐页 HMAC-SHA512 精确合并已提交 WAL 帧，返回合并帧数。"""
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    wal = src + "-wal"
    raw_key = key[:32]
    plaintext_header = len(key) == 48

    for _attempt in range(1, 4):
        sz = os.path.getsize(src)
        pages = (sz + PAGE_SZ - 1) // PAGE_SZ
        salt: Optional[bytes] = key[32:48] if plaintext_header else None

        with AES256CBCDecryptor(raw_key) as dec:
            with open(src, "rb") as fin, open(dst, "wb") as fout:
                for pgno in range(1, pages + 1):
                    page = fin.read(PAGE_SZ)
                    if not page:
                        break
                    if len(page) < PAGE_SZ:
                        page += b"\x00" * (PAGE_SZ - len(page))
                    if pgno == 1 and salt is None:
                        salt = page[:16]
                    fout.write(decrypt_sqlcipher4_page(dec, page, pgno, plaintext_header))

            if not quick_check_sqlite(dst):
                time.sleep(0.3)
                continue

            wal_applied = 0
            if salt and os.path.exists(wal) and os.path.getsize(wal) > WAL_HEADER_SZ:
                mac_key = derive_sqlcipher4_mac_key(raw_key, salt)
                merged_tmp = dst + ".walmerge"
                shutil.copyfile(dst, merged_tmp)
                try:
                    with open(wal, "rb") as wf:
                        whdr = wf.read(WAL_HEADER_SZ)
                        if len(whdr) == WAL_HEADER_SZ:
                            wsalt = whdr[16:24]
                            n = (os.path.getsize(wal) - WAL_HEADER_SZ) // WAL_FRAME_SZ
                            last_commit = -1
                            for i in range(n):
                                wf.seek(WAL_HEADER_SZ + i * WAL_FRAME_SZ)
                                fh = wf.read(24)
                                if len(fh) < 24 or fh[8:16] != wsalt:
                                    break
                                if struct.unpack(">I", fh[4:8])[0]:
                                    last_commit = i

                            if last_commit >= 0:
                                wal_valid = True
                                with open(merged_tmp, "r+b") as out:
                                    max_pgno = 0
                                    for i in range(last_commit + 1):
                                        wf.seek(WAL_HEADER_SZ + i * WAL_FRAME_SZ)
                                        fh = wf.read(24)
                                        page = wf.read(PAGE_SZ)
                                        if len(page) < PAGE_SZ or fh[8:16] != wsalt:
                                            wal_valid = False
                                            break
                                        pgno = struct.unpack(">I", fh[:4])[0]
                                        if pgno < 1 or not verify_sqlcipher4_page_hmac(mac_key, page, pgno):
                                            wal_valid = False
                                            break
                                        pt = decrypt_sqlcipher4_page(dec, page, pgno, plaintext_header)
                                        if pgno == 1 and not plaintext_header and pt[:16] != b"SQLite format 3\x00":
                                            wal_valid = False
                                            break
                                        out.seek((pgno - 1) * PAGE_SZ)
                                        out.write(pt)
                                        max_pgno = max(max_pgno, pgno)
                                        wal_applied += 1
                                    if wal_valid and wal_applied > 0:
                                        out.flush()
                                        db_pages = (os.path.getsize(merged_tmp) + PAGE_SZ - 1) // PAGE_SZ
                                        out.seek(0)
                                        p1 = out.read(PAGE_SZ)
                                        hdr_pages = struct.unpack(">I", p1[28:32])[0]
                                        new_pages = max(hdr_pages, max_pgno, db_pages)
                                        if new_pages != hdr_pages:
                                            p1 = p1[:28] + struct.pack(">I", new_pages) + p1[32:]
                                            out.seek(0)
                                            out.write(p1)
                                    else:
                                        wal_applied = 0
                    if wal_applied > 0 and quick_check_sqlite(merged_tmp):
                        os.replace(merged_tmp, dst)
                    else:
                        wal_applied = 0
                finally:
                    if os.path.exists(merged_tmp):
                        try:
                            os.remove(merged_tmp)
                        except OSError:
                            pass
            return wal_applied
    raise RuntimeError(f"数据库解密校验失败（微信可能正在写入 checkpoint）：{src}")


class VoiceBlobReader:
    """在单次导出期间复用只读 media_*.db 连接的轻量上下文管理器。"""

    def __init__(self, session: "WeChatDataSession") -> None:
        self._session = session
        self._conns: Dict[str, sqlite3.Connection] = {}
        self._name2id_cache: Dict[str, Dict[str, int]] = {}

    def __enter__(self) -> "VoiceBlobReader":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        for conn in self._conns.values():
            try:
                conn.close()
            except Exception:
                pass
        self._conns.clear()
        self._name2id_cache.clear()

    def _get_conn(self, db_path: str) -> sqlite3.Connection:
        conn = self._conns.get(db_path)
        if conn is None:
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
            self._conns[db_path] = conn
        return conn

    def get_blob(self, server_id: int, chat_username: str = "", local_id: int = 0) -> Optional[bytes]:
        if server_id:
            db_path = self._session.voice_db_by_svr.get(server_id)
            if db_path and os.path.isfile(db_path):
                conn = self._get_conn(db_path)
                row = conn.execute(
                    "SELECT voice_data FROM VoiceInfo WHERE svr_id = ? LIMIT 1",
                    (server_id,),
                ).fetchone()
                if row and row[0]:
                    return bytes(row[0])

        if chat_username and local_id:
            db_path = self._session.voice_db_by_chat_local.get((chat_username, local_id))
            if db_path and os.path.isfile(db_path):
                conn = self._get_conn(db_path)
                n2i = self._name2id_cache.get(db_path)
                if n2i is None:
                    n2i = {
                        str(u): int(rid)
                        for rid, u in conn.execute("SELECT rowid, user_name FROM Name2Id")
                        if u
                    }
                    self._name2id_cache[db_path] = n2i
                cid = n2i.get(chat_username)
                if cid is not None:
                    row = conn.execute(
                        "SELECT voice_data FROM VoiceInfo WHERE chat_name_id = ? AND local_id = ? LIMIT 1",
                        (cid, local_id),
                    ).fetchone()
                    if row and row[0]:
                        return bytes(row[0])
        return None


def _sample_v2_dats(attach_root: str, limit: int = 3) -> List[str]:
    """在 msg/attach 目录快速抽样至多 3 个 V2 .dat 文件用于校验图片 AES 密钥。"""
    if not os.path.isdir(attach_root):
        return []
    found: List[str] = []
    scanned = 0
    for dp, _, files in os.walk(attach_root):
        for fn in files:
            if not fn.endswith(".dat"):
                continue
            scanned += 1
            fp = os.path.join(dp, fn)
            try:
                with open(fp, "rb") as f:
                    hdr = f.read(6)
                if hdr == DAT_V2_MAGIC:
                    found.append(fp)
                    if len(found) >= limit:
                        return found
            except OSError:
                continue
            if scanned >= 200:
                return found
    return found


def _ts_to_ym(ts: int) -> str:
    if not ts or ts <= 0:
        return ""
    try:
        return datetime.datetime.fromtimestamp(ts).strftime("%Y-%m")
    except (OSError, OverflowError, ValueError):
        return ""


class WeChatDataSession:
    """管理一次解密后的微信 4.x 只读快照会话（文本 + 语音/图片/视频/文件索引），退出自动清理临时文件。"""

    def __init__(self, db_dir: Optional[str] = None) -> None:
        if db_dir:
            self.db_dir = os.path.abspath(db_dir)
            self.account = os.path.basename(os.path.dirname(self.db_dir))
        else:
            self.db_dir, self.account = auto_detect_db_storage()
        self.acct_dir = os.path.dirname(self.db_dir)
        self.msg_media_dir = os.path.join(self.acct_dir, "msg")
        self.self_wxid = re.sub(r"_\w{4}$", "", self.account)

        self.tmp_dir: Optional[str] = None
        self.dec_paths: Dict[str, str] = {}
        self.media_dec_paths: Dict[str, str] = {}
        self.hardlink_dec_path: Optional[str] = None
        self.msg_rels: List[str] = []
        self.media_rels: List[str] = []
        self.missing_media_dbs: List[str] = []

        self.contacts: Dict[str, dict] = {}
        self.name_map: Dict[str, str] = {}
        self.room_member_nicks: Dict[str, Dict[str, str]] = {}
        self.self_nick: str = "我"
        self.md5_to_user: Dict[str, str] = {}
        self.buckets: Dict[str, List[Tuple[str, str]]] = {}
        self.chats: Dict[str, ChatSummary] = {}

        # 多模态资源索引（轻量元信息，不加载大文件进内存）
        self.voice_db_by_svr: Dict[int, str] = {}
        self.voice_db_by_chat_local: Dict[Tuple[str, int], str] = {}
        self.voice_count: int = 0
        self.voice_db_ready: bool = False

        self.image_aes_key: Optional[bytes] = None
        self.image_xor_key: Optional[int] = None
        self.image_key_ready: bool = False
        self.image_hardlink_by_md5: Dict[str, List[str]] = {}
        self.video_hardlink_by_md5: Dict[str, List[str]] = {}
        self.file_hardlink_by_md5: Dict[str, str] = {}
        self.indexed_image_count: int = 0
        self.indexed_video_count: int = 0
        self.indexed_file_count: int = 0
        self.loaded_at: float = 0.0

    def __enter__(self) -> "WeChatDataSession":
        self.load()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def close(self) -> None:
        if self.tmp_dir and os.path.exists(self.tmp_dir):
            shutil.rmtree(self.tmp_dir, ignore_errors=True)
        self.tmp_dir = None
        self.dec_paths.clear()
        self.media_dec_paths.clear()
        self.hardlink_dec_path = None

    def load(self, progress_cb: Optional[Callable[[str], None]] = None) -> None:
        """提取密钥、解密核心库与可选媒体/硬链库至临时目录并建立全部索引。"""
        self.close()
        if progress_cb:
            progress_cb("正在扫描目标数据库文件...")

        msg_dir = os.path.join(self.db_dir, "message")
        if not os.path.isdir(msg_dir):
            raise RuntimeError(f"无效的 db_storage 目录（缺少 message 子目录）：{self.db_dir}")

        msg_files = sorted(os.listdir(msg_dir))
        self.msg_rels = [
            os.path.join("message", fn)
            for fn in msg_files
            if re.fullmatch(r"message_\d+\.db", fn)
        ]
        self.media_rels = [
            os.path.join("message", fn)
            for fn in msg_files
            if re.fullmatch(r"media_\d+\.db", fn)
        ]
        hardlink_rel = os.path.join("hardlink", "hardlink.db")
        optional_rels = list(self.media_rels)
        if os.path.isfile(os.path.join(self.db_dir, hardlink_rel)):
            optional_rels.append(hardlink_rel)

        required_rels = [
            os.path.join("contact", "contact.db"),
            os.path.join("session", "session.db"),
            *self.msg_rels,
        ]

        total_scan = len(required_rels) + len(optional_rels)
        if progress_cb:
            progress_cb(f"正在从运行中的 Weixin.exe 提取 {total_scan} 个数据库密钥...")
        keys = extract_db_keys(
            self.db_dir, required_rels, optional_rel_paths=optional_rels
        )

        self.missing_media_dbs = [r for r in self.media_rels if r not in keys]
        decrypt_list = required_rels + [r for r in optional_rels if r in keys]

        self.tmp_dir = tempfile.mkdtemp(prefix="wxmd_session_")
        try:
            for idx, rel in enumerate(decrypt_list, 1):
                if progress_cb:
                    progress_cb(f"正在解密数据库 ({idx}/{len(decrypt_list)}): {rel}")
                src = os.path.join(self.db_dir, rel)
                dst = os.path.join(self.tmp_dir, rel.replace(os.sep, "__"))
                decrypt_db_with_wal(src, dst, keys[rel])
                if rel in self.media_rels:
                    self.media_dec_paths[rel] = dst
                elif rel == hardlink_rel:
                    self.hardlink_dec_path = dst
                else:
                    self.dec_paths[rel] = dst

            if progress_cb:
                progress_cb("正在索引联系人、会话、语音库与多模态附件...")
            self._build_index()
            self.loaded_at = time.time()
        except Exception:
            self.close()
            raise

    def _build_hardlink_index(self) -> None:
        self.image_hardlink_by_md5.clear()
        self.video_hardlink_by_md5.clear()
        self.file_hardlink_by_md5.clear()
        self.indexed_image_count = 0
        self.indexed_video_count = 0
        self.indexed_file_count = 0

        if not self.hardlink_dec_path or not os.path.isfile(self.hardlink_dec_path):
            return
        hc = sqlite3.connect(f"file:{self.hardlink_dec_path}?mode=ro", uri=True)
        try:
            dir2id = {
                int(rid): str(u)
                for rid, u in hc.execute("SELECT rowid, username FROM dir2id")
                if u
            }
            # 1. 图片 hardlink（attach/<d1>/<d2>/Img/<file_name>）
            try:
                for md5, fn, d1_id, d2_id in hc.execute(
                    "SELECT md5, file_name, dir1, dir2 FROM image_hardlink_info_v4"
                ):
                    if not md5 or not fn:
                        continue
                    d1, d2 = dir2id.get(d1_id, ""), dir2id.get(d2_id, "")
                    if d1 and d2:
                        p = os.path.join(self.msg_media_dir, "attach", d1, d2, "Img", fn)
                        if os.path.isfile(p):
                            self.image_hardlink_by_md5.setdefault(md5.lower(), []).append(p)
                            self.indexed_image_count += 1
            except sqlite3.Error:
                pass

            # 2. 视频 hardlink（video/<d1>/<file_name>）
            try:
                for md5, fn, d1_id in hc.execute(
                    "SELECT md5, file_name, dir1 FROM video_hardlink_info_v4"
                ):
                    if not md5 or not fn:
                        continue
                    d1 = dir2id.get(d1_id, "")
                    if d1:
                        p = os.path.join(self.msg_media_dir, "video", d1, fn)
                        if os.path.isfile(p):
                            self.video_hardlink_by_md5.setdefault(md5.lower(), []).append(p)
                            self.indexed_video_count += 1
            except sqlite3.Error:
                pass

            # 3. 文件 hardlink（file/<d1>/<file_name>）
            try:
                for md5, fn, d1_id in hc.execute(
                    "SELECT md5, file_name, dir1 FROM file_hardlink_info_v4"
                ):
                    if not md5 or not fn:
                        continue
                    d1 = dir2id.get(d1_id, "")
                    if d1:
                        p = os.path.join(self.msg_media_dir, "file", d1, fn)
                        if os.path.isfile(p):
                            self.file_hardlink_by_md5[md5.lower()] = p
                            self.indexed_file_count += 1
            except sqlite3.Error:
                pass
        finally:
            hc.close()

    def _build_index(self) -> None:
        self.contacts.clear()
        self.name_map.clear()
        self.room_member_nicks.clear()
        self.buckets.clear()
        self.chats.clear()
        self.voice_db_by_svr.clear()
        self.voice_db_by_chat_local.clear()
        self.voice_count = 0
        self.voice_db_ready = bool(self.media_dec_paths)

        c_conn = sqlite3.connect(
            f"file:{self.dec_paths[os.path.join('contact', 'contact.db')]}?mode=ro", uri=True
        )
        c_conn.row_factory = sqlite3.Row
        known_users = set()
        try:
            for r in c_conn.execute("SELECT username, remark, nick_name, alias, local_type FROM contact"):
                u = r["username"] or ""
                if not u:
                    continue
                known_users.add(u)
                remark = (r["remark"] or "").strip()
                nick = (r["nick_name"] or "").strip()
                self.contacts[u] = {
                    "remark": remark,
                    "nick_name": nick,
                    "alias": (r["alias"] or "").strip(),
                    "local_type": r["local_type"],
                }
                self.name_map[u] = remark or nick or u

            try:
                for r in c_conn.execute("SELECT username, remark, nick_name, alias, local_type FROM stranger"):
                    u = r["username"] or ""
                    if not u or u in self.contacts:
                        continue
                    known_users.add(u)
                    remark = (r["remark"] or "").strip()
                    nick = (r["nick_name"] or "").strip()
                    self.contacts[u] = {
                        "remark": remark,
                        "nick_name": nick,
                        "alias": (r["alias"] or "").strip(),
                        "local_type": r["local_type"],
                    }
                    self.name_map[u] = remark or nick or u
            except sqlite3.Error:
                pass

            try:
                for r in c_conn.execute(
                    "SELECT username, ext_buffer FROM chat_room WHERE ext_buffer IS NOT NULL"
                ):
                    room_u = r["username"] or ""
                    if not room_u:
                        continue
                    nicks = parse_chatroom_member_nicks(r["ext_buffer"])
                    if nicks:
                        self.room_member_nicks[room_u] = nicks
            except sqlite3.Error:
                pass
        finally:
            c_conn.close()

        s_conn = sqlite3.connect(
            f"file:{self.dec_paths[os.path.join('session', 'session.db')]}?mode=ro", uri=True
        )
        try:
            for (u,) in s_conn.execute("SELECT username FROM SessionTable"):
                if u:
                    known_users.add(u)
            try:
                for (u,) in s_conn.execute("SELECT user_name FROM Name2Id"):
                    if u:
                        known_users.add(u)
            except sqlite3.Error:
                pass
        finally:
            s_conn.close()

        for rel in self.msg_rels:
            mc = sqlite3.connect(f"file:{self.dec_paths[rel]}?mode=ro", uri=True)
            try:
                for (u,) in mc.execute("SELECT user_name FROM Name2Id"):
                    if u:
                        known_users.add(u)
            except sqlite3.Error:
                pass
            finally:
                mc.close()

        self.self_nick = self.name_map.get(self.self_wxid, "我")
        self.md5_to_user = {
            hashlib.md5(u.encode("utf-8")).hexdigest(): u
            for u in known_users
            if u
        }

        stats_acc: Dict[str, List[int]] = {}
        for rel in self.msg_rels:
            mc = sqlite3.connect(f"file:{self.dec_paths[rel]}?mode=ro", uri=True)
            try:
                tabs = [
                    r[0]
                    for r in mc.execute("SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'Msg_%'")
                ]
                for t in tabs:
                    md5 = t[4:]
                    u = self.md5_to_user.get(md5)
                    if not u:
                        continue
                    cnt, mn, mx = mc.execute(
                        f"SELECT COUNT(*), MIN(create_time), MAX(create_time) FROM {t}"
                    ).fetchone()
                    if not cnt:
                        continue
                    self.buckets.setdefault(u, []).append((rel, t))
                    if u not in stats_acc:
                        stats_acc[u] = [cnt, mn or 0, mx or 0]
                    else:
                        stats_acc[u][0] += cnt
                        if mn and (stats_acc[u][1] == 0 or mn < stats_acc[u][1]):
                            stats_acc[u][1] = mn
                        if mx and mx > stats_acc[u][2]:
                            stats_acc[u][2] = mx
            finally:
                mc.close()

        # 1. 语音库轻量索引
        for _rel, mpath in self.media_dec_paths.items():
            vc = sqlite3.connect(f"file:{mpath}?mode=ro", uri=True)
            try:
                n2i = {
                    int(rid): str(u)
                    for rid, u in vc.execute("SELECT rowid, user_name FROM Name2Id")
                    if u
                }
                for cid, lid, svrid in vc.execute(
                    "SELECT chat_name_id, local_id, svr_id FROM VoiceInfo WHERE voice_data IS NOT NULL"
                ):
                    self.voice_count += 1
                    if svrid:
                        self.voice_db_by_svr[int(svrid)] = mpath
                    cname = n2i.get(int(cid), "") if cid is not None else ""
                    if cname and lid:
                        self.voice_db_by_chat_local[(cname, int(lid))] = mpath
            except sqlite3.Error:
                pass
            finally:
                vc.close()

        # 2. hardlink.db（图片/视频/文件磁盘索引）
        self._build_hardlink_index()

        # 3. 派生并验证微信 4.x V2 图片 AES/XOR 密钥（0.03s，无需额外扫描内存）
        attach_root = os.path.join(self.msg_media_dir, "attach")
        samples = _sample_v2_dats(attach_root, limit=3)
        img_keys = derive_v2_image_keys(self.self_wxid, sample_v2_dats=samples)
        if img_keys is not None:
            self.image_aes_key, self.image_xor_key = img_keys
            self.image_key_ready = True
        else:
            self.image_aes_key = None
            self.image_xor_key = None
            self.image_key_ready = False

        def _fmt_d(ts: int) -> str:
            if not ts or ts <= 0:
                return ""
            try:
                return datetime.datetime.fromtimestamp(ts).strftime("%Y-%m-%d")
            except (OSError, OverflowError, ValueError):
                return ""

        for u, (cnt, mn, mx) in stats_acc.items():
            cinfo = self.contacts.get(u, {})
            disp = self.name_map.get(u, u) or u
            self.chats[u] = ChatSummary(
                username=u,
                md5=hashlib.md5(u.encode("utf-8")).hexdigest(),
                display_name=disp,
                remark=cinfo.get("remark", ""),
                nick_name=cinfo.get("nick_name", ""),
                category=classify_username(u),
                message_count=cnt,
                first_ts=mn,
                last_ts=mx,
                first_date=_fmt_d(mn),
                last_date=_fmt_d(mx),
            )

    def resolve_sender_name(
        self, chat_username: str, sender_wxid: str, is_group: bool, default_title: str
    ) -> str:
        """按微信展示优先级解析发送者名称：我 > 好友备注 > 群昵称 > 个人昵称 > wxid。"""
        if not sender_wxid:
            return default_title if not is_group else "未知成员"
        if self.self_wxid and sender_wxid == self.self_wxid:
            return "我"
        cinfo = self.contacts.get(sender_wxid)
        if cinfo and cinfo.get("remark"):
            return cinfo["remark"]
        if is_group:
            room_nick = self.room_member_nicks.get(chat_username, {}).get(sender_wxid)
            if room_nick:
                return room_nick
        if cinfo and cinfo.get("nick_name"):
            return cinfo["nick_name"]
        return self.name_map.get(sender_wxid, sender_wxid)

    def has_voice_blob(
        self, server_id: int, chat_username: str = "", local_id: int = 0
    ) -> bool:
        if server_id and server_id in self.voice_db_by_svr:
            return True
        if chat_username and local_id and (chat_username, local_id) in self.voice_db_by_chat_local:
            return True
        return False

    def resolve_image_candidates(
        self,
        chat_md5: str,
        msg: RawMessage,
        xml_md5: str = "",
        prefer_hd: bool = True,
    ) -> List[Tuple[str, bool]]:
        """解析图片消息在本地磁盘的候选 .dat 文件列表 [(路径, 是否缩略图)]，按优先级排序。"""
        ym = _ts_to_ym(msg.create_time)
        img_dir = os.path.join(self.msg_media_dir, "attach", chat_md5, ym, "Img") if (chat_md5 and ym) else ""
        pb_stem = extract_protobuf_nested_str(msg.packed_info_data, (3, 4))

        cands: List[Tuple[str, bool]] = []
        seen = set()

        def _add(p: str, is_thumb: bool) -> None:
            norm = os.path.normcase(p)
            if norm not in seen and os.path.isfile(p):
                seen.add(norm)
                cands.append((p, is_thumb))

        suffix_order = (
            (("_h.dat", False), (".dat", False), ("_c.dat", False), ("_t.dat", True))
            if prefer_hd
            else (("_t.dat", True), (".dat", False), ("_h.dat", False))
        )

        # 1. packed_info_data (3, 4) 磁盘哈希（本机实测命中率 >99.8%）
        if img_dir and pb_stem:
            for suf, is_t in suffix_order:
                _add(os.path.join(img_dir, pb_stem + suf), is_t)

        # 2. hardlink.db（原图/高清）
        if xml_md5:
            hl_paths = self.image_hardlink_by_md5.get(xml_md5.lower(), [])
            hl_sorted = sorted(
                hl_paths,
                key=lambda p: (0 if p.endswith("_h.dat") else (2 if p.endswith("_t.dat") else 1)),
                reverse=not prefer_hd,
            )
            for p in hl_sorted:
                _add(p, p.endswith("_t.dat"))

        # 3. xml_md5 直接拼路径
        if img_dir and xml_md5:
            for suf, is_t in suffix_order:
                _add(os.path.join(img_dir, xml_md5.lower() + suf), is_t)

        # 4. 兜底 <local_id>_<create_time>[_t].dat
        if img_dir and msg.local_id and msg.create_time:
            base_lt = f"{msg.local_id}_{msg.create_time}"
            order_lt = ((".dat", False), ("_t.dat", True)) if prefer_hd else (("_t.dat", True), (".dat", False))
            for suf, is_t in order_lt:
                _add(os.path.join(img_dir, base_lt + suf), is_t)

        return cands

    def resolve_video_source(
        self,
        msg: RawMessage,
        xml_md5: str = "",
        raw_md5: str = "",
    ) -> Tuple[Optional[str], bool]:
        """解析视频消息本地文件，优先返回 (.mp4, False)，未下载原视频时回落 (_thumb.jpg, True)。"""
        ym = _ts_to_ym(msg.create_time)
        vdir = os.path.join(self.msg_media_dir, "video", ym) if ym else ""
        pb_stem = extract_protobuf_nested_str(msg.packed_info_data, (4, 8))

        # 1. 优先找已下载的明文 MP4
        if vdir and pb_stem:
            p = os.path.join(vdir, pb_stem + ".mp4")
            if os.path.isfile(p):
                return p, False
        for md5 in (raw_md5, xml_md5):
            if not md5:
                continue
            for p in self.video_hardlink_by_md5.get(md5.lower(), []):
                if p.lower().endswith(".mp4") and os.path.isfile(p):
                    return p, False
            if vdir:
                p = os.path.join(vdir, md5.lower() + ".mp4")
                if os.path.isfile(p):
                    return p, False

        # 2. 原视频未下载时回落封面缩略图
        if vdir and pb_stem:
            p = os.path.join(vdir, pb_stem + "_thumb.jpg")
            if os.path.isfile(p):
                return p, True
        for md5 in (xml_md5, raw_md5):
            if not md5:
                continue
            for p in self.video_hardlink_by_md5.get(md5.lower(), []):
                if p.lower().endswith(".jpg") and os.path.isfile(p):
                    return p, True
            if vdir:
                p = os.path.join(vdir, md5.lower() + "_thumb.jpg")
                if os.path.isfile(p):
                    return p, True
        return None, False

    def resolve_file_source(
        self,
        msg: RawMessage,
        xml_md5: str = "",
        xml_title: str = "",
    ) -> Optional[str]:
        """解析文件消息本地明文文件：hardlink.db > packed_info(7,1,2) > XML title。"""
        if xml_md5:
            p = self.file_hardlink_by_md5.get(xml_md5.lower())
            if p and os.path.isfile(p):
                return p
        ym = _ts_to_ym(msg.create_time)
        fdir = os.path.join(self.msg_media_dir, "file", ym) if ym else ""
        if fdir:
            pb_name = extract_protobuf_nested_str(msg.packed_info_data, (7, 1, 2))
            if pb_name:
                p = os.path.join(fdir, pb_name)
                if os.path.isfile(p):
                    return p
            if xml_title:
                p = os.path.join(fdir, xml_title)
                if os.path.isfile(p):
                    return p
        return None

    def open_voice_reader(self) -> VoiceBlobReader:
        return VoiceBlobReader(self)

    def fetch_raw_messages(
        self,
        username: str,
        since_ts: Optional[int] = None,
        until_ts: Optional[int] = None,
    ) -> List[RawMessage]:
        """读取指定会话跨全部分片的原始消息行，按时间顺序排列。"""
        shard_tables = self.buckets.get(username)
        if not shard_tables:
            return []

        rows_with_key = []
        for s_idx, (rel, table) in enumerate(shard_tables):
            mc = sqlite3.connect(f"file:{self.dec_paths[rel]}?mode=ro", uri=True)
            mc.text_factory = lambda b: b
            try:
                n2i = {
                    int(rid): (u.decode("utf-8", "replace") if isinstance(u, bytes) else (u or ""))
                    for rid, u in mc.execute("SELECT rowid, user_name FROM Name2Id")
                }
                sql = (
                    f"SELECT local_id, server_id, local_type, real_sender_id, create_time, "
                    f"message_content, compress_content, packed_info_data, sort_seq FROM {table}"
                )
                conds = []
                params = []
                if since_ts is not None:
                    conds.append("create_time >= ?")
                    params.append(since_ts)
                if until_ts is not None:
                    conds.append("create_time <= ?")
                    params.append(until_ts)
                if conds:
                    sql += " WHERE " + " AND ".join(conds)
                for lid, svrid, ltype, rsid, ctime, content, comp, pinfo, seq in mc.execute(sql, params):
                    sender_wxid = n2i.get(int(rsid), "") if rsid else ""
                    pbytes = bytes(pinfo) if pinfo else None
                    rows_with_key.append(
                        (
                            seq,
                            s_idx,
                            lid,
                            RawMessage(
                                local_id=int(lid or 0),
                                server_id=int(svrid or 0),
                                local_type=int(ltype or 0),
                                sender_wxid=sender_wxid,
                                create_time=int(ctime or 0),
                                message_content=content,
                                compress_content=comp,
                                packed_info_data=pbytes,
                            ),
                        )
                    )
            finally:
                mc.close()

        rows_with_key.sort(key=lambda x: (x[0], x[1], x[2]))
        return [r[3] for r in rows_with_key]
