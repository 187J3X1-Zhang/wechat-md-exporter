"""本地离线 Web UI 服务（仅监听 127.0.0.1，带随机 Token 防跨站访问）。

提供：
- 微信 4.x 数据库自动探测、连接、刷新与会话/多模态就绪状态查询
- 单会话按当前时间跨度、压缩配置与语音/图片/视频/文件开关的实时 Markdown 预览
- 后台异步导出任务 + 进度轮询（通过会话引用计数防止刷新/退出与导出任务竞态）
- Windows 原生文件夹选择对话框及一键打开输出目录
"""

from __future__ import annotations

import atexit
import json
import os
import secrets
import signal
import sys
import threading
import urllib.parse
import uuid
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional

from . import __app_name__, __version__
from .exporter import ExportOptions, export_chats, preview_chat, resolve_time_range
from .media import MediaExportOptions, is_ffmpeg_available, is_silk_decoder_available
from .wechat4 import WeChatDataSession, detect_db_storages, find_weixin_pids


def _locate_web_index() -> str:
    candidates = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(os.path.join(meipass, "wechat_md_exporter", "web", "index.html"))
        candidates.append(os.path.join(meipass, "web", "index.html"))
    candidates.append(os.path.join(os.path.dirname(os.path.abspath(__file__)), "web", "index.html"))
    for p in candidates:
        if os.path.isfile(p):
            return p
    raise FileNotFoundError("未找到内置前端页面 web/index.html")


def _default_output_dir() -> str:
    if getattr(sys, "frozen", False):
        base = os.path.dirname(os.path.abspath(sys.executable))
    else:
        base = os.getcwd()
    return os.path.join(base, "wechat_exports")


def _pick_folder_dialog(initial_dir: str = "") -> str:
    """在独立线程调用 Windows 原生文件夹选择框。"""
    result = [""]

    def _run():
        try:
            import tkinter as tk
            from tkinter import filedialog

            root = tk.Tk()
            root.withdraw()
            root.attributes("-topmost", True)
            chosen = filedialog.askdirectory(
                initialdir=initial_dir if initial_dir and os.path.isdir(initial_dir) else os.path.expanduser("~"),
                title="选择目录",
                parent=root,
            )
            root.destroy()
            result[0] = chosen or ""
        except Exception:
            result[0] = ""

    t = threading.Thread(target=_run, daemon=True)
    t.start()
    t.join(timeout=180)
    return os.path.normpath(result[0]) if result[0] else ""


def _parse_media_options(body: dict) -> MediaExportOptions:
    return MediaExportOptions(
        voice=bool(body.get("export_voice", False)),
        voice_format=(body.get("voice_format") or "wav").strip().lower(),
        image=bool(body.get("export_image", False)),
        image_prefer_hd=bool(body.get("image_prefer_hd", True)),
        video=bool(body.get("export_video", False)),
        file=bool(body.get("export_file", False)),
        max_file_mb=float(body.get("max_file_mb", 100.0)),
    )


