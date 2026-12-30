"""多模态媒体解码与导出管理模块（语音 / 图片 / 视频 / 文件）。

架构设计：
  所有特殊消息模态共享统一的开关配置、子目录规范与导出接口，
  位于会话 `.md` 同级（或合并导出文件同级）目录中：
    - voice/ : 微信 4.x SILK v3 -> WAV / MP3
    - image/ : 微信 4.x V2(AES-128-ECB + 明文中段 + XOR) / V1 / 旧版 XOR / WXGF(HEVC->JPG)
    - video/ : 微信 4.x 本地明文 MP4（未下载时可选导出封面缩略图）
    - file/  : 微信 4.x 本地明文附件（支持体积上限保护与重名防冲突）
"""

from __future__ import annotations

import datetime
import hashlib
import os
import re
import shutil
import struct
import subprocess
import sys
from dataclasses import dataclass
from typing import List, Optional, Sequence, Set, Tuple

from .crypto import AES128ECBDecryptor

try:
    import pysilk
    _HAS_PYSILK = True
except ImportError:
    pysilk = None  # type: ignore[assignment]
    _HAS_PYSILK = False

SILK_MAGIC_WECHAT = b"\x02#!SILK_V3"
SILK_MAGIC_STD = b"#!SILK_V3"

DAT_V1_MAGIC = b"\x07\x08V1\x08\x07"
DAT_V2_MAGIC = b"\x07\x08V2\x08\x07"
DAT_V1_AES_KEY = b"cfcd208495d565ef"  # md5("0")[:16]
DAT_HEADER_SZ = 15

MODALITY_SUBDIRS = {
    "voice": "voice",
    "image": "image",
    "video": "video",
    "file": "file",
}

MODALITY_LABELS_ZH = {
    "voice": "语音",
    "image": "图片",
    "video": "视频",
    "file": "文件",
}

SUPPORTED_MODALITIES = ("voice", "image", "video", "file")

_KVCOMM_UIN_RE = re.compile(r"(?:^|_)(\d{6,12})_")

_LEGACY_XOR_SIGS: Tuple[Tuple[bytes, str], ...] = (
    (b"\xff\xd8\xff", "jpg"),
    (b"\x89PNG\r\n\x1a\n", "png"),
    (b"GIF87a", "gif"),
    (b"GIF89a", "gif"),
    (b"RIFF", "webp"),
)


@dataclass
class MediaExportOptions:
    """多模态附件导出开关配置（集中管理语音、图片、视频、文件）。"""

    voice: bool = False
    voice_format: str = "wav"  # wav | mp3（mp3 需 ffmpeg，缺失自动回落 wav）
    voice_sample_rate: int = 24000
    image: bool = False
    image_prefer_hd: bool = True  # True: 原图/高清优先; False: 缩略图优先以控制体积
    video: bool = False
    file: bool = False
    max_file_mb: float = 100.0  # 单文件复制体积上限（MB），0 表示不限

    @property
    def any_enabled(self) -> bool:
        return bool(self.voice or self.image or self.video or self.file)

    @property
    def enabled_modalities(self) -> Tuple[str, ...]:
        return tuple(m for m in SUPPORTED_MODALITIES if getattr(self, m, False))

    def normalized_voice_format(self) -> str:
        fmt = (self.voice_format or "wav").strip().lower()
        return "mp3" if fmt == "mp3" else "wav"

    def max_file_bytes(self) -> int:
        mb = float(self.max_file_mb or 0.0)
        return int(mb * 1024 * 1024) if mb > 0 else 0


def is_silk_decoder_available() -> bool:
    return _HAS_PYSILK


def is_ffmpeg_available() -> bool:
    return bool(shutil.which("ffmpeg"))


def _subproc_flags() -> int:
    return getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0


