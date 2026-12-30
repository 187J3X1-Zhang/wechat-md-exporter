"""微信 4.x 消息内容解码、Protobuf 轻量解析与结构化 XML 解析器。

支持 zstd 解压以及微信 4.x 全部常见消息类型（文本、引用回复、图片、语音及内置转文字、
视频、动画表情、文件、链接卡片、合并转发、笔记、转账、红包、拍一拍、接龙、群公告、
位置、音视频通话、小程序、视频号、视频号直播、音乐、名片、系统与撤回提示等），
并支持统一的相对路径多模态附件链接注入（voice/、image/、video/、file/）。
"""

from __future__ import annotations

import html
import re
import xml.etree.ElementTree as ET
from typing import Dict, Iterator, Optional, Sequence, Tuple

try:
    import zstandard
    _ZSTD = zstandard.ZstdDecompressor()
except ImportError:
    _ZSTD = None

_CTRL_XML_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_GROUP_PREFIX_RE = re.compile(r"^([a-zA-Z0-9_@.-]+):\n", re.DOTALL)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_MD5_ATTR_RE = re.compile(r'\bmd5="([0-9a-fA-F]{32})"')
_RAW_MD5_ATTR_RE = re.compile(r'\brawmd5="([0-9a-fA-F]{32})"')
_MD5_TAG_RE = re.compile(r"<md5>([0-9a-fA-F]{32})</md5>", re.IGNORECASE)

PAY_SUBTYPES = {
    "1": "发起转账",
    "3": "已收款",
    "4": "已退还",
    "5": "已收款",
    "7": "已过期",
    "8": "待收款",
    "9": "已退还",
}


def iter_protobuf_fields(data: bytes) -> Iterator[Tuple[int, int, object]]:
    """零依赖、边界安全的 Protobuf wire-format 字段迭代器。"""
    pos = 0
    n = len(data)
    while pos < n:
        tag = 0
        shift = 0
        while pos < n:
            b = data[pos]
            pos += 1
            tag |= (b & 0x7F) << shift
            if not (b & 0x80):
                break
            shift += 7
            if shift > 63:
                return
        else:
            return

        field_num = tag >> 3
        wire_type = tag & 0x07
        if field_num <= 0:
            return

        if wire_type == 0:
            val = 0
            shift = 0
            while pos < n:
                b = data[pos]
                pos += 1
                val |= (b & 0x7F) << shift
                if not (b & 0x80):
                    break
                shift += 7
                if shift > 63:
                    return
            else:
                return
            yield field_num, 0, val
        elif wire_type == 2:
            length = 0
            shift = 0
            while pos < n:
                b = data[pos]
                pos += 1
                length |= (b & 0x7F) << shift
                if not (b & 0x80):
                    break
                shift += 7
                if shift > 63:
                    return
            else:
                return
            if length < 0 or pos + length > n:
                return
            yield field_num, 2, data[pos : pos + length]
            pos += length
        elif wire_type == 5:
            if pos + 4 > n:
                return
            yield field_num, 5, data[pos : pos + 4]
            pos += 4
        elif wire_type == 1:
            if pos + 8 > n:
                return
            yield field_num, 1, data[pos : pos + 8]
            pos += 8
        else:
            return


def extract_protobuf_nested_str(data: Optional[bytes], path: Sequence[int]) -> str:
    """按嵌套字段号路径提取 Protobuf UTF-8 字符串（统一服务于语音/图片/视频/文件）。

    微信 4.x packed_info_data 已知路径：
      - (5, 2)    : 语音内置转文字
      - (3, 4)    : 图片磁盘 32 位哈希主干（attach/<chat_md5>/<YYYY-MM>/Img/<stem>*.dat）
      - (4, 8)    : 视频磁盘 32 位哈希主干（video/<YYYY-MM>/<stem>.mp4）
      - (7, 1, 2) : 文件磁盘实际文件名（file/<YYYY-MM>/<name>）
    """
    if not data or not path:
        return ""
    cur: Optional[bytes] = bytes(data) if not isinstance(data, bytes) else data
    for depth, target_field in enumerate(path):
        found: Optional[bytes] = None
        for fnum, wtype, val in iter_protobuf_fields(cur):
            if fnum == target_field and wtype == 2 and isinstance(val, bytes) and val:
                found = val
                break
        if found is None:
            return ""
        if depth == len(path) - 1:
            try:
                return _CTRL_XML_RE.sub("", found.decode("utf-8")).strip()
            except UnicodeDecodeError:
                return ""
        cur = found
    return ""


