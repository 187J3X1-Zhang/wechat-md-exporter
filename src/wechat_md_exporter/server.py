"""本地离线 Web UI 服务（仅监听 127.0.0.1，带随机 Token 防跨站访问）。

提供：
- 微信 4.x 数据库自动探测、连接、刷新与会话列表查询
- 单会话按当前时间跨度与压缩配置的实时 Markdown 预览
- 后台异步导出任务 + 进度轮询
- 旧版未压缩 Markdown 聊天记录预览与批量压缩
- Windows 原生文件夹/文件选择对话框及一键打开输出目录
"""

from __future__ import annotations

import atexit
import datetime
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
from .compressor import compress_legacy_markdown
from .exporter import ExportOptions, export_chats, preview_chat, resolve_time_range
from .wechat4 import WeChatDataSession, detect_db_storages, find_weixin_pids


def _locate_web_index() -> str:
    # 兼容 PyInstaller 打包后的 _MEIPASS 路径与正常源码包路径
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


def _pick_files_dialog(initial_dir: str = "") -> List[str]:
    """在独立线程调用 Windows 原生多文件选择框。"""
    result: List[str] = []

    def _run():
        try:
            import tkinter as tk
            from tkinter import filedialog

            root = tk.Tk()
            root.withdraw()
            root.attributes("-topmost", True)
            chosen = filedialog.askopenfilenames(
                initialdir=initial_dir if initial_dir and os.path.isdir(initial_dir) else os.path.expanduser("~"),
                title="选择旧版未压缩聊天记录（支持多选）",
                filetypes=[("Markdown / 文本文件", "*.md *.txt"), ("所有文件", "*.*")],
                parent=root,
            )
            root.destroy()
            result.extend(os.path.normpath(p) for p in (chosen or []))
        except Exception:
            pass

    t = threading.Thread(target=_run, daemon=True)
    t.start()
    t.join(timeout=180)
    return result


class AppState:
    """服务端全局共享状态（线程安全）。"""

    def __init__(self, initial_db_dir: Optional[str] = None, default_out_dir: Optional[str] = None) -> None:
        self.token = secrets.token_urlsafe(24)
        self.lock = threading.RLock()
        self.session: Optional[WeChatDataSession] = None
        self.initial_db_dir = initial_db_dir
        self.default_out_dir = os.path.abspath(default_out_dir or _default_output_dir())
        self.load_status: str = "idle"  # idle | loading | ready | error
        self.load_message: str = ""
        self.load_error: str = ""
        self.jobs: Dict[str, dict] = {}
        self.server: Optional[ThreadingHTTPServer] = None

    def close(self) -> None:
        with self.lock:
            if self.session is not None:
                self.session.close()
                self.session = None

    def connect_session(self, db_dir: Optional[str] = None) -> dict:
        with self.lock:
            self.load_status = "loading"
            self.load_error = ""
            self.load_message = "正在初始化..."
        try:
            new_sess = WeChatDataSession(db_dir=db_dir or self.initial_db_dir)

            def _cb(msg: str) -> None:
                with self.lock:
                    self.load_message = msg

            new_sess.load(progress_cb=_cb)
            with self.lock:
                if self.session is not None:
                    self.session.close()
                self.session = new_sess
                self.load_status = "ready"
                self.load_message = "就绪"
                return self.get_status_dict()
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
            if sess is not None:
                counts = {"private": 0, "group": 0, "openim": 0, "system": 0}
                total_msgs = 0
                for c in sess.chats.values():
                    counts[c.category] = counts.get(c.category, 0) + 1
                    total_msgs += c.message_count
                return {
                    "app_name": __app_name__,
                    "version": __version__,
                    "status": self.load_status,
                    "message": self.load_message,
                    "error": self.load_error,
                    "weixin_running": bool(pids),
                    "detected_storages": storages,
                    "default_out_dir": self.default_out_dir,
                    "connected": True,
                    "db_dir": sess.db_dir,
                    "account": sess.account,
                    "wxid": sess.self_wxid,
                    "self_nick": sess.self_nick,
                    "total_chats": len(sess.chats),
                    "total_messages": total_msgs,
                    "counts": counts,
                }
            return {
                "app_name": __app_name__,
                "version": __version__,
                "status": self.load_status,
                "message": self.load_message,
                "error": self.load_error,
                "weixin_running": bool(pids),
                "detected_storages": storages,
                "default_out_dir": self.default_out_dir,
                "connected": False,
                "db_dir": self.initial_db_dir or (storages[0]["db_dir"] if storages else ""),
                "account": "",
                "wxid": "",
                "self_nick": "",
                "total_chats": 0,
                "total_messages": 0,
                "counts": {"private": 0, "group": 0, "openim": 0, "system": 0},
            }