# =============================================================================
# 通用命名工具
# =============================================================================
def build_media_stem(
    create_time: int, server_id: int, local_id: int, prefix: str = ""
) -> str:
    """生成按时间排序且不碰撞的纯 ASCII 媒体文件名主干（兼容全平台 Markdown 链接）。"""
    try:
        dt_part = (
            datetime.datetime.fromtimestamp(create_time).strftime("%Y%m%d_%H%M%S")
            if create_time > 0
            else "00000000_000000"
        )
    except (OSError, OverflowError, ValueError):
        dt_part = "00000000_000000"
    uid = str(server_id) if server_id else f"loc{local_id}"
    return f"{prefix}_{dt_part}_{uid}" if prefix else f"{dt_part}_{uid}"


# 兼容 v2.0.0 符号名
build_voice_stem = build_media_stem


# =============================================================================
# 1. 语音解码（SILK v3 -> WAV / MP3）
# =============================================================================
def is_valid_silk_blob(data: bytes) -> bool:
    if not data or len(data) < 12:
        return False
    return data.startswith(SILK_MAGIC_WECHAT) or data.startswith(SILK_MAGIC_STD)


def decode_silk_to_wav(silk_data: bytes, sample_rate: int = 24000) -> bytes:
    """将微信 SILK v3 原始字节流解码为标准 16-bit 单声道 RIFF/WAVE 字节。"""
    if not _HAS_PYSILK:
        raise RuntimeError("未安装 SILK 解码库 pysilk-mod，请运行 `pip install pysilk-mod`。")
    if not is_valid_silk_blob(silk_data):
        raise ValueError("不是有效的微信 SILK v3 音频数据（缺少 #!SILK_V3 头）。")
    wav_bytes = pysilk.decode(silk_data, to_wav=True, sample_rate=sample_rate)
    if not wav_bytes or not wav_bytes.startswith(b"RIFF"):
        raise RuntimeError("SILK 解码未产生有效的 WAV 音频数据。")
    return wav_bytes


def transcode_wav_to_mp3(wav_bytes: bytes, bitrate: str = "32k") -> Optional[bytes]:
    """若系统已安装 ffmpeg，将 WAV 字节经管道转码为紧凑 MP3，失败或缺失返回 None。"""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return None
    try:
        proc = subprocess.run(
            [
                ffmpeg, "-hide_banner", "-loglevel", "error",
                "-f", "wav", "-i", "pipe:0",
                "-ac", "1", "-b:a", bitrate,
                "-f", "mp3", "pipe:1",
            ],
            input=wav_bytes,
            capture_output=True,
            timeout=30,
            creationflags=_subproc_flags(),
        )
        if proc.returncode == 0 and proc.stdout:
            return proc.stdout
    except (OSError, subprocess.SubprocessError):
        pass
    return None


def export_voice_blob(
    silk_data: bytes,
    voice_dir: str,
    stem: str,
    preferred_format: str = "wav",
    sample_rate: int = 24000,
) -> Tuple[str, str, int]:
    """将单条 SILK 语音解码并写入目标目录，返回 (文件名, 实际格式后缀, 写入字节数)。"""
    wav_bytes = decode_silk_to_wav(silk_data, sample_rate=sample_rate)
    out_bytes = wav_bytes
    ext = "wav"

    if (preferred_format or "wav").strip().lower() == "mp3":
        mp3_bytes = transcode_wav_to_mp3(wav_bytes)
        if mp3_bytes:
            out_bytes = mp3_bytes
            ext = "mp3"

    os.makedirs(voice_dir, exist_ok=True)
    filename = f"{stem}.{ext}"
    with open(os.path.join(voice_dir, filename), "wb") as f:
        f.write(out_bytes)
    return filename, ext, len(out_bytes)


# =============================================================================
# 2. 图片解密（V2 AES-128-ECB + 明文中段 + XOR / V1 / 旧版 XOR / WXGF）
# =============================================================================
def detect_image_format(data: bytes) -> Optional[str]:
    """通过文件魔数识别常见图片及微信 WXGF 格式。"""
    if not data or len(data) < 6:
        return None
    if data[:3] == b"\xff\xd8\xff":
        return "jpg"
    if len(data) >= 8 and data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    if data[:4] == b"wxgf":
        return "wxgf"
    if data[:2] == b"BM" and len(data) >= 14:
        return "bmp"
    return None


