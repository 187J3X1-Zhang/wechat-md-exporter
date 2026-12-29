"""压缩引擎单元测试。"""

import datetime

from wechat_md_exporter.compressor import (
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
        {"ts": _ts("2026-05-01 10:00:50"), "sender": "我", "text": "在的", "kind": "text"},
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
    assert "**我**：在的" in md
    assert "**我** `10:15`：说吧" in md
    assert st["blocks"] == 3
    assert st["collapsed_media"] == 2
    assert st["timestamps_emitted"] == 2


def test_extreme_filters_noise_and_keeps_linked_or_transcribed_voices():
    msgs = [
        {"ts": _ts("2026-05-01 09:00:00"), "sender": "非常长的群成员昵称甲", "text": "大家好", "kind": "text"},
        {"ts": _ts("2026-05-01 09:01:00"), "sender": "非常长的群成员昵称甲", "text": "[表情]", "kind": "media"},
        {"ts": _ts("2026-05-01 09:02:00"), "sender": "", "text": "[系统] 撤回了一条消息", "kind": "system"},
        {"ts": _ts("2026-05-01 09:03:00"), "sender": "非常长的群成员昵称甲", "text": '[语音 5"](voice/a.wav)', "kind": "card"},
        {"ts": _ts("2026-05-01 09:04:00"), "sender": "非常长的群成员昵称甲", "text": '[语音 5"](voice/b.wav) 明天开会', "kind": "text"},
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
    assert '[语音 5"](voice/a.wav)' in md
    assert '[语音 5"](voice/b.wav) 明天开会' in md
    assert "×2" not in md
    assert st["skipped_noise"] == 2
    assert st["blocks"] == 1


def test_sanitize_filename():
    assert sanitize_filename('a<b>c:d/e\\f|g?h*i', "fb") == "a_b_c_d_e_f_g_h_i"
    assert sanitize_filename("CON", "wxid_1") == "wxid_1"
    assert sanitize_filename("   ...  ", "wxid_2") == "wxid_2"