class AppState:
    """服务端全局共享状态（线程安全，带会话引用计数防止并发清理竞态）。"""

    def __init__(self, initial_db_dir: Optional[str] = None, default_out_dir: Optional[str] = None) -> None:
        self.token = secrets.token_urlsafe(24)
        self.lock = threading.RLock()
        self.session: Optional[WeChatDataSession] = None
        self._session_refs: Dict[int, int] = {}
        self._retired_sessions: Dict[int, WeChatDataSession] = {}
        self._closing: bool = False
        self.initial_db_dir = initial_db_dir
        self.default_out_dir = os.path.abspath(default_out_dir or _default_output_dir())
        self.load_status: str = "idle"
        self.load_message: str = ""
        self.load_error: str = ""
        self.jobs: Dict[str, dict] = {}
        self.server: Optional[ThreadingHTTPServer] = None

    def acquire_session(self) -> Optional[WeChatDataSession]:
        """获取当前会话快照并递增引用计数，保证使用期间临时解密目录不被提前删除。"""
        with self.lock:
            sess = self.session
            if sess is None or self._closing:
                return None
            sid = id(sess)
            self._session_refs[sid] = self._session_refs.get(sid, 0) + 1
            return sess

    def release_session(self, sess: Optional[WeChatDataSession]) -> None:
        """释放会话引用；若该会话已被替换或服务正在关闭且无残留引用，则立即清理其临时文件。"""
        if sess is None:
            return
        to_close: Optional[WeChatDataSession] = None
        with self.lock:
            sid = id(sess)
            cnt = self._session_refs.get(sid, 0) - 1
            if cnt > 0:
                self._session_refs[sid] = cnt
                return
            self._session_refs.pop(sid, None)
            if sid in self._retired_sessions:
                to_close = self._retired_sessions.pop(sid)
        if to_close is not None:
            to_close.close()

    def _retire_current_locked(self) -> Optional[WeChatDataSession]:
        old = self.session
        self.session = None
        if old is None:
            return None
        sid = id(old)
        if self._session_refs.get(sid, 0) > 0:
            self._retired_sessions[sid] = old
            return None
        return old

    def close(self, force: bool = False) -> None:
        """安全关闭全部会话。force=True 时用于进程退出收尾，立即清理全部临时目录。"""
        to_close: List[WeChatDataSession] = []
        with self.lock:
            self._closing = True
            old = self._retire_current_locked()
            if old is not None:
                to_close.append(old)
            if force:
                to_close.extend(self._retired_sessions.values())
                self._retired_sessions.clear()
                self._session_refs.clear()
            else:
                ready_sids = [
                    sid for sid in self._retired_sessions if self._session_refs.get(sid, 0) <= 0
                ]
                for sid in ready_sids:
                    to_close.append(self._retired_sessions.pop(sid))
        for sess in to_close:
            sess.close()

    def connect_session(self, db_dir: Optional[str] = None) -> dict:
        with self.lock:
            self._closing = False
            self.load_status = "loading"
            self.load_error = ""
            self.load_message = "正在初始化..."
        try:
            new_sess = WeChatDataSession(db_dir=db_dir or self.initial_db_dir)

            def _cb(msg: str) -> None:
                with self.lock:
                    self.load_message = msg

            new_sess.load(progress_cb=_cb)
            to_close: Optional[WeChatDataSession] = None
            with self.lock:
                to_close = self._retire_current_locked()
                self.session = new_sess
                self.load_status = "ready"
                self.load_message = "就绪"
                status_dict = self.get_status_dict()
            if to_close is not None:
                to_close.close()
            return status_dict
        except Exception as exc:
            with self.lock:
                self.load_status = "error"
                self.load_error = str(exc)
                self.load_message = ""
            raise

    def get_status_dict(self) -> dict:
        with self.lock:
            storages = detect_db_storages()
            pids = find_weixin_pids()
            sess = self.session
            base = {
                "app_name": __app_name__,
                "version": __version__,
                "status": self.load_status,
                "message": self.load_message,
                "error": self.load_error,
                "weixin_running": bool(pids),
                "detected_storages": storages,
                "default_out_dir": self.default_out_dir,
                "silk_decoder_available": is_silk_decoder_available(),
                "ffmpeg_available": is_ffmpeg_available(),
            }
            if sess is not None:
                counts = {"private": 0, "group": 0, "openim": 0, "system": 0}
                total_msgs = 0
                for c in sess.chats.values():
                    counts[c.category] = counts.get(c.category, 0) + 1
                    total_msgs += c.message_count
                base.update({
                    "connected": True,
                    "db_dir": sess.db_dir,
                    "account": sess.account,
                    "wxid": sess.self_wxid,
                    "self_nick": sess.self_nick,
                    "total_chats": len(sess.chats),
                    "total_messages": total_msgs,
                    "counts": counts,
                    "voice_db_ready": bool(getattr(sess, "voice_db_ready", False)),
                    "voice_count": int(getattr(sess, "voice_count", 0)),
                    "image_key_ready": bool(getattr(sess, "image_key_ready", False)),
                    "indexed_image_count": int(getattr(sess, "indexed_image_count", 0)),
                    "indexed_video_count": int(getattr(sess, "indexed_video_count", 0)),
                    "indexed_file_count": int(getattr(sess, "indexed_file_count", 0)),
                    "missing_media_dbs": list(getattr(sess, "missing_media_dbs", [])),
                })
                return base
            base.update({
                "connected": False,
                "db_dir": self.initial_db_dir or (storages[0]["db_dir"] if storages else ""),
                "account": "",
                "wxid": "",
                "self_nick": "",
                "total_chats": 0,
                "total_messages": 0,
                "counts": {"private": 0, "group": 0, "openim": 0, "system": 0},
                "voice_db_ready": False,
                "voice_count": 0,
                "image_key_ready": False,
                "indexed_image_count": 0,
                "indexed_video_count": 0,
                "indexed_file_count": 0,
                "missing_media_dbs": [],
            })
            return base


