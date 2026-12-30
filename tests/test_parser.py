"""消息解码、Protobuf 解析与 XML 结构化解析单元测试。"""

from wechat_md_exporter.parser import (
    extract_protobuf_nested_str,
    extract_voice_transcript,
    parse_message_content,
    strip_inline_tags,
)
from wechat_md_exporter.wechat4 import parse_chatroom_member_nicks


def _pb_varint(val: int) -> bytes:
    out = bytearray()
    while True:
        b = val & 0x7F
        val >>= 7
        if val:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _pb_bytes(field_num: int, payload: bytes) -> bytes:
    return _pb_varint((field_num << 3) | 2) + _pb_varint(len(payload)) + payload


def _pb_int(field_num: int, val: int) -> bytes:
    return _pb_varint((field_num << 3) | 0) + _pb_varint(val)


def test_plain_text_and_group_prefix_safe():
    txt, kind, sender = parse_message_content(1, "wxid_alice:\n你好世界", None, True, {}, "wxid_me")
    assert txt == "你好世界"
    assert kind == "text"
    assert sender == "wxid_alice"

    # 自己发出的群聊文本若以 `TODO:\n` 开头，不应被误当发送者前缀截断
    txt2, kind2, sender2 = parse_message_content(
        1, "TODO:\n1. 写报告", None, True, {}, "wxid_me", known_sender_wxid="wxid_me"
    )
    assert txt2 == "TODO:\n1. 写报告"
    assert kind2 == "text"
    assert sender2 is None


def test_quote_reply_with_trailing_null_bytes():
    xml = (
        '<?xml version="1.0"?><msg><appmsg><title>十点见</title><type>57</type>'
        '<refermsg><type>1</type><displayname>张三</displayname>'
        '<content>明天几点开会？</content></refermsg></appmsg></msg>\n\x00\x00'
    )
    txt, kind, _ = parse_message_content((57 << 32) | 49, xml, None, False, {}, "wxid_me")
    assert kind == "text"
    assert txt == "「引用 张三: 明天几点开会？」 十点见"


def test_file_transfer_group_notice_and_link_cards():
    file_xml = (
        "<msg><appmsg><title>季度报告.pdf</title><type>6</type>"
        "<appattach><totallen>2097152</totallen></appattach></appmsg></msg>"
    )
    txt, kind, _ = parse_message_content((6 << 32) | 49, file_xml, None, False, {}, "wxid_me")
    assert kind == "card"
    assert txt == "[文件: 季度报告.pdf (2.0MB)]"

    # type=74 文件附件
    file74_xml = (
        "<msg><appmsg><title>设计稿.zip</title><type>74</type>"
        "<appattach><totallen>512000</totallen></appattach></appmsg></msg>"
    )
    txt74, kind74, _ = parse_message_content((74 << 32) | 49, file74_xml, None, False, {}, "wxid_me")
    assert kind74 == "card"
    assert txt74 == "[文件: 设计稿.zip (500.0KB)]"

    # type=87 群公告
    notice_xml = (
        "<msg><appmsg><type>87</type>"
        "<announcement>&lt;group_notice_item&gt;raw&lt;/group_notice_item&gt;</announcement>"
        "<textannouncement>周五下午两点开评审会，请准时参加。</textannouncement>"
        "</appmsg></msg>"
    )
    txt87, kind87, _ = parse_message_content((87 << 32) | 49, notice_xml, None, True, {}, "wxid_me")
    assert kind87 == "text"
    assert txt87 == "[群公告] 周五下午两点开评审会，请准时参加。"

    pay_xml = (
        "<msg><appmsg><type>2000</type><wcpayinfo>"
        "<feedesc>￥88.00</feedesc><paysubtype>3</paysubtype>"
        "</wcpayinfo></appmsg></msg>"
    )
    txt2, kind2, _ = parse_message_content((2000 << 32) | 49, pay_xml, None, False, {}, "wxid_me")
    assert kind2 == "card"
    assert txt2 == "[转账: ￥88.00 已收款]"

    link_xml = (
        "<msg><appmsg><title>项目 [文档]</title><type>5</type>"
        "<url>https://example.com/a(1)</url></appmsg></msg>"
    )
    txt3, kind3, _ = parse_message_content((5 << 32) | 49, link_xml, None, False, {}, "wxid_me")
    assert kind3 == "card"
    assert txt3 == "[链接: 项目 【文档】](https://example.com/a%281%29)"


def test_system_escaped_custom_link_and_pat():
    sys_raw = '你有一笔待接收的&lt;_wc_custom_link_ color="#576B95" href="weixin://abc"&gt;转账&lt;/_wc_custom_link_&gt;'
    txt, kind, _ = parse_message_content(10000, sys_raw, None, False, {}, "wxid_me")
    assert kind == "system"
    assert "<_wc_custom_link" not in txt
    assert txt == "[系统] 你有一笔待接收的转账"

    pat_xml = (
        "<msg><appmsg><type>62</type><patinfo>"
        "<template>${wxid_me} 拍了拍 ${wxid_bob} 的肩膀</template>"
        "</patinfo></appmsg></msg>"
    )
    txt2, kind2, _ = parse_message_content(
        (62 << 32) | 49, pat_xml, None, False, {"wxid_bob": "李四"}, "wxid_me"
    )
    assert kind2 == "system"
    assert txt2 == "[拍一拍] 我 拍了拍 李四 的肩膀"


