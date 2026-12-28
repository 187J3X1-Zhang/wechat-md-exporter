"""消息解码与 XML 结构化解析单元测试。"""

from wechat_md_exporter.parser import parse_message_content, strip_inline_tags


def test_plain_text_and_group_prefix():
    txt, kind, sender = parse_message_content(1, "wxid_alice:\n你好世界", None, True, {}, "wxid_me")
    assert txt == "你好世界"
    assert kind == "text"
    assert sender == "wxid_alice"


def test_quote_reply_with_trailing_null_bytes():
    xml = (
        '<?xml version="1.0"?><msg><appmsg><title>十点见</title><type>57</type>'
        '<refermsg><type>1</type><displayname>张三</displayname>'
        '<content>明天几点开会？</content></refermsg></appmsg></msg>\n\x00\x00'
    )
    txt, kind, _ = parse_message_content((57 << 32) | 49, xml, None, False, {}, "wxid_me")
    assert kind == "text"
    assert txt == "「引用 张三: 明天几点开会？」 十点见"


def test_file_transfer_and_link_cards():
    file_xml = (
        "<msg><appmsg><title>季度报告.pdf</title><type>6</type>"
        "<appattach><totallen>2097152</totallen></appattach></appmsg></msg>"
    )
    txt, kind, _ = parse_message_content((6 << 32) | 49, file_xml, None, False, {}, "wxid_me")
    assert kind == "card"
    assert txt == "[文件: 季度报告.pdf (2.0MB)]"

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


def test_voice_video_location_and_voip():
    v_txt, v_kind, _ = parse_message_content(34, '<msg><voicemsg voicelength="5400"/></msg>', None, False, {}, "")
    assert (v_txt, v_kind) == ('[语音 5"]', "media")

    vid_txt, vid_kind, _ = parse_message_content(43, '<msg><videomsg playlength="18"/></msg>', None, False, {}, "")
    assert (vid_txt, vid_kind) == ('[视频 18"]', "media")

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
