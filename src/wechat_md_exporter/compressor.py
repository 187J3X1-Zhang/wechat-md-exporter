"""聊天记录 Markdown 智能压缩引擎。

支持三档压缩模式（compact / extreme / light）：
- compact（紧凑，默认）：按日期分节，同人 N 分钟内（默认 5 分钟、单块上限 15 分钟）
  连续发言合并，省略秒数与同分钟重复时间戳，折叠连发相同纯媒体占位（×N），
  私聊超长昵称自动简称。
- extreme（极限，面向 AI/LLM）：15 分钟窗口合并（上限 30 分钟），过滤纯表情/拍一拍/
  系统消息，群聊自动生成短代号映射表（U1/U2/...）。
- light（轻度）：仅按日期分节并合并同人同分钟发言，保留每块时间戳与全部消息。
"""

from __future__ import annotations

import datetime
import re
from collections import Counter
from typing import Dict, List, Optional, Tuple

from .parser import one_line

WIN_RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


def sanitize_filename(name: str, fallback: str) -> str:
    s = re.sub(r"[\u200b-\u200f\u202a-\u202e\ufeff]", "", name or "")
    s = re.sub(r'[<>:"/\\|?*\x00-\x1f\x7f]', "_", s.strip())
    s = re.sub(r"\s+", " ", s).strip(" .")
    if not s or s.upper() in WIN_RESERVED_NAMES:
        s = fallback
    if len(s) > 70:
        s = s[:70].rstrip(" .")
    return s or fallback


def safe_dt(ts: int) -> datetime.datetime:
    if not ts or ts <= 0:
        return datetime.datetime(1970, 1, 1)
    try:
        return datetime.datetime.fromtimestamp(ts)
    except (OSError, OverflowError, ValueError):
        return datetime.datetime(1970, 1, 1)


def _short_label(display_name: str, is_group: bool) -> Tuple[str, bool]:
    clean = one_line(display_name)
    if not is_group and len(clean) > 8:
        return "对方", True
    if is_group and len(clean) > 12:
        return clean[:10].rstrip() + "…", True
    return clean, False


def _format_multiline_item(text: str, as_bullet: bool) -> str:
    lines = text.splitlines()
    if not lines:
        return "- " if as_bullet else ""
    if not as_bullet:
        return "\n".join(lines)
    if len(lines) == 1:
        return f"- {lines[0]}"
    return "\n".join([f"- {lines[0]}"] + [f"  {ln}" for ln in lines[1:]])