def decode_blob(raw) -> str:
    if raw is None:
        return ""
    if isinstance(raw, bytes):
        if raw[:4] == b"\x28\xb5\x2f\xfd" and _ZSTD is not None:
            try:
                return _ZSTD.decompress(raw, max_output_size=4_000_000).decode("utf-8", "replace")
            except Exception:
                pass
        return raw.decode("utf-8", "replace")
    return str(raw)


def one_line(s: str, max_len: int = 0) -> str:
    s = re.sub(r"\s+", " ", (s or "")).strip()
    if max_len and len(s) > max_len:
        return s[: max_len - 1].rstrip() + "…"
    return s


def strip_inline_tags(s: str) -> str:
    """先 HTML 反转义再去标签，彻底清除二次转义的 <_wc_custom_link_...> 等内联标签。"""
    s = html.unescape(s or "")
    s = _HTML_TAG_RE.sub("", s)
    return html.unescape(s)


def _clean_xml_text(s: str) -> str:
    s = _CTRL_XML_RE.sub("", s).strip()
    for end_tag in ("</msg>", "</sysmsg>", "</voipmsg>"):
        idx = s.rfind(end_tag)
        if idx >= 0:
            s = s[: idx + len(end_tag)]
            break
    return s


def _parse_xml(s: str) -> Optional[ET.Element]:
    cleaned = _clean_xml_text(s)
    if not cleaned or not cleaned.startswith("<"):
        return None
    try:
        return ET.fromstring(cleaned)
    except ET.ParseError:
        fixed = re.sub(r"&(?!amp;|lt;|gt;|quot;|apos;|#\d+;|#x[0-9a-fA-F]+;)", "&amp;", cleaned)
        try:
            return ET.fromstring(fixed)
        except ET.ParseError:
            return None


def _re_tag(s: str, tag: str) -> str:
    m = re.search(rf"<{tag}[^>]*>(.*?)</{tag}>", s, re.DOTALL)
    if not m:
        return ""
    val = m.group(1).strip()
    if val.startswith("<![CDATA[") and val.endswith("]]>"):
        val = val[9:-3]
    return html.unescape(val).strip()


def _human_size(num_bytes: int) -> str:
    if num_bytes <= 0:
        return ""
    val = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB"):
        if val < 1024 or unit == "GB":
            return f"{val:.1f}{unit}" if unit != "B" else f"{int(val)}B"
        val /= 1024.0
    return ""


def _resolve_pat_template(tpl: str, name_map: Dict[str, str], self_wxid: str) -> str:
    def _sub(m):
        uid = m.group(1)
        if self_wxid and uid == self_wxid:
            return "我"
        return name_map.get(uid, uid)

    out = re.sub(r"\$\{([^}]+)\}", _sub, tpl or "")
    return one_line(strip_inline_tags(out))


def extract_media_xml_meta(local_type: int, raw_content, raw_compress) -> dict:
    """快速从消息 XML 提取多模态定位所需元信息（md5 / raw_md5 / title）。"""
    text = decode_blob(raw_content)
    if not text.strip() and raw_compress:
        text = decode_blob(raw_compress)
    if not text:
        return {}
    low = local_type & 0xFFFFFFFF
    high = local_type >> 32
    meta: Dict[str, str] = {}
    if low in (3, 43):
        m = _MD5_ATTR_RE.search(text)
        if m:
            meta["md5"] = m.group(1).lower()
        mr = _RAW_MD5_ATTR_RE.search(text)
        if mr:
            meta["raw_md5"] = mr.group(1).lower()
    elif low == 49 and high in (6, 74, 0):
        m = _MD5_TAG_RE.search(text)
        if m:
            meta["md5"] = m.group(1).lower()
        title = _re_tag(text, "title")
        if title:
            meta["title"] = title
    return meta