def test_voice_transcripts_and_audio_links():
    # 1. 纯语音无链接无转文字
    v_txt, v_kind, _ = parse_message_content(34, '<msg><voicemsg voicelength="5400"/></msg>', None, False, {}, "")
    assert (v_txt, v_kind) == ('[语音 5"]', "media")

    # 2. 携带 packed_info_data 内置转文字（field 5 -> field 2）
    inner_f5 = _pb_int(1, 2) + _pb_bytes(2, "晚上七点一起吃饭".encode("utf-8"))
    packed = _pb_int(1, 9) + _pb_int(2, 1) + _pb_bytes(5, inner_f5)
    t_txt, t_kind, _ = parse_message_content(
        34, '<msg><voicemsg voicelength="6200"/></msg>', None, False, {}, "", packed_info=packed
    )
    assert (t_txt, t_kind) == ('[语音 6"] 晚上七点一起吃饭', "text")

    # 3. 携带 XML transtext 属性
    x_txt, x_kind, _ = parse_message_content(
        34, '<msg><voicemsg voicelength="3200" transtext="收到马上到"/></msg>', None, False, {}, ""
    )
    assert (x_txt, x_kind) == ('[语音 3"] 收到马上到', "text")

    # 4. 同时携带语音音频链接与转文字
    l_txt, l_kind, _ = parse_message_content(
        34,
        '<msg><voicemsg voicelength="8000"/></msg>',
        None,
        False,
        {},
        "",
        packed_info=packed,
        voice_link="voice/20260501_100000_123.wav",
    )
    assert (l_txt, l_kind) == ('[语音 8"](voice/20260501_100000_123.wav) 晚上七点一起吃饭', "text")

    # 5. 仅携带语音链接无转文字 -> kind="card"（防止被压缩折叠为 ×N）
    l2_txt, l2_kind, _ = parse_message_content(
        34,
        '<msg><voicemsg voicelength="4000"/></msg>',
        None,
        False,
        {},
        "",
        voice_link="voice/20260501_100005_124.wav",
    )
    assert (l2_txt, l2_kind) == ('[语音 4"](voice/20260501_100005_124.wav)', "card")
    assert extract_voice_transcript(packed) == "晚上七点一起吃饭"


def test_chatroom_member_nicks_protobuf():
    m1 = _pb_bytes(1, b"wxid_alice") + _pb_bytes(2, "研发-Alice".encode("utf-8")) + _pb_int(3, 0)
    m2 = _pb_bytes(1, b"wxid_bob") + _pb_bytes(2, b"") + _pb_int(3, 0)
    ext = _pb_bytes(1, m1) + _pb_bytes(1, m2)
    nicks = parse_chatroom_member_nicks(ext)
    assert nicks == {"wxid_alice": "研发-Alice"}


def test_video_location_and_voip():
    vid_txt, vid_kind, _ = parse_message_content(43, '<msg><videomsg playlength="18"/></msg>', None, False, {}, "")
    assert (vid_txt, vid_kind) == ('[视频 18"]', "media")

    # 多模态链接注入：图片 / 视频 / 视频封面 / 文件
    img_txt, img_kind, _ = parse_message_content(3, "<msg><img/></msg>", None, False, {}, "", media_link="image/a.jpg")
    assert (img_txt, img_kind) == ("![图片](image/a.jpg)", "card")

    v_link, v_k, _ = parse_message_content(43, '<msg><videomsg playlength="18"/></msg>', None, False, {}, "", media_link="video/a.mp4")
    assert (v_link, v_k) == ('[视频 18"](video/a.mp4)', "card")

    vt_link, vt_k, _ = parse_message_content(43, '<msg><videomsg playlength="18"/></msg>', None, False, {}, "", media_link="video/a_thumb.jpg", media_is_thumb=True)
    assert (vt_link, vt_k) == ('![视频 18" 封面](video/a_thumb.jpg)', "card")

    f_xml = "<msg><appmsg><title>计划.pdf</title><type>6</type><appattach><totallen>1024</totallen></appattach></appmsg></msg>"
    f_link, f_k, _ = parse_message_content((6 << 32) | 49, f_xml, None, False, {}, "", media_link="file/%E8%AE%A1%E5%88%92.pdf")
    assert (f_link, f_k) == ("[文件: 计划.pdf (1.0KB)](file/%E8%AE%A1%E5%88%92.pdf)", "card")

    # 通用 Protobuf 嵌套路径提取（图片 f3.f4 / 视频 f4.f8 / 文件 f7.f1.f2）
    pb_img = _pb_bytes(3, _pb_bytes(4, b"0123456789abcdef0123456789abcdef"))
    pb_vid = _pb_bytes(4, _pb_bytes(8, b"fedcba9876543210fedcba9876543210"))
    pb_fil = _pb_bytes(7, _pb_bytes(1, _pb_int(1, 0) + _pb_bytes(2, "演示文稿.pptx".encode("utf-8"))))
    assert extract_protobuf_nested_str(pb_img, (3, 4)) == "0123456789abcdef0123456789abcdef"
    assert extract_protobuf_nested_str(pb_vid, (4, 8)) == "fedcba9876543210fedcba9876543210"
    assert extract_protobuf_nested_str(pb_fil, (7, 1, 2)) == "演示文稿.pptx"

    loc_txt, loc_kind, _ = parse_message_content(
        48, '<msg><location poiname="图书馆" label="海淀区"/></msg>', None, False, {}, ""
    )
    assert (loc_txt, loc_kind) == ("[位置: 图书馆 (海淀区)]", "card")

    call_txt, call_kind, _ = parse_message_content(
        50, "<voipmsg><VoIPBubbleMsg><msg>通话时长 03:12</msg></VoIPBubbleMsg></voipmsg>", None, False, {}, ""
    )
    assert (call_txt, call_kind) == ("[音视频通话: 通话时长 03:12]", "card")


def test_strip_inline_tags_nested_escape():
    assert strip_inline_tags("前&lt;a href='x'&gt;中&lt;/a&gt;后") == "前中后"
