"""导出服务、日期预设、过滤、群昵称解析与全模态（语音/图片/视频/文件）导出单元测试。"""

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
    """模拟 WeChatDataSession 用于端到端文本与全模态（语音/图片/视频/文件）导出测试。"""

    def __init__(self, tmp_media_root=None):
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
                "wxid_bob": "后端-老博",
                "wxid_alice": "Alice群名",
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
        self.image_aes_key = None
        self.image_xor_key = None
        self.image_key_ready = True

        self._img_files = {}
        self._vid_files = {}
        self._att_files = {}
        if tmp_media_root is not None:
            p_img = tmp_media_root / "sample_img.dat"
            p_img.write_bytes(bytes(b ^ 0x5A for b in (b"\xff\xd8\xff\xe0\x00\x10JFIF" + b"J" * 300 + b"\xff\xd9")))
            p_vid = tmp_media_root / "sample_vid.mp4"
            p_vid.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"V" * 200)
            p_pdf = tmp_media_root / "report.pdf"
            p_pdf.write_bytes(b"%PDF-1.7\n" + b"P" * 500)
            self._img_files[9011] = [(str(p_img), False)]
            self._vid_files[9012] = (str(p_vid), False)
            self._att_files[9013] = str(p_pdf)

        alice_msgs = [
            RawMessage(i + 1, 1000 + i, 1, "wxid_alice" if i % 2 == 0 else "wxid_me", base_ts + i * 30, f"这是第 {i} 条较长的测试聊天消息内容，用来撑大体积以便验证过滤。", None)
            for i in range(60)
        ]
        alice_msgs.extend([
            RawMessage(61, 9001, 34, "wxid_alice", base_ts + 2000, '<msg><voicemsg voicelength="5200" transtext="语音转文字测试"/></msg>', None),
            RawMessage(62, 9011, 3, "wxid_alice", base_ts + 2010, '<msg><img md5="11111111111111111111111111111111"/></msg>', None),
            RawMessage(63, 9012, 43, "wxid_alice", base_ts + 2020, '<msg><videomsg playlength="12" md5="22222222222222222222222222222222"/></msg>', None),
            RawMessage(64, 9013, (6 << 32) | 49, "wxid_alice", base_ts + 2030, '<msg><appmsg><title>季度报告.pdf</title><type>6</type><appattach><totallen>509</totallen></appattach><md5>33333333333333333333333333333333</md5></appmsg></msg>', None),
        ])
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

    def resolve_image_candidates(self, chat_md5, msg, xml_md5="", prefer_hd=True):
        return self._img_files.get(msg.server_id, [])

    def resolve_video_source(self, msg, xml_md5="", raw_md5=""):
        return self._vid_files.get(msg.server_id, (None, False))

    def resolve_file_source(self, msg, xml_md5="", xml_title=""):
        return self._att_files.get(msg.server_id)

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
    alice_md = (tmp_path / "私聊" / "Alice.md").read_text(encoding="utf-8")
    assert '[语音 5"] 语音转文字测试' in alice_md


def test_export_all_four_modalities_bundle_and_min_kb_cleanup(tmp_path):
    src_dir = tmp_path / "src_media"
    src_dir.mkdir()
    out_dir = tmp_path / "out"
    sess = FakeSession(tmp_media_root=src_dir)
    opts = ExportOptions(
        out_dir=str(out_dir),
        compression="compact",
        min_kb=1.0,
        generate_index=True,
        media=MediaExportOptions(voice=True, voice_format="wav", image=True, video=True, file=True),
    )
    res = export_chats(sess, ["wxid_alice", "wxid_short"], opts)
    assert res["exported_chats"] == 1
    assert res["skipped_small"] == 1
    assert res["total_media_files"] == 4
    assert res["media_stats"]["voice"]["count"] == 1
    assert res["media_stats"]["image"]["count"] == 1
    assert res["media_stats"]["video"]["count"] == 1
    assert res["media_stats"]["file"]["count"] == 1

    bundle = out_dir / "私聊" / "Alice"
    assert (bundle / "Alice.md").is_file()
    wavs = list((bundle / "voice").glob("*.wav"))
    jpgs = list((bundle / "image").glob("*.jpg"))
    mp4s = list((bundle / "video").glob("*.mp4"))
    pdfs = list((bundle / "file").glob("*.pdf"))
    assert len(wavs) == 1 and len(jpgs) == 1 and len(mp4s) == 1 and len(pdfs) == 1

    alice_md = (bundle / "Alice.md").read_text(encoding="utf-8")
    assert f'[语音 5"](voice/{wavs[0].name}) 语音转文字测试' in alice_md
    assert f"![图片](image/{jpgs[0].name})" in alice_md
    assert f'[视频 12"](video/{mp4s[0].name})' in alice_md
    assert "(file/" in alice_md

    # min_kb 跳过短聊，不应留下任何目录或残留语音文件
    assert not (out_dir / "私聊" / "短聊").exists()

    idx_md = (out_dir / "INDEX.md").read_text(encoding="utf-8")
    assert "%E7%A7%81%E8%81%8A/Alice/Alice.md" in idx_md
    assert "导出附件" in idx_md
    assert "语音 1 / 图片 1 / 视频 1 / 文件 1" in idx_md


def test_export_merge_single_multimodal_and_preview(tmp_path):
    src_dir = tmp_path / "src_media"
    src_dir.mkdir()
    out_dir = tmp_path / "out"
    sess = FakeSession(tmp_media_root=src_dir)
    opts = ExportOptions(
        out_dir=str(out_dir),
        merge_single_file=True,
        media=MediaExportOptions(voice=True, image=True, video=True, file=True),
    )
    res = export_chats(sess, ["wxid_alice", "100@chatroom"], opts)
    assert res["exported_chats"] == 2
    assert res["total_media_files"] == 4
    assert res["merged_file_path"] and os.path.isfile(res["merged_file_path"])
    content = open(res["merged_file_path"], encoding="utf-8").read()
    assert "# Alice" in content and "# 研发群" in content
    assert "**后端-老博**" in content
    assert "**Alice**" in content
    for sub in ("voice", "image", "video", "file"):
        assert (out_dir / sub).is_dir() and len(list((out_dir / sub).iterdir())) == 1

    pv = preview_chat(
        sess,
        "wxid_alice",
        ExportOptions(media=MediaExportOptions(voice=True, image=True, video=True, file=True)),
        max_messages=10,
    )
    assert pv["truncated"] is True
    assert pv["stats"]["exportable_media"] == {"voice": 1, "image": 1, "video": 1, "file": 1}
    assert "(voice/" in pv["markdown"]
    assert "(image/" in pv["markdown"]
    assert "(video/" in pv["markdown"]
    assert "(file/" in pv["markdown"]