def extract_voice_transcript(
    packed_info: Optional[bytes], xml_root: Optional[ET.Element] = None, xml_text: str = ""
) -> str:
    """提取微信本地已缓存的语音转文字内容（优先 packed_info_data，其次 XML transtext）。"""
    cand = extract_protobuf_nested_str(packed_info, (5, 2))
    if cand:
        return one_line(cand)

    if xml_root is not None:
        vm = xml_root.find(".//voicemsg")
        if vm is not None:
            tt = (vm.attrib.get("transtext") or "").strip()
            if tt:
                return one_line(html.unescape(_CTRL_XML_RE.sub("", tt)))
    elif xml_text:
        m = re.search(r'transtext="([^"]+)"', xml_text)
        if m:
            cleaned = one_line(html.unescape(_CTRL_XML_RE.sub("", m.group(1))))
            if cleaned:
                return cleaned

    return ""


def _should_strip_group_prefix(
    prefix: str,
    rest: str,
    known_sender_wxid: str,
    self_wxid: str,
    name_map: Dict[str, str],
) -> bool:
    """判断群聊消息开头的 `id:\\n` 是否为微信发送者前缀，避免误切用户正文。"""
    if known_sender_wxid:
        if prefix == known_sender_wxid:
            return True
        if self_wxid and known_sender_wxid == self_wxid:
            return False
    if prefix in name_map or prefix.startswith("wxid_") or "@" in prefix:
        return True
    if rest.lstrip().startswith("<"):
        return True
    return False


def _summarize_refer_content(
    ref_type: str, ref_content: str, name_map: Dict[str, str], self_wxid: str
) -> str:
    ref_content = (ref_content or "").strip()
    if not ref_content:
        return ""
    ref_content = _GROUP_PREFIX_RE.sub("", ref_content, count=1).strip()
    if ref_type == "3":
        return "[图片]"
    if ref_type == "34":
        return "[语音]"
    if ref_type == "43":
        return "[视频]"
    if ref_type == "47":
        return "[表情]"
    if ref_type == "48":
        return "[位置]"
    if ref_content.startswith("<"):
        root = _parse_xml(ref_content)
        if root is not None:
            title = (root.findtext(".//appmsg/title") or "").strip()
            atype = (root.findtext(".//appmsg/type") or "").strip()
            if atype in ("6", "74") and title:
                return f"[文件: {one_line(title, 40)}]"
            if atype == "19" and title:
                return f"[合并转发: {one_line(title, 40)}]"
            if atype in ("5", "4", "33", "36") and title:
                return f"[链接: {one_line(title, 40)}]"
            if title:
                return one_line(title, 60)
        title_re = _re_tag(ref_content, "title")
        if title_re:
            return one_line(title_re, 60)
        return "[消息卡片]"
    return one_line(ref_content, 60)