def _make_handler(state: AppState, html_template: str):
    rendered_html = html_template.replace("__APP_TOKEN__", state.token).replace(
        "__APP_VERSION__", __version__
    ).encode("utf-8")

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args) -> None:
            pass

        def _send_json(self, payload: Any, status: int = 200) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _check_auth(self) -> bool:
            tok = self.headers.get("X-Auth-Token", "")
            if not secrets.compare_digest(tok, state.token):
                self._send_json({"error": "无效的本地会话令牌，请刷新页面。"}, status=403)
                return False
            return True

        def _read_json(self) -> dict:
            length = int(self.headers.get("Content-Length") or "0")
            if length <= 0:
                return {}
            if length > 16 * 1024 * 1024:
                raise ValueError("请求体过大（上限 16 MB）")
            raw = self.rfile.read(length)
            return json.loads(raw.decode("utf-8"))

        def do_GET(self) -> None:
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)

            if path in ("/", "/index.html"):
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(rendered_html)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(rendered_html)
                return

            if not self._check_auth():
                return

            try:
                if path == "/api/status":
                    self._send_json(state.get_status_dict())
                    return

                if path == "/api/chats":
                    sess = state.acquire_session()
                    if sess is None:
                        self._send_json({"chats": [], "connected": False})
                        return
                    try:
                        chats = [c.to_dict() for c in sess.chats.values()]
                    finally:
                        state.release_session(sess)
                    chats.sort(key=lambda x: (-x["message_count"], -x["last_ts"]))
                    self._send_json({"chats": chats, "connected": True})
                    return

                if path == "/api/export/status":
                    job_id = (qs.get("job_id") or [""])[0]
                    with state.lock:
                        job = state.jobs.get(job_id)
                        if not job:
                            self._send_json({"error": "任务不存在"}, status=404)
                            return
                        self._send_json(dict(job))
                    return

                self._send_json({"error": f"未知接口: {path}"}, status=404)
            except Exception as exc:
                self._send_json({"error": str(exc)}, status=500)

        def do_POST(self) -> None:
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path

            if not self._check_auth():
                return

            try:
                body = self._read_json()

                if path == "/api/connect":
                    db_dir = (body.get("db_dir") or "").strip() or None
                    info = state.connect_session(db_dir=db_dir)
                    self._send_json(info)
                    return

                if path == "/api/preview":
                    sess = state.acquire_session()
                    if sess is None:
                        self._send_json({"error": "请先连接微信数据库"}, status=400)
                        return
                    try:
                        username = (body.get("username") or "").strip()
                        if not username:
                            self._send_json({"error": "缺少会话 username"}, status=400)
                            return
                        opts = ExportOptions(
                            compression=body.get("compression") or "compact",
                            merge_minutes=int(body.get("merge_minutes") or 5),
                            preset=body.get("preset") or "all",
                            since=(body.get("since") or "").strip() or None,
                            until=(body.get("until") or "").strip() or None,
                            media=_parse_media_options(body),
                        )
                        max_msgs = int(body.get("max_messages") or 250)
                        res = preview_chat(sess, username, opts, max_messages=max_msgs)
                        self._send_json(res)
                    finally:
                        state.release_session(sess)
                    return

                if path == "/api/export":
                    sess = state.acquire_session()
                    if sess is None:
                        self._send_json({"error": "请先连接微信数据库"}, status=400)
                        return
                    try:
                        usernames = [str(u) for u in (body.get("usernames") or []) if str(u).strip()]
                        if not usernames:
                            state.release_session(sess)
                            self._send_json({"error": "请至少勾选 1 个会话"}, status=400)
                            return
                        out_dir = (body.get("out_dir") or "").strip() or state.default_out_dir
                        opts = ExportOptions(
                            out_dir=out_dir,
                            compression=body.get("compression") or "compact",
                            merge_minutes=int(body.get("merge_minutes") or 5),
                            preset=body.get("preset") or "all",
                            since=(body.get("since") or "").strip() or None,
                            until=(body.get("until") or "").strip() or None,
                            min_kb=float(body.get("min_kb") or 0.0),
                            generate_index=bool(body.get("generate_index", True)),
                            merge_single_file=bool(body.get("merge_single_file", False)),
                            media=_parse_media_options(body),
                        )
                        resolve_time_range(opts.preset, opts.since, opts.until)
                    except Exception:
                        state.release_session(sess)
                        raise

                    job_id = uuid.uuid4().hex[:12]
                    with state.lock:
                        state.jobs[job_id] = {
                            "job_id": job_id,
                            "state": "running",
                            "done": 0,
                            "total": len(usernames),
                            "current": "",
                            "result": None,
                            "error": None,
                        }

                    def _worker() -> None:
                        try:
                            def _prog(done: int, total: int, cur_name: str) -> None:
                                with state.lock:
                                    state.jobs[job_id]["done"] = done
                                    state.jobs[job_id]["total"] = total
                                    state.jobs[job_id]["current"] = cur_name

                            res = export_chats(sess, usernames, opts, progress_cb=_prog)
                            with state.lock:
                                state.jobs[job_id]["state"] = "done"
                                state.jobs[job_id]["done"] = len(usernames)
                                state.jobs[job_id]["result"] = res
                        except Exception as exc:
                            with state.lock:
                                state.jobs[job_id]["state"] = "error"
                                state.jobs[job_id]["error"] = str(exc)
                        finally:
                            state.release_session(sess)

                    threading.Thread(target=_worker, daemon=True).start()
                    self._send_json({"job_id": job_id})
                    return

                if path == "/api/dialog/folder":
                    chosen = _pick_folder_dialog((body.get("initial_dir") or "").strip())
                    self._send_json({"path": chosen})
                    return

                if path == "/api/open-path":
                    target = (body.get("path") or "").strip()
                    if not target or not os.path.exists(target):
                        self._send_json({"error": f"路径不存在：{target}"}, status=404)
                        return
                    if sys.platform == "win32":
                        os.startfile(target)
                    self._send_json({"ok": True})
                    return

                if path == "/api/shutdown":
                    self._send_json({"ok": True, "message": "服务正在安全关闭并清理临时文件..."})

                    def _stop() -> None:
                        if state.server is not None:
                            state.server.shutdown()

                    threading.Thread(target=_stop, daemon=True).start()
                    return

                self._send_json({"error": f"未知接口: {path}"}, status=404)
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=400)
            except Exception as exc:
                self._send_json({"error": str(exc)}, status=500)

    return Handler


