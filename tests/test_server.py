"""本地 Web UI HTTP API 与安全令牌校验单元测试。"""

import json
import os
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

from wechat_md_exporter.server import AppState, _locate_web_index, _make_handler


def test_cli_help_under_cp1252():
    """确保在英文 Windows 默认 cp1252 管道编码下输出中文帮助不报错。"""
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "cp1252"
    r = subprocess.run(
        [sys.executable, "-m", "wechat_md_exporter", "--help"],
        env=env,
        capture_output=True,
        timeout=15,
    )
    assert r.returncode == 0, r.stderr.decode("utf-8", "replace")
    assert "WeChatMDExporter" in r.stdout.decode("utf-8", "replace")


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


def test_server_auth_html_and_legacy_endpoints(tmp_path):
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
        # 1. 首页可加载且注入随机 Token
        code, html = _req(base + "/")
        assert code == 200
        assert state.token in html
        assert "WeChat MD Exporter" in html

        # 2. 无 Token 请求 API 被 403 拒绝（防跨站请求）
        try:
            _req(base + "/api/status")
            assert False, "Expected 403 without token"
        except urllib.error.HTTPError as e:
            assert e.code == 403

        # 3. 携带正确 Token 请求状态正常
        code, raw = _req(base + "/api/status", token=state.token)
        assert code == 200
        info = json.loads(raw)
        assert info["app_name"] == "WeChat MD Exporter"

        # 4. 旧版 MD 预览与批量压缩 API
        sample_md = "## 2026-05-01\n\n**她** · 10:00:01\n你好\n\n**她** · 10:01:05\n在吗\n"
        code, raw = _req(
            base + "/api/legacy/preview",
            method="POST",
            token=state.token,
            body={"filename": "sample.md", "content": sample_md, "compression": "compact"},
        )
        assert code == 200
        pv = json.loads(raw)
        assert pv["stats"]["raw_messages"] == 2
        assert pv["stats"]["blocks"] == 1

        code, raw = _req(
            base + "/api/legacy/compress",
            method="POST",
            token=state.token,
            body={
                "files": [{"filename": "sample.md", "content": sample_md}],
                "out_dir": str(tmp_path),
                "compression": "compact",
            },
        )
        assert code == 200
        res = json.loads(raw)
        assert res["results"][0]["ok"] is True
        assert (tmp_path / "sample_压缩.md").is_file()
    finally:
        srv.shutdown()
        srv.server_close()
        state.close()
