"""导出服务、日期预设、过滤与 INDEX.md 单元测试（无需真实微信数据库）。"""

import datetime
import os
import pytest

from wechat_md_exporter.exporter import (
    ExportOptions,
    export_chats,
    filter_chats,
    preview_chat,
    resolve_time_range,
)
from wechat_md_exporter.wechat4 import ChatSummary


class FakeSession:
    """模拟 WeChatDataSession 用于端到端导出与预览测试。"""

    def __init__(self):
        self.self_wxid = "wxid_me"
        self.self_nick = "测试账号"
        self.contacts = {
            "wxid_alice": {"remark": "Alice", "nick_name": "小爱", "alias": "", "local_type": 1},
            "wxid_short": {"remark": "短聊", "nick_name": "Short", "alias": "", "local_type": 1},
            "100@chatroom": {"remark": "", "nick_name": "研发群", "alias": "", "local_type": 2},
        }
        self.name_map = {
            "wxid_me": "测试账号",
            "wxid_alice": "Alice",
            "wxid_short": "短聊",
            "100@chatroom": "研发群",
        }
        self.chats = {
            "wxid_alice": ChatSummary("wxid_alice", "aaa111", "Alice", "Alice", "小爱", "private", 100, 1776000000, 1777000000, "2026-04-12", "2026-04-24"),
            "wxid_short": ChatSummary("wxid_short", "bbb222", "短聊", "短聊", "Short", "private", 1, 1776000000, 1776000000, "2026-04-12", "2026-04-12"),
            "100@chatroom": ChatSummary("100@chatroom", "ccc333", "研发群", "", "研发群", "group", 50, 1776500000, 1777000000, "2026-04-18", "2026-04-24"),
        }
        base_ts = int(datetime.datetime(2026, 4, 20, 10, 0, 0).timestamp())
        self._msgs = {
            "wxid_alice": [
                (1, "wxid_alice" if i % 2 == 0 else "wxid_me", base_ts + i * 30, f"这是第 {i} 条较长的测试聊天消息内容，用来撑大体积以便验证过滤。", None)
                for i in range(60)
            ],
            "wxid_short": [
                (1, "wxid_short", base_ts, "你好", None),
            ],
            "100@chatroom": [
                (1, "wxid_alice", base_ts + 10, "wxid_alice:\n群里发个通知", None),
                (1, "wxid_me", base_ts + 40, "收到", None),
            ],
        }

    def fetch_raw_messages(self, username, since_ts=None, until_ts=None):
        rows = self._msgs.get(username, [])
        out = []
        for r in rows:
            ts = r[2]
            if since_ts is not None and ts < since_ts:
                continue
            if until_ts is not None and ts > until_ts:
                continue
            out.append(r)
        return out


def test_resolve_time_range_presets_and_validation():
    now = datetime.datetime(2026, 12, 28, 15, 0, 0)
    s, u, lbl = resolve_time_range("7d", now=now)
    assert s == int(datetime.datetime(2026, 12, 22, 0, 0, 0).timestamp())
    assert u is None
    assert "近 7 天" in lbl

    s2, u2, _ = resolve_time_range("year", now=now)
    assert s2 == int(datetime.datetime(2026, 1, 1, 0, 0, 0).timestamp())

    with pytest.raises(ValueError):
        resolve_time_range("custom", since="2026-06-10", until="2026-06-01")


def test_filter_chats_scope_keywords_and_wxids():
    sess = FakeSession()
    all_chats = list(sess.chats.values())
    assert len(filter_chats(all_chats, scope="private")) == 2
    assert len(filter_chats(all_chats, scope="group")) == 1
    assert [c.username for c in filter_chats(all_chats, scope="all", keywords=["研发"])] == ["100@chatroom"]
    assert [c.username for c in filter_chats(all_chats, wxids=["wxid_alice"])] == ["wxid_alice"]


def test_export_with_min_kb_and_index(tmp_path):
    sess = FakeSession()
    opts = ExportOptions(
        out_dir=str(tmp_path),
        compression="compact",
        min_kb=1.0,  # 短聊只有 ~200B 会被跳过，Alice ~4KB 会保留
        generate_index=True,
    )
    res = export_chats(sess, ["wxid_alice", "wxid_short"], opts)
    assert res["exported_chats"] == 1
    assert res["skipped_small"] == 1
    assert os.path.isfile(tmp_path / "私聊" / "Alice.md")
    assert not (tmp_path / "私聊" / "短聊.md").exists()
    assert os.path.isfile(tmp_path / "INDEX.md")


def test_export_merge_single_file_and_preview(tmp_path):
    sess = FakeSession()
    opts = ExportOptions(out_dir=str(tmp_path), merge_single_file=True)
    res = export_chats(sess, ["wxid_alice", "100@chatroom"], opts)
    assert res["exported_chats"] == 2
    assert res["merged_file_path"] and os.path.isfile(res["merged_file_path"])
    content = open(res["merged_file_path"], encoding="utf-8").read()
    assert "# Alice" in content and "# 研发群" in content and "群里发个通知" in content

    pv = preview_chat(sess, "wxid_alice", ExportOptions(), max_messages=10)
    assert pv["truncated"] is True
    assert pv["stats"]["raw_messages"] == 60
    assert pv["stats"]["estimated_kb"] > 1.0