def start_web_server(
    host: str = "127.0.0.1",
    port: int = 0,
    open_browser: bool = True,
    db_dir: Optional[str] = None,
    out_dir: Optional[str] = None,
) -> None:
    """启动本地 Web UI 服务器并保持阻塞，直到用户关闭或按下 Ctrl+C。"""
    html_path = _locate_web_index()
    with open(html_path, "r", encoding="utf-8") as f:
        html_template = f.read()

    state = AppState(initial_db_dir=db_dir, default_out_dir=out_dir)
    atexit.register(lambda: state.close(force=True))

    handler_cls = _make_handler(state, html_template)
    server = ThreadingHTTPServer((host, port), handler_cls)
    state.server = server
    actual_port = server.server_address[1]
    url = f"http://{host}:{actual_port}/"

    print(f"{__app_name__} v{__version__}")
    print(f"本地离线界面已启动: {url}")
    print("提示：关闭前请点击页面右上角「安全退出」或在此窗口按 Ctrl+C，临时解密数据会自动清除。")

    if open_browser:
        threading.Timer(0.35, lambda: webbrowser.open(url)).start()

    def _sig_handler(_signum, _frame) -> None:
        threading.Thread(target=server.shutdown, daemon=True).start()

    try:
        signal.signal(signal.SIGINT, _sig_handler)
        if hasattr(signal, "SIGTERM"):
            signal.signal(signal.SIGTERM, _sig_handler)
    except ValueError:
        pass

    _win_handler_ref = None
    if sys.platform == "win32":
        try:
            import ctypes
            _CTRL_HANDLER = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_uint)

            def _on_console_ctrl(ctrl_type: int) -> bool:
                if ctrl_type in (0, 2, 5, 6):
                    state.close(force=True)
                return False

            _win_handler_ref = _CTRL_HANDLER(_on_console_ctrl)
            ctypes.windll.kernel32.SetConsoleCtrlHandler(_win_handler_ref, True)
        except Exception:
            pass

    try:
        server.serve_forever()
    finally:
        server.server_close()
        state.close(force=True)
        print("已清理全部临时解密文件并安全退出。")
