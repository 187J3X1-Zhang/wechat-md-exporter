"""本地 Web UI HTTP API、安全令牌校验与会话并发引用计数单元测试。"""

import json
import os
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

from wechat_md_exporter import __version__
from wechat_md_exporter.server import AppState, _locate_web_index, _make_handler


def test_cli_help_and_version_under_cp1252():
    """确保在英文 Windows 默认 cp1252 管道编码下输出中文帮助不报错，且 CLI 参数符合 v2.0.0。"""
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "cp1252"
    r = subprocess.run(
        [sys.executable, "-m", "wechat_md_exporter", "--help"],
        env=env,
        capture_output=True,
        timeout=15,
    )
    assert r.returncode == 0, r.stderr.decode("utf-8", "replace")
    out = r.stdout.decode("utf-8", "replace")
    assert "WeChatMDExporter" in out
    assert "compress" not in out

    r_exp = subprocess.run(
        [sys.executable, "-m", "wechat_md_exporter", "export", "--help"],
        env=env,
        capture_output=True,
        timeout=15,
    )
    assert r_exp.returncode == 0
    exp_out = r_exp.stdout.decode("utf-8", "replace")
    for flag in ("--export-all-media", "--export-voice", "--voice-format", "--export-image", "--export-video", "--export-file", "--max-file-mb"):
        assert flag in exp_out

    r_ver = subprocess.run(
        [sys.executable, "-m", "wechat_md_exporter", "--version"],
        env=env,
        capture_output=True,
        timeout=15,
    )
    assert r_ver.returncode == 0
    assert __version__ in r_ver.stdout.decode("utf-8", "replace")


def _req(url, method="GET", token=None, body=None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {}
    if token is not None:
        headers["X-Auth-Token"] = token
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=5) as resp:
        return resp.status, resp.read().decode("utf-8")


def test_server_auth_html_and_status(tmp_path):
    with open(_locate_web_index(), "r", encoding="utf-8") as f:
        tpl = f.read()
    state = AppState(default_out_dir=str(tmp_path))
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(state, tpl))
    state.server = srv
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        base = f"http://127.0.0.1:{port}"
        # 1. 首页可加载且注入随机 Token 与版本号，不含已移除的旧版压缩标签
        code, html = _req(base + "/")
        assert code == 200
        assert state.token in html
        assert __version__ in html
        assert "WeChat MD Exporter" in html
        assert "旧版 Markdown 压缩" not in html
        assert "wxExportImage" in html and "wxExportVideo" in html and "wxExportFile" in html

        # 2. 无 Token 请求 API 被 403 拒绝（防跨站请求）
        try:
            _req(base + "/api/status")
            assert False, "Expected 403 without token"
        except urllib.error.HTTPError as e:
            assert e.code == 403

        # 3. 携带正确 Token 请求状态正常且含多模态语音能力字段
        code, raw = _req(base + "/api/status", token=state.token)
        assert code == 200
        info = json.loads(raw)
        assert info["app_name"] == "WeChat MD Exporter"
        assert info["version"] == __version__
        assert "silk_decoder_available" in info
        assert "ffmpeg_available" in info
        assert "voice_db_ready" in info
        assert "image_key_ready" in info

        # 4. 已移除的旧版接口返回 404
        try:
            _req(base + "/api/legacy/preview", method="POST", token=state.token, body={})
            assert False, "Expected 404 for removed legacy endpoint"
        except urllib.error.HTTPError as e:
            assert e.code == 404
    finally:
        srv.shutdown()
        srv.server_close()
        state.close(force=True)


def test_appstate_session_refcount_prevents_premature_close():
    class _DummySession:
        def __init__(self):
            self.closed = False

        def close(self):
            self.closed = True

    state = AppState()
    s1 = _DummySession()
    state.session = s1

    # 后台导出持有 s1 引用期间，非强制关闭/替换不会立刻关闭 s1
    acquired = state.acquire_session()
    assert acquired is s1
    state.close(force=False)
    assert not s1.closed

    # 引用释放后自动立即清理 s1
    state.release_session(acquired)
    assert s1.closed