def _make_handler(state: AppState, html_template: str):
    rendered_html = html_template.replace("__APP_TOKEN__", state.token).replace(
        "__APP_VERSION__", __version__
    ).encode("utf-8")

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args) -> None:
            # 保持控制台安静整洁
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
            if length > 64 * 1024 * 1024:
                raise ValueError("请求体过大（上限 64 MB）")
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
                    with state.lock:
                        sess = state.session
                        if sess is None:
                            self._send_json({"chats": [], "connected": False})
                            return
                        chats = [c.to_dict() for c in sess.chats.values()]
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
                    with state.lock:
                        sess = state.session
                        if sess is None:
                            self._send_json({"error": "请先连接微信数据库"}, status=400)
                            return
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
                    )
                    max_msgs = int(body.get("max_messages") or 250)
                    res = preview_chat(sess, username, opts, max_messages=max_msgs)
                    self._send_json(res)
                    return

                if path == "/api/export":
                    with state.lock:
                        sess = state.session
                        if sess is None:
                            self._send_json({"error": "请先连接微信数据库"}, status=400)
                            return
                    usernames = [str(u) for u in (body.get("usernames") or []) if str(u).strip()]
                    if not usernames:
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
                    )
                    # 提前校验日期范围合法性
                    resolve_time_range(opts.preset, opts.since, opts.until)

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

                    threading.Thread(target=_worker, daemon=True).start()
                    self._send_json({"job_id": job_id})
                    return

                if path == "/api/legacy/preview":
                    raw_text = body.get("content")
                    filename = (body.get("filename") or "聊天记录.md").strip()
                    file_path = (body.get("file_path") or "").strip()
                    if raw_text is None and file_path:
                        if not os.path.isfile(file_path):
                            self._send_json({"error": f"文件不存在：{file_path}"}, status=404)
                            return
                        with open(file_path, "r", encoding="utf-8-sig", errors="replace") as f:
                            raw_text = f.read()
                        filename = os.path.basename(file_path)
                    if not raw_text:
                        self._send_json({"error": "文件内容为空"}, status=400)
                        return

                    since_ts, until_ts, range_label = resolve_time_range(
                        body.get("preset") or "all",
                        (body.get("since") or "").strip() or None,
                        (body.get("until") or "").strip() or None,
                    )
                    default_title = os.path.splitext(filename)[0] or "聊天记录"
                    md_text, st = compress_legacy_markdown(
                        raw_text,
                        default_title=default_title,
                        compression=body.get("compression") or "compact",
                        merge_minutes=int(body.get("merge_minutes") or 5),
                        since_ts=since_ts,
                        until_ts=until_ts,
                    )
                    preview_lines = md_text.splitlines()
                    truncated = len(preview_lines) > 400
                    preview_md = "\n".join(preview_lines[:400]) + ("\n\n> …（预览仅显示前 400 行，保存/下载将输出完整内容）\n" if truncated else "")
                    self._send_json({
                        "filename": filename,
                        "range_label": range_label,
                        "truncated": truncated,
                        "preview_markdown": preview_md,
                        "full_markdown": md_text if body.get("include_full") else None,
                        "stats": st,
                    })
                    return

                if path == "/api/legacy/compress":
                    since_ts, until_ts, range_label = resolve_time_range(
                        body.get("preset") or "all",
                        (body.get("since") or "").strip() or None,
                        (body.get("until") or "").strip() or None,
                    )
                    compression = body.get("compression") or "compact"
                    merge_minutes = int(body.get("merge_minutes") or 5)
                    out_dir = (body.get("out_dir") or "").strip()
                    suffix = (body.get("suffix") or "_压缩").strip() or "_压缩"
                    files_payload = body.get("files") or []
                    if not files_payload:
                        self._send_json({"error": "请先选择或拖入至少一个旧版 .md 文件"}, status=400)
                        return

                    results = []
                    for item in files_payload:
                        fpath = (item.get("file_path") or "").strip()
                        fname = (item.get("filename") or (os.path.basename(fpath) if fpath else "聊天记录.md")).strip()
                        content = item.get("content")
                        if content is None and fpath:
                            with open(fpath, "r", encoding="utf-8-sig", errors="replace") as f:
                                content = f.read()
                        if not content:
                            results.append({"filename": fname, "ok": False, "error": "文件内容为空"})
                            continue
                        try:
                            stem = os.path.splitext(fname)[0]
                            md_text, st = compress_legacy_markdown(
                                content,
                                default_title=stem,
                                compression=compression,
                                merge_minutes=merge_minutes,
                                since_ts=since_ts,
                                until_ts=until_ts,
                            )
                            target_dir = out_dir or (os.path.dirname(fpath) if fpath else state.default_out_dir)
                            os.makedirs(target_dir, exist_ok=True)
                            out_path = os.path.join(target_dir, f"{stem}{suffix}.md")
                            with open(out_path, "w", encoding="utf-8", newline="\n") as f:
                                f.write(md_text)
                            results.append({
                                "filename": fname,
                                "ok": True,
                                "out_path": out_path,
                                "stats": st,
                            })
                        except Exception as exc:
                            results.append({"filename": fname, "ok": False, "error": str(exc)})
                    self._send_json({"range_label": range_label, "results": results})
                    return

                if path == "/api/dialog/folder":
                    chosen = _pick_folder_dialog((body.get("initial_dir") or "").strip())
                    self._send_json({"path": chosen})
                    return

                if path == "/api/dialog/files":
                    files = _pick_files_dialog((body.get("initial_dir") or "").strip())
                    items = []
                    for p in files:
                        try:
                            sz = os.path.getsize(p)
                        except OSError:
                            sz = 0
                        items.append({"file_path": p, "filename": os.path.basename(p), "size": sz})
                    self._send_json({"files": items})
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
    atexit.register(state.close)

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

    # Windows 关闭控制台窗口（CTRL_CLOSE_EVENT）时同步清理临时解密文件
    _win_handler_ref = None
    if sys.platform == "win32":
        try:
            import ctypes
            _CTRL_HANDLER = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_uint)

            def _on_console_ctrl(ctrl_type: int) -> bool:
                if ctrl_type in (0, 2, 5, 6):  # CTRL_C, CTRL_CLOSE, LOGOFF, SHUTDOWN
                    state.close()
                return False

            _win_handler_ref = _CTRL_HANDLER(_on_console_ctrl)
            ctypes.windll.kernel32.SetConsoleCtrlHandler(_win_handler_ref, True)
        except Exception:
            pass

    try:
        server.serve_forever()
    finally:
        server.server_close()
        state.close()
        print("已清理全部临时解密文件并安全退出。")
