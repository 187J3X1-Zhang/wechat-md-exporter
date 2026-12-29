"""导出服务、日期预设、过滤、群昵称解析与多模态语音目录导出单元测试（无需真实微信数据库）。"""

import datetime
import math
import os
import struct
import pysilk
import pytest

from wechat_md_exporter.exporter import (
    ExportOptions,
    export_chats,
    filter_chats,
    preview_chat,
    resolve_time_range,
)
from wechat_md_exporter.media import MediaExportOptions
from wechat_md_exporter.wechat4 import ChatSummary, RawMessage


def _synth_silk() -> bytes:
    sr = 24000
    pcm = b"".join(struct.pack("<h", int(10000 * math.sin(2 * math.pi * 440 * i / sr))) for i in range(sr // 2))
    return pysilk.encode(pcm, sample_rate=sr)


class _FakeVoiceReader:
    def __init__(self, blobs):
        self._blobs = blobs

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None

    def get_blob(self, server_id, chat_username="", local_id=0):
        return self._blobs.get(server_id)


class FakeSession:
    """模拟 WeChatDataSession 用于端到端文本与多模态语音导出测试。"""

    def __init__(self):
        self.self_wxid = "wxid_me"
        self.self_nick = "测试账号"
        self.contacts = {
            "wxid_alice": {"remark": "Alice", "nick_name": "小爱", "alias": "", "local_type": 1},
            "wxid_bob": {"remark": "", "nick_name": "小博", "alias": "", "local_type": 1},
            "wxid_short": {"remark": "短聊", "nick_name": "Short", "alias": "", "local_type": 1},
            "100@chatroom": {"remark": "", "nick_name": "研发群", "alias": "", "local_type": 2},
        }
        self.name_map = {
            "wxid_me": "测试账号",
            "wxid_alice": "Alice",
            "wxid_bob": "小博",
            "wxid_short": "短聊",
            "100@chatroom": "研发群",
        }
        self.room_member_nicks = {
            "100@chatroom": {
                "wxid_bob": "后端-老博",  # 无好友备注时，群聊应优先显示群昵称
                "wxid_alice": "Alice群名",  # 有好友备注 Alice 时，仍优先显示备注
            }
        }
        self.chats = {
            "wxid_alice": ChatSummary("wxid_alice", "aaa111", "Alice", "Alice", "小爱", "private", 100, 1776000000, 1777000000, "2026-04-12", "2026-04-24"),
            "wxid_short": ChatSummary("wxid_short", "bbb222", "短聊", "短聊", "Short", "private", 2, 1776000000, 1776000010, "2026-04-12", "2026-04-12"),
            "100@chatroom": ChatSummary("100@chatroom", "ccc333", "研发群", "", "研发群", "group", 50, 1776500000, 1777000000, "2026-04-18", "2026-04-24"),
        }
        base_ts = int(datetime.datetime(2026, 4, 20, 10, 0, 0).timestamp())
        silk_blob = _synth_silk()
        self._voice_blobs = {9001: silk_blob, 9002: silk_blob}
        self.voice_db_ready = True
        self.voice_count = len(self._voice_blobs)

        alice_msgs = [
            RawMessage(i + 1, 1000 + i, 1, "wxid_alice" if i % 2 == 0 else "wxid_me", base_ts + i * 30, f"这是第 {i} 条较长的测试聊天消息内容，用来撑大体积以便验证过滤。", None)
            for i in range(60)
        ]
        alice_msgs.append(
            RawMessage(61, 9001, 34, "wxid_alice", base_ts + 2000, '<msg><voicemsg voicelength="5200" transtext="语音转文字测试"/></msg>', None)
        )
        self._msgs = {
            "wxid_alice": alice_msgs,
            "wxid_short": [
                RawMessage(1, 2001, 1, "wxid_short", base_ts, "你好", None),
                RawMessage(2, 9002, 34, "wxid_short", base_ts + 10, '<msg><voicemsg voicelength="3000"/></msg>', None),
            ],
            "100@chatroom": [
                RawMessage(1, 3001, 1, "wxid_alice", base_ts + 10, "wxid_alice:\n群里发个通知", None),
                RawMessage(2, 3002, 1, "wxid_bob", base_ts + 20, "wxid_bob:\n收到没问题", None),
                RawMessage(3, 3003, 1, "wxid_me", base_ts + 40, "收到", None),
            ],
        }

    def resolve_sender_name(self, chat_username, sender_wxid, is_group, default_title):
        if sender_wxid == self.self_wxid:
            return "我"
        cinfo = self.contacts.get(sender_wxid)
        if cinfo and cinfo.get("remark"):
            return cinfo["remark"]
        if is_group:
            rn = self.room_member_nicks.get(chat_username, {}).get(sender_wxid)
            if rn:
                return rn
        if cinfo and cinfo.get("nick_name"):
            return cinfo["nick_name"]
        return self.name_map.get(sender_wxid, sender_wxid or default_title)

    def has_voice_blob(self, server_id, chat_username="", local_id=0):
        return server_id in self._voice_blobs

    def open_voice_reader(self):
        return _FakeVoiceReader(self._voice_blobs)

    def fetch_raw_messages(self, username, since_ts=None, until_ts=None):
        rows = self._msgs.get(username, [])
        out = []
        for r in rows:
            if since_ts is not None and r.create_time < since_ts:
                continue
            if until_ts is not None and r.create_time > until_ts:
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


def test_export_text_only_with_min_kb_and_index(tmp_path):
    sess = FakeSession()
    opts = ExportOptions(
        out_dir=str(tmp_path),
        compression="compact",
        min_kb=1.0,
        generate_index=True,
    )
    res = export_chats(sess, ["wxid_alice", "wxid_short"], opts)
    assert res["exported_chats"] == 1
    assert res["skipped_small"] == 1
    assert os.path.isfile(tmp_path / "私聊" / "Alice.md")
    assert not (tmp_path / "私聊" / "短聊.md").exists()
    assert os.path.isfile(tmp_path / "INDEX.md")
    # 纯文本模式仍会自动提取微信内置转文字
    alice_md = (tmp_path / "私聊" / "Alice.md").read_text(encoding="utf-8")
    assert '[语音 5"] 语音转文字测试' in alice_md


def test_export_voice_bundle_layout_and_min_kb_cleanup(tmp_path):
    sess = FakeSession()
    opts = ExportOptions(
        out_dir=str(tmp_path),
        compression="compact",
        min_kb=1.0,  # 短聊会被跳过，且不应残留孤立的 voice 文件或目录
        generate_index=True,
        media=MediaExportOptions(voice=True, voice_format="wav"),
    )
    res = export_chats(sess, ["wxid_alice", "wxid_short"], opts)
    assert res["exported_chats"] == 1
    assert res["skipped_small"] == 1
    assert res["exported_voices"] == 1
    assert res["voice_bytes"] > 10000

    alice_bundle = tmp_path / "私聊" / "Alice"
    alice_md_path = alice_bundle / "Alice.md"
    voice_dir = alice_bundle / "voice"
    assert alice_md_path.is_file()
    assert voice_dir.is_dir()
    wavs = list(voice_dir.glob("*.wav"))
    assert len(wavs) == 1
    alice_md = alice_md_path.read_text(encoding="utf-8")
    assert f'[语音 5"](voice/{wavs[0].name}) 语音转文字测试' in alice_md

    # 被 min_kb 跳过的会话不应留下目录或残留音频
    assert not (tmp_path / "私聊" / "短聊").exists()

    idx_md = (tmp_path / "INDEX.md").read_text(encoding="utf-8")
    assert "%E7%A7%81%E8%81%8A/Alice/Alice.md" in idx_md
    assert "导出语音" in idx_md


def test_export_merge_single_with_voice_and_group_nicknames(tmp_path):
    sess = FakeSession()
    opts = ExportOptions(
        out_dir=str(tmp_path),
        merge_single_file=True,
        media=MediaExportOptions(voice=True, voice_format="wav"),
    )
    res = export_chats(sess, ["wxid_alice", "100@chatroom"], opts)
    assert res["exported_chats"] == 2
    assert res["exported_voices"] == 1
    assert res["merged_file_path"] and os.path.isfile(res["merged_file_path"])
    content = open(res["merged_file_path"], encoding="utf-8").read()
    assert "# Alice" in content and "# 研发群" in content
    # 群聊中 wxid_bob 优先显示群昵称，wxid_alice 优先显示好友备注
    assert "**后端-老博**" in content
    assert "**Alice**" in content
    # 合并单文件同级生成 voice/
    wavs = list((tmp_path / "voice").glob("*.wav"))
    assert len(wavs) == 1

    # 预览模式不写文件，但展示模拟音频链接与语音统计
    pv = preview_chat(
        sess,
        "wxid_alice",
        ExportOptions(media=MediaExportOptions(voice=True, voice_format="wav")),
        max_messages=10,
    )
    assert pv["truncated"] is True
    assert pv["stats"]["raw_messages"] == 61
    assert pv["stats"]["voice_messages"] == 1
    assert pv["stats"]["exportable_voices"] == 1
    assert "(voice/" in pv["markdown"]