def render_chat_markdown(
    chat_title: str,
    chat_username: str,
    contact_info: dict,
    is_group: bool,
    messages: List[dict],
    self_nick: str,
    compression: str = "compact",
    merge_minutes: int = 5,
    extra_meta_lines: Optional[List[str]] = None,
) -> Tuple[str, dict]:
    """将标准化消息列表渲染并压缩为 Markdown 字符串，返回 (md_text, stats)。

    每条消息字典格式：{"ts": int, "sender": str, "text": str, "kind": str}
    """
    if not messages:
        return "", {
            "raw_messages": 0,
            "exported_messages": 0,
            "blocks": 0,
            "timestamps_emitted": 0,
            "collapsed_media": 0,
            "skipped_noise": 0,
            "first_date": "",
            "last_date": "",
            "last_ts": 0,
            "bytes": 0,
        }

    merge_minutes = max(1, int(merge_minutes or 5))
    if compression == "light":
        gap_sec = 60
        span_sec = 60
        omit_same_min_ts = False
        collapse_media = False
        filter_noise = False
        use_group_aliases = False
    elif compression == "extreme":
        gap_sec = max(merge_minutes, 15) * 60
        span_sec = max(merge_minutes * 3, 30) * 60
        omit_same_min_ts = True
        collapse_media = True
        filter_noise = True
        use_group_aliases = True
    else:  # compact
        gap_sec = merge_minutes * 60
        span_sec = max(merge_minutes * 3, 15) * 60
        omit_same_min_ts = True
        collapse_media = True
        filter_noise = False
        use_group_aliases = False

    filtered: List[dict] = []
    skipped_noise = 0
    for m in messages:
        if filter_noise and (m["kind"] == "system" or m["text"] == "[表情]"):
            skipped_noise += 1
            continue
        filtered.append(m)
    if not filtered:
        filtered = messages

    alias_notes: List[str] = []
    sender_display_cache: Dict[str, str] = {}

    if not is_group:
        peer_label, _ = _short_label(chat_title, is_group=False)
        if peer_label == "我":
            peer_label = "对方"
        alias_notes.append(f"`我` = {self_nick}，`{peer_label}` = {chat_title}")
        sender_display_cache["__PEER__"] = peer_label
    elif use_group_aliases:
        counts = Counter(
            m["sender"] for m in filtered if m["kind"] != "system" and m["sender"] != "我"
        )
        for idx, (sname, _) in enumerate(counts.most_common(), 1):
            code = f"U{idx}"
            sender_display_cache[sname] = code
            if idx <= 30:
                alias_notes.append(f"`{code}`={sname}")
        if len(counts) > 30:
            alias_notes.append(f"…等共 {len(counts)} 人")

    def resolve_label(m: dict) -> str:
        if m["kind"] == "system":
            return "__SYS__"
        if m["sender"] == "我":
            return "我"
        if not is_group:
            return sender_display_cache["__PEER__"]
        if use_group_aliases and m["sender"] in sender_display_cache:
            return sender_display_cache[m["sender"]]
        lbl, _ = _short_label(m["sender"], is_group=True)
        return lbl

    days: List[Tuple[str, List[dict]]] = []
    cur_date: Optional[str] = None
    cur_day_blocks: List[dict] = []
    total_blocks = 0
    collapsed_media_count = 0

    for m in filtered:
        dt = safe_dt(m["ts"])
        d_str = dt.strftime("%Y-%m-%d")
        hm_str = dt.strftime("%H:%M")
        label = resolve_label(m)

        if d_str != cur_date:
            if cur_date is not None:
                days.append((cur_date, cur_day_blocks))
            cur_date = d_str
            cur_day_blocks = []

        if m["kind"] == "system":
            cur_day_blocks.append({
                "kind": "system",
                "label": "",
                "hhmm": hm_str,
                "start_ts": m["ts"],
                "last_ts": m["ts"],
                "items": [(m["text"], "system")],
            })
            total_blocks += 1
            continue

        if (
            cur_day_blocks
            and cur_day_blocks[-1]["kind"] != "system"
            and cur_day_blocks[-1]["label"] == label
            and (m["ts"] - cur_day_blocks[-1]["last_ts"]) <= gap_sec
            and (m["ts"] - cur_day_blocks[-1]["start_ts"]) <= span_sec
        ):
            blk = cur_day_blocks[-1]
            blk["last_ts"] = m["ts"]
            blk["items"].append((m["text"], m["kind"]))
        else:
            cur_day_blocks.append({
                "kind": "msg",
                "label": label,
                "hhmm": hm_str,
                "start_ts": m["ts"],
                "last_ts": m["ts"],
                "items": [(m["text"], m["kind"])],
            })
            total_blocks += 1

    if cur_date is not None:
        days.append((cur_date, cur_day_blocks))

    first_dt = safe_dt(filtered[0]["ts"]).strftime("%Y-%m-%d")
    last_dt = safe_dt(filtered[-1]["ts"]).strftime("%Y-%m-%d")
    chat_kind_zh = "群聊" if is_group else ("企业微信" if "@openim" in chat_username else "私聊")

    remark = (contact_info.get("remark") or "").strip()
    nick = (contact_info.get("nick_name") or "").strip()
    id_desc = chat_title
    if remark and nick and remark != nick:
        id_desc = f"{remark}（昵称：{nick}）"
    elif chat_username and chat_username != chat_title and not remark and not nick:
        id_desc = f"{chat_title}（`{chat_username}`）"

    out_lines: List[str] = [f"# {chat_title}", ""]
    out_lines.append(
        f"> 类型：{chat_kind_zh} | 对象：{id_desc} | 时间：{first_dt} ~ {last_dt} | "
        f"原始消息：{len(messages):,} 条 → 压缩为 {total_blocks:,} 个发言块"
    )
    if alias_notes:
        out_lines.append(f"> 角色：{'，'.join(alias_notes)}")
    for extra in (extra_meta_lines or []):
        if extra:
            out_lines.append(f"> {extra}")
    out_lines.append("")

    ts_emitted = 0
    for d_str, blocks in days:
        out_lines.append(f"## {d_str}")
        out_lines.append("")
        last_shown_hm = None

        for blk in blocks:
            hm = blk["hhmm"]
            show_hm = (not omit_same_min_ts) or (hm != last_shown_hm)

            if blk["kind"] == "system":
                sys_txt = blk["items"][0][0]
                if show_hm:
                    out_lines.append(f"> `{hm}` *{sys_txt}*")
                    last_shown_hm = hm
                    ts_emitted += 1
                else:
                    out_lines.append(f"> *{sys_txt}*")
                out_lines.append("")
                continue

            items: List[str] = []
            if collapse_media:
                i = 0
                raw_items = blk["items"]
                while i < len(raw_items):
                    txt, knd = raw_items[i]
                    if knd == "media":
                        j = i + 1
                        while j < len(raw_items) and raw_items[j] == (txt, knd):
                            j += 1
                        run_len = j - i
                        if run_len > 1:
                            items.append(f"{txt} ×{run_len}")
                            collapsed_media_count += run_len - 1
                        else:
                            items.append(txt)
                        i = j
                    else:
                        items.append(txt)
                        i += 1
            else:
                items = [txt for txt, _ in blk["items"]]

            header = f"**{blk['label']}**"
            if show_hm:
                header += f" `{hm}`"
                last_shown_hm = hm
                ts_emitted += 1

            if len(items) == 1 and "\n" not in items[0]:
                out_lines.append(f"{header}：{items[0]}")
            elif len(items) == 1:
                out_lines.append(header)
                out_lines.append(_format_multiline_item(items[0], as_bullet=False))
            else:
                out_lines.append(header)
                for it in items:
                    out_lines.append(_format_multiline_item(it, as_bullet=True))
            out_lines.append("")

    md_text = "\n".join(out_lines).rstrip() + "\n"
    md_bytes = len(md_text.encode("utf-8"))
    return md_text, {
        "raw_messages": len(messages),
        "exported_messages": len(filtered),
        "blocks": total_blocks,
        "timestamps_emitted": ts_emitted,
        "collapsed_media": collapsed_media_count,
        "skipped_noise": skipped_noise,
        "first_date": first_dt,
        "last_date": last_dt,
        "last_ts": filtered[-1]["ts"],
        "bytes": md_bytes,
    }