def parse_message_content(
    local_type: int,
    raw_content,
    raw_compress,
    is_group: bool,
    name_map: Dict[str, str],
    self_wxid: str,
    *,
    known_sender_wxid: str = "",
    packed_info: Optional[bytes] = None,
    media_link: Optional[str] = None,
    media_is_thumb: bool = False,
    voice_link: Optional[str] = None,
) -> Tuple[str, str, Optional[str]]:
    """解析单条微信消息，返回 (规范化文本, 分类标签, 群聊前缀 sender_wxid 或 None)。

    分类标签：
      - "text"   普通文本 / 引用回复 / 接龙 / 群公告 / 带转文字语音 / 文本卡片
      - "media"  纯占位媒体（无外部链接的图片/表情/纯语音/视频），同块连发时可折叠为 ×N
      - "card"   结构化卡片或带本地导出链接的多模态媒体（不会被折叠为 ×N 或过滤）
      - "system" 系统提示 / 撤回 / 拍一拍
    """
    link = media_link or voice_link
    text = decode_blob(raw_content)
    if not text.strip() and raw_compress:
        text = decode_blob(raw_compress)

    prefix_sender: Optional[str] = None
    if is_group and text:
        m = _GROUP_PREFIX_RE.match(text)
        if m:
            cand_prefix = m.group(1)
            rest = text[m.end() :]
            if _should_strip_group_prefix(
                cand_prefix, rest, known_sender_wxid, self_wxid, name_map
            ):
                prefix_sender = cand_prefix
                text = rest

    low = local_type & 0xFFFFFFFF
    high = local_type >> 32

    if local_type == 1:
        cleaned = _CTRL_XML_RE.sub("", text).strip()
        return (cleaned if cleaned else "[空消息]"), "text", prefix_sender

    if low == 3:
        if link:
            alt = "图片缩略图" if media_is_thumb else "图片"
            return f"![{alt}]({link})", "card", prefix_sender
        return "[图片]", "media", prefix_sender

    if low == 34:
        root = _parse_xml(text)
        ms = 0
        if root is not None:
            vm = root.find(".//voicemsg")
            if vm is not None:
                try:
                    ms = int(vm.attrib.get("voicelength", "0"))
                except ValueError:
                    ms = 0
        if ms > 0:
            sec = max(1, round(ms / 1000))
            label = f'语音 {sec}"'
        else:
            label = "语音"

        transcript = extract_voice_transcript(packed_info, root, text)
        base = f"[{label}]({link})" if link else f"[{label}]"
        if transcript:
            return f"{base} {transcript}", "text", prefix_sender
        if link:
            return base, "card", prefix_sender
        return base, "media", prefix_sender

    if low in (42, 66):
        root = _parse_xml(text)
        nick = root.attrib.get("nickname", "") if root is not None else ""
        if not nick:
            m = re.search(r'nickname="([^"]+)"', text)
            nick = html.unescape(m.group(1)) if m else ""
        label = "企业微信名片" if low == 66 else "名片"
        return (f"[{label}: {one_line(nick, 40)}]" if nick else f"[{label}]"), "card", prefix_sender

    if low == 43:
        root = _parse_xml(text)
        sec = 0
        if root is not None:
            vm = root.find(".//videomsg")
            if vm is not None:
                try:
                    sec = int(vm.attrib.get("playlength", "0"))
                except ValueError:
                    sec = 0
        label = f'视频 {sec}"' if sec > 0 else "视频"
        if link:
            if media_is_thumb:
                return f"![{label} 封面]({link})", "card", prefix_sender
            return f"[{label}]({link})", "card", prefix_sender
        return f"[{label}]", "media", prefix_sender

    if low in (47, 11000):
        return "[表情]", "media", prefix_sender

    if low == 48:
        root = _parse_xml(text)
        poiname = label = ""
        if root is not None:
            loc = root.find(".//location")
            if loc is not None:
                poiname = (loc.attrib.get("poiname") or "").strip()
                label = (loc.attrib.get("label") or "").strip()
        if poiname and label and poiname != label:
            return f"[位置: {one_line(poiname, 40)} ({one_line(label, 50)})]", "card", prefix_sender
        desc = poiname or label
        return (f"[位置: {one_line(desc, 60)}]" if desc else "[位置]"), "card", prefix_sender

    if low == 50:
        root = _parse_xml(text)
        msg_txt = ""
        if root is not None:
            msg_txt = (root.findtext(".//VoIPBubbleMsg/msg") or "").strip()
        if not msg_txt:
            msg_txt = _re_tag(text, "msg")
        return (f"[音视频通话: {one_line(msg_txt, 40)}]" if msg_txt else "[音视频通话]"), "card", prefix_sender

    if low in (10000, 10002):
        s = _CTRL_XML_RE.sub("", text).strip()
        if s.startswith("<"):
            root = _parse_xml(s)
            if root is not None:
                stype = root.attrib.get("type", "")
                if stype == "revokemsg":
                    rep = (
                        root.findtext(".//revokemsg/replacemsg")
                        or root.findtext(".//revokemsg/content")
                        or ""
                    ).strip()
                    rep = one_line(strip_inline_tags(rep))
                    return (f"[系统] {rep}" if rep else "[系统] 撤回了一条消息"), "system", prefix_sender
                if stype == "pat":
                    tpl = (
                        root.findtext(".//pat/template")
                        or root.findtext(".//template")
                        or ""
                    ).strip()
                    if tpl:
                        return f"[拍一拍] {_resolve_pat_template(tpl, name_map, self_wxid)}", "system", prefix_sender
                joined = one_line(
                    strip_inline_tags(" ".join(t.strip() for t in root.itertext() if t and t.strip())),
                    160,
                )
                if joined:
                    return f"[系统] {joined}", "system", prefix_sender
        plain = one_line(strip_inline_tags(s), 160)
        return (f"[系统] {plain}" if plain else "[系统消息]"), "system", prefix_sender

    if low == 49:
        root = _parse_xml(text)
        title = des = url = src_name = ""
        atype = str(high) if high else ""
        if root is not None:
            title = (root.findtext(".//appmsg/title") or "").strip()
            des = (root.findtext(".//appmsg/des") or "").strip()
            url = (root.findtext(".//appmsg/url") or "").strip()
            xml_type = (root.findtext(".//appmsg/type") or "").strip()
            if not atype and xml_type:
                atype = xml_type
            src_name = (
                root.findtext(".//appmsg/sourcedisplayname")
                or root.findtext(".//appinfo/appname")
                or ""
            ).strip()
        else:
            title = _re_tag(text, "title")
            des = _re_tag(text, "des")
            url = _re_tag(text, "url")
            src_name = _re_tag(text, "sourcedisplayname")

        if atype == "57" or high == 57:
            ref_name = ref_type = ref_content = ""
            if root is not None:
                rm = root.find(".//appmsg/refermsg")
                if rm is not None:
                    ref_name = (rm.findtext("displayname") or "").strip()
                    ref_type = (rm.findtext("type") or "").strip()
                    ref_content = (rm.findtext("content") or "").strip()
            else:
                ref_name = _re_tag(text, "displayname")
                ref_content = _re_tag(text, "content")
            ref_summary = _summarize_refer_content(ref_type, ref_content, name_map, self_wxid)
            reply = title or ""
            if ref_name and ref_summary:
                quote = f"「引用 {one_line(ref_name, 16)}: {ref_summary}」"
            elif ref_summary:
                quote = f"「引用: {ref_summary}」"
            else:
                quote = "「引用消息」"
            return (f"{quote} {reply}" if reply else quote), "text", prefix_sender

        if atype in ("6", "74") or high in (6, 74):
            totallen = 0
            if root is not None:
                tl = (root.findtext(".//appmsg/appattach/totallen") or "").strip()
                if tl.isdigit():
                    totallen = int(tl)
            sz_str = _human_size(totallen)
            fname = one_line(title, 80) or "未命名文件"
            safe_fname = fname.replace("[", "【").replace("]", "】")
            label = f"文件: {safe_fname} ({sz_str})" if sz_str else f"文件: {safe_fname}"
            if link:
                return f"[{label}]({link})", "card", prefix_sender
            return f"[{label}]", "card", prefix_sender

        if atype == "87" or high == 87:
            notice = ""
            if root is not None:
                notice = (root.findtext(".//appmsg/textannouncement") or "").strip()
                if not notice:
                    raw_ann = (root.findtext(".//appmsg/announcement") or "").strip()
                    if raw_ann:
                        notice = strip_inline_tags(raw_ann).strip()
            else:
                notice = _re_tag(text, "textannouncement")
            notice = _CTRL_XML_RE.sub("", notice).strip()
            if notice:
                return (f"[群公告]\n{notice}" if "\n" in notice else f"[群公告] {notice}"), "text", prefix_sender
            return "[群公告]", "card", prefix_sender

        if atype == "19" or high == 19:
            t_str = one_line(title, 60) or "聊天记录"
            des_lines = [one_line(ln, 60) for ln in des.splitlines() if ln.strip()][:3]
            if des_lines:
                return f"[合并转发: {t_str}] {' / '.join(des_lines)}", "card", prefix_sender
            return f"[合并转发: {t_str}]", "card", prefix_sender

        if atype == "24" or high == 24:
            summary = one_line(title or des, 100)
            return (f"[笔记: {summary}]" if summary else "[笔记]"), "card", prefix_sender

        if atype == "2000" or high == 2000:
            feedesc = sub = ""
            if root is not None:
                feedesc = (root.findtext(".//wcpayinfo/feedesc") or "").strip()
                sub = (root.findtext(".//wcpayinfo/paysubtype") or "").strip()
            parts = [p for p in (feedesc, PAY_SUBTYPES.get(sub, "")) if p]
            return (f"[转账: {' '.join(parts)}]" if parts else "[转账]"), "card", prefix_sender

        if atype == "2001" or high == 2001:
            wish = ""
            if root is not None:
                wish = (
                    root.findtext(".//wcpayinfo/sendertitle")
                    or root.findtext(".//wcpayinfo/receivertitle")
                    or title
                ).strip()
            wish = one_line(wish, 40)
            return (f"[红包: {wish}]" if wish else "[红包]"), "card", prefix_sender

        if atype == "62" or high == 62:
            tpl = (root.findtext(".//patinfo/template") or "").strip() if root is not None else ""
            if tpl:
                return f"[拍一拍] {_resolve_pat_template(tpl, name_map, self_wxid)}", "system", prefix_sender
            return (f"[拍一拍] {one_line(title, 80)}" if title else "[拍一拍]"), "system", prefix_sender

        if atype == "53" or high == 53:
            body = title.strip() if title else one_line(des, 120)
            return (f"[接龙]\n{body}" if "\n" in body else f"[接龙] {body}"), "text", prefix_sender

        if atype in ("33", "36") or high in (33, 36):
            parts = [p for p in (one_line(src_name, 24), one_line(title, 60)) if p]
            return (f"[小程序: {' - '.join(parts)}]" if parts else "[小程序]"), "card", prefix_sender

        if atype == "51" or high == 51:
            author = desc = ""
            if root is not None:
                author = (root.findtext(".//finderFeed/nickname") or "").strip()
                desc = (root.findtext(".//finderFeed/desc") or "").strip()
            parts = [p for p in (one_line(author, 24), one_line(desc or title, 60)) if p]
            return (f"[视频号: {' - '.join(parts)}]" if parts else "[视频号]"), "card", prefix_sender

        if atype == "63" or high == 63:
            author = desc = ""
            if root is not None:
                author = (root.findtext(".//finderLive/nickname") or "").strip()
                desc = (root.findtext(".//finderLive/desc") or "").strip()
            parts = [p for p in (one_line(author, 24), one_line(desc or title, 60)) if p]
            return (f"[视频号直播: {' - '.join(parts)}]" if parts else "[视频号直播]"), "card", prefix_sender

        if atype in ("92", "3") or high in (92, 3):
            parts = [p for p in (one_line(title, 50), one_line(des, 30)) if p]
            return (f"[音乐: {' - '.join(parts)}]" if parts else "[音乐]"), "card", prefix_sender

        if atype == "8" or high == 8:
            return "[表情]", "media", prefix_sender

        if atype == "17" or high == 17:
            return f"[位置共享: {one_line(title, 50)}]" if title else "[位置共享]", "card", prefix_sender

        if atype in ("5", "4") or high in (5, 4):
            t_str = (one_line(title, 80) or "网页链接").replace("[", "【").replace("]", "】")
            if url.startswith(("http://", "https://")) and len(url) <= 220:
                safe_url = url.replace(" ", "%20").replace("(", "%28").replace(")", "%29")
                return f"[链接: {t_str}]({safe_url})", "card", prefix_sender
            if url.startswith(("http://", "https://")):
                short_url = url.split("?", 1)[0].replace(" ", "%20").replace("(", "%28").replace(")", "%29")
                if len(short_url) <= 120:
                    return f"[链接: {t_str}]({short_url})", "card", prefix_sender
            return f"[链接: {t_str}]", "card", prefix_sender

        if atype == "1" or high == 1:
            if title:
                return title.strip(), "text", prefix_sender

        fallback = one_line(title or des, 80)
        return (f"[卡片: {fallback}]" if fallback else f"[应用消息 type={atype or low}]"), "card", prefix_sender

    if text.strip().startswith("<"):
        t_re = _re_tag(text, "title")
        if t_re:
            return f"[消息: {one_line(t_re, 80)}]", "card", prefix_sender
        return f"[特殊消息 type={low}]", "card", prefix_sender
    plain = one_line(_CTRL_XML_RE.sub("", text), 120)
    return (plain if plain else f"[特殊消息 type={low}]"), "text", prefix_sender