def _xor_bytes(data: bytes, xor_key: int) -> bytes:
    if not data or xor_key == 0:
        return data
    tbl = bytes(i ^ xor_key for i in range(256))
    return data.translate(tbl)


def _strip_pkcs7(block: bytes, expected_len: int) -> bytes:
    if not block:
        return b""
    pad = block[-1]
    if 1 <= pad <= 16 and len(block) >= pad and all(b == pad for b in block[-pad:]):
        return block[:-pad]
    return block[:expected_len] if expected_len > 0 else block


def _infer_xor_key_from_jpg_tail(tail: bytes) -> Optional[int]:
    if len(tail) < 2:
        return None
    k1 = tail[-2] ^ 0xFF
    k2 = tail[-1] ^ 0xD9
    return k1 if k1 == k2 else None


def collect_kvcomm_candidate_uins(appdata_dir: Optional[str] = None) -> List[int]:
    """从 %APPDATA%\\Tencent\\xwechat\\net*\\kvcomm\\ 文件名中提取候选账号 UIN 列表。"""
    base = appdata_dir or os.environ.get("APPDATA", "")
    xwechat_root = os.path.join(base, "Tencent", "xwechat")
    if not os.path.isdir(xwechat_root):
        return []
    uins: List[int] = []
    seen: Set[int] = set()
    try:
        entries = sorted(os.listdir(xwechat_root))
    except OSError:
        return []
    for entry in entries:
        if not (entry == "net" or entry.startswith("net_")):
            continue
        kv_dir = os.path.join(xwechat_root, entry, "kvcomm")
        if not os.path.isdir(kv_dir):
            continue
        try:
            fns = sorted(os.listdir(kv_dir))
        except OSError:
            continue
        for fn in fns:
            m = _KVCOMM_UIN_RE.search(fn)
            if not m:
                continue
            val = int(m.group(1))
            if val > 0 and val not in seen:
                seen.add(val)
                uins.append(val)
    return uins


def derive_v2_image_keys_from_uin(uin: int, wxid: str) -> Tuple[bytes, int]:
    """由微信 4.x 账号 UIN 与 wxid 派生 V2 图片 AES-128-ECB 密钥与单字节 XOR 密钥。"""
    aes_key = hashlib.md5(f"{uin}{wxid}".encode("utf-8")).hexdigest()[:16].encode("ascii")
    xor_key = uin & 0xFF
    return aes_key, xor_key


def verify_v2_aes_key(aes_key: bytes, sample_v2_blocks: Sequence[bytes]) -> bool:
    """用若干真实 V2 .dat 文件的第一个 16B AES 密文块强校验 AES-128-ECB 密钥。"""
    if len(aes_key) != 16 or not sample_v2_blocks:
        return False
    try:
        with AES128ECBDecryptor(aes_key) as dec:
            for blk in sample_v2_blocks:
                if len(blk) < 16:
                    return False
                pt = dec.decrypt(blk[:16])
                if detect_image_format(pt) is None:
                    return False
        return True
    except Exception:
        return False


def derive_v2_image_keys(
    wxid: str,
    sample_v2_dats: Sequence[str] = (),
    appdata_dir: Optional[str] = None,
) -> Optional[Tuple[bytes, int]]:
    """自动派生并校验本机微信 4.x V2 图片 (aes_key, xor_key)。"""
    if not wxid:
        return None
    sample_blocks: List[bytes] = []
    for fp in sample_v2_dats:
        try:
            with open(fp, "rb") as f:
                hdr = f.read(DAT_HEADER_SZ + 16)
            if len(hdr) == DAT_HEADER_SZ + 16 and hdr.startswith(DAT_V2_MAGIC):
                sample_blocks.append(hdr[DAT_HEADER_SZ : DAT_HEADER_SZ + 16])
                if len(sample_blocks) >= 3:
                    break
        except OSError:
            continue

    uins = collect_kvcomm_candidate_uins(appdata_dir=appdata_dir)
    for uin in uins:
        aes_key, xor_key = derive_v2_image_keys_from_uin(uin, wxid)
        if not sample_blocks or verify_v2_aes_key(aes_key, sample_blocks):
            return aes_key, xor_key
    return None


