"""压缩引擎与旧版 Markdown 压缩器单元测试。"""

import datetime
import pytest

from wechat_md_exporter.compressor import (
    compress_legacy_markdown,
    parse_legacy_markdown,
    render_chat_markdown,
    sanitize_filename,
)


def _ts(s: str) -> int:
    return int(datetime.datetime.strptime(s, "%Y-%m-%d %H:%M:%S").timestamp())


def test_compact_merges_consecutive_and_collapses_media():
    msgs = [
        {"ts": _ts("2026-05-01 10:00:05"), "sender": "张三", "text": "在吗", "kind": "text"},
        {"ts": _ts("2026-05-01 10:01:10"), "sender": "张三", "text": "问个事", "kind": "text"},
        {"ts": _ts("2026-05-01 10:01:20"), "sender": "张三", "text": "[表情]", "kind": "media"},
        {"ts": _ts("2026-05-01 10:01:25"), "sender": "张三", "text": "[表情]", "kind": "media"},
        {"ts": _ts("2026-05-01 10:01:30"), "sender": "张三", "text": "[表情]", "kind": "media"},
        # 同一分钟内我方回复 -> 省略重复时间戳
        {"ts": _ts("2026-05-01 10:00:50"), "sender": "我", "text": "在的", "kind": "text"},
        # 超过 5 分钟 -> 开启新发言块
        {"ts": _ts("2026-05-01 10:15:00"), "sender": "我", "text": "说吧", "kind": "text"},
    ]
    md, st = render_chat_markdown(
        chat_title="张三",
        chat_username="wxid_zs",
        contact_info={"remark": "张三", "nick_name": "ZS"},
        is_group=False,
        messages=msgs,
        self_nick="我方昵称",
        compression="compact",
        merge_minutes=5,
    )
    assert "## 2026-05-01" in md
    assert "- 在吗\n- 问个事\n- [表情] ×3" in md
    assert "**我**：在的" in md  # 同分钟 10:00 省略时间戳
    assert "**我** `10:15`：说吧" in md
    assert st["blocks"] == 3
    assert st["collapsed_media"] == 2
    assert st["timestamps_emitted"] == 2


def test_extreme_filters_noise_and_assigns_group_aliases():
    msgs = [
        {"ts": _ts("2026-05-01 09:00:00"), "sender": "非常长的群成员昵称甲", "text": "大家好", "kind": "text"},
        {"ts": _ts("2026-05-01 09:01:00"), "sender": "非常长的群成员昵称甲", "text": "[表情]", "kind": "media"},
        {"ts": _ts("2026-05-01 09:02:00"), "sender": "", "text": "[系统] 撤回了一条消息", "kind": "system"},
        {"ts": _ts("2026-05-01 09:10:00"), "sender": "非常长的群成员昵称甲", "text": "收到请回复", "kind": "text"},
    ]
    md, st = render_chat_markdown(
        chat_title="项目群",
        chat_username="123@chatroom",
        contact_info={},
        is_group=True,
        messages=msgs,
        self_nick="我",
        compression="extreme",
    )
    assert "`U1`=非常长的群成员昵称甲" in md
    assert "**U1** `09:00`" in md
    assert "[表情]" not in md
    assert "撤回了一条消息" not in md
    assert st["skipped_noise"] == 2
    assert st["blocks"] == 1


def test_legacy_markdown_format_a_with_quotes_and_date_filter():
    legacy = """# 测试会话

会话：wxid\\_abc123
文字记录：4

## 2026-04-17

**她** · 08:26:41  
第一句\\[打脸\\]

**她** · 08:28:00  
第二句

**我** · 08:28:30  
> 引用 她：第一句\\[打脸\\]

回复你

## 2026-04-20

**她** · 09:00:00  
几天后的消息
"""
    md, st = compress_legacy_markdown(legacy, compression="compact", merge_minutes=5)
    assert st["detected_format"] == "date-h2+bold-dot"
    assert st["raw_messages"] == 4
    assert st["blocks"] == 3
    assert "第一句[打脸]" in md
    assert "「引用 她: 第一句[打脸]」 回复你" in md

    # 测试日期筛选仅保留 2026-04-20
    since_ts = _ts("2026-04-19 00:00:00")
    md2, st2 = compress_legacy_markdown(legacy, since_ts=since_ts)
    assert st2["raw_messages"] == 1
    assert "几天后的消息" in md2
    assert "第一句" not in md2


def test_legacy_markdown_format_b_datetime_prefix():
    legacy = """2026-06-01 12:00:01 Alice
Hello
2026-06-01 12:01:20 Alice
World
2026-06-01 12:01:55 Bob
Hi!
"""
    meta, msgs = parse_legacy_markdown(legacy, default_title="Chat")
    assert meta["format"] == "datetime-prefix"
    assert len(msgs) == 3
    assert [m["sender"] for m in msgs] == ["Alice", "Alice", "Bob"]


def test_sanitize_filename():
    assert sanitize_filename('a<b>c:d/e\\f|g?h*i', "fb") == "a_b_c_d_e_f_g_h_i"
    assert sanitize_filename("CON", "wxid_1") == "wxid_1"
    assert sanitize_filename("   ...  ", "wxid_2") == "wxid_2"