def convert_wxgf_to_jpg(wxgf_data: bytes) -> Optional[bytes]:
    """将微信 WXGF（内嵌 Annex-B HEVC 码流）通过 ffmpeg 管道解码为标准 JPEG。"""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg or not wxgf_data.startswith(b"wxgf"):
        return None
    pos = wxgf_data.find(b"\x00\x00\x00\x01\x40\x01")
    if pos < 0:
        pos = wxgf_data.find(b"\x00\x00\x00\x01")
    if pos < 0:
        return None
    try:
        proc = subprocess.run(
            [
                ffmpeg, "-hide_banner", "-loglevel", "error",
                "-f", "hevc", "-i", "pipe:0",
                "-frames:v", "1", "-q:v", "2",
                "-f", "image2pipe", "-vcodec", "mjpeg", "pipe:1",
            ],
            input=wxgf_data[pos:],
            capture_output=True,
            timeout=20,
            creationflags=_subproc_flags(),
        )
        if proc.returncode == 0 and proc.stdout[:3] == b"\xff\xd8\xff":
            return proc.stdout
    except (OSError, subprocess.SubprocessError):
        pass
    return None


def decrypt_wechat_dat(
    raw: bytes,
    aes_key: Optional[bytes] = None,
    xor_key: Optional[int] = None,
    convert_wxgf: bool = True,
) -> Optional[Tuple[bytes, str]]:
    """统一解密微信图片 .dat（兼容 V2 / V1 / 旧版单字节 XOR / 明文图片）。

    返回 (解密后图片字节, 扩展名)，其中扩展名为标准可浏览格式（jpg/png/gif/webp/bmp）；
    若为 WXGF 且本机无 ffmpeg 导致无法转码，返回 None 以便调用方优雅回落至缩略图 _t.dat。
    """
    if not raw or len(raw) < 16:
        return None

    # 1. 明文图片直接放行
    plain_fmt = detect_image_format(raw[:16])
    if plain_fmt and plain_fmt != "wxgf":
        return raw, plain_fmt
    if plain_fmt == "wxgf":
        if convert_wxgf:
            jpg = convert_wxgf_to_jpg(raw)
            if jpg:
                return jpg, "jpg"
        return None

    # 2. V1 / V2 混合加密格式（15B 头 + AES-128-ECB 头段 + 明文中段 + XOR 尾段）
    if raw.startswith(DAT_V2_MAGIC) or raw.startswith(DAT_V1_MAGIC):
        is_v1 = raw.startswith(DAT_V1_MAGIC)
        key_use = DAT_V1_AES_KEY if is_v1 else aes_key
        if not key_use or len(key_use) != 16:
            return None
        aes_len = struct.unpack_from("<I", raw, 6)[0]
        xor_len = struct.unpack_from("<I", raw, 10)[0]
        aes_padded = (aes_len // 16 + 1) * 16 if aes_len > 0 else 0
        body_start = DAT_HEADER_SZ
        if body_start + aes_padded > len(raw) or xor_len > len(raw) - body_start - aes_padded:
            return None

        aes_ct = raw[body_start : body_start + aes_padded]
        mid_end = len(raw) - xor_len if xor_len > 0 else len(raw)
        mid_raw = raw[body_start + aes_padded : mid_end]
        xor_ct = raw[mid_end:] if xor_len > 0 else b""

        aes_pt = b""
        if aes_ct:
            with AES128ECBDecryptor(key_use) as dec:
                aes_pt_padded = dec.decrypt(aes_ct)
            aes_pt = _strip_pkcs7(aes_pt_padded, aes_len)

        eff_xor = xor_key
        if eff_xor is None and xor_ct:
            eff_xor = _infer_xor_key_from_jpg_tail(xor_ct)
        if eff_xor is None:
            eff_xor = 0

        xor_pt = _xor_bytes(xor_ct, eff_xor) if xor_ct else b""
        full_img = aes_pt + mid_raw + xor_pt
        fmt = detect_image_format(full_img[:16])
        if not fmt:
            return None
        if fmt == "wxgf":
            if convert_wxgf:
                jpg = convert_wxgf_to_jpg(full_img)
                if jpg:
                    return jpg, "jpg"
            return None
        return full_img, fmt

    # 3. 旧版单字节全文件 XOR
    for sig, fmt in _LEGACY_XOR_SIGS:
        if len(raw) < len(sig):
            continue
        k = raw[0] ^ sig[0]
        if all((raw[i] ^ k) == sig[i] for i in range(len(sig))):
            dec_data = _xor_bytes(raw, k)
            if fmt == "webp" and dec_data[8:12] != b"WEBP":
                continue
            return dec_data, fmt
    return None


def export_image_candidates(
    candidates: Sequence[Tuple[str, bool]],
    image_dir: str,
    stem: str,
    aes_key: Optional[bytes] = None,
    xor_key: Optional[int] = None,
) -> Optional[Tuple[str, str, int, bool]]:
    """按优先级依次尝试候选图片 .dat 文件并写出首个成功解密的标准图片。

    candidates: [(文件路径, 是否缩略图), ...]
    返回 (输出文件名, 扩展名, 字节数, 是否缩略图) 或 None。
    """
    for fp, is_thumb in candidates:
        if not os.path.isfile(fp):
            continue
        try:
            with open(fp, "rb") as f:
                raw = f.read()
        except OSError:
            continue
        res = decrypt_wechat_dat(raw, aes_key=aes_key, xor_key=xor_key, convert_wxgf=True)
        if res is None:
            continue
        img_bytes, ext = res
        os.makedirs(image_dir, exist_ok=True)
        filename = f"{stem}.{ext}"
        with open(os.path.join(image_dir, filename), "wb") as f:
            f.write(img_bytes)
        return filename, ext, len(img_bytes), is_thumb
    return None


# =============================================================================
# 3. 视频与文件导出（明文拷贝，带重名处理与体积保护）
# =============================================================================
def export_video_file(
    src_path: str,
    video_dir: str,
    stem: str,
    is_thumb: bool = False,
) -> Tuple[str, str, int]:
    """复制本地明文 MP4 视频（或封面缩略图）至 video/ 目录，返回 (文件名, 扩展名, 字节数)。"""
    ext = os.path.splitext(src_path)[1].lstrip(".").lower() or ("jpg" if is_thumb else "mp4")
    suffix = "_thumb" if is_thumb else ""
    filename = f"{stem}{suffix}.{ext}"
    os.makedirs(video_dir, exist_ok=True)
    dst_path = os.path.join(video_dir, filename)
    shutil.copyfile(src_path, dst_path)
    return filename, ext, os.path.getsize(dst_path)


def export_attachment_file(
    src_path: str,
    file_dir: str,
    preferred_name: str,
    used_names: Set[str],
    max_bytes: int = 0,
) -> Optional[Tuple[str, int]]:
    """复制本地明文文件附件至 file/ 目录（保留净化后的原文件名，超限自动跳过）。"""
    if not os.path.isfile(src_path):
        return None
    sz = os.path.getsize(src_path)
    if max_bytes > 0 and sz > max_bytes:
        return None

    from .compressor import sanitize_filename

    raw_name = preferred_name or os.path.basename(src_path)
    base, ext = os.path.splitext(raw_name)
    if not ext:
        ext = os.path.splitext(src_path)[1]
    safe_base = sanitize_filename(base, "file")
    safe_ext = re.sub(r'[<>:"/\\|?*\x00-\x1f\x7f]', "", ext)[:16]
    cand = f"{safe_base}{safe_ext}"
    idx = 2
    while cand.lower() in used_names:
        cand = f"{safe_base}_{idx}{safe_ext}"
        idx += 1
    used_names.add(cand.lower())

    os.makedirs(file_dir, exist_ok=True)
    dst_path = os.path.join(file_dir, cand)
    shutil.copyfile(src_path, dst_path)
    return cand, sz
