"""高层导出、日期范围计算、实时预览与 INDEX.md 索引生成服务。"""

from __future__ import annotations

import datetime
import os
import re
import time
import urllib.parse
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from .compressor import render_chat_markdown, sanitize_filename
from .parser import parse_message_content
from .wechat4 import ChatSummary, WeChatDataSession


@dataclass
class ExportOptions:
    out_dir: str = "./exports"
    compression: str = "compact"  # compact | extreme | light
    merge_minutes: int = 5
    since: Optional[str] = None   # YYYY-MM-DD
    until: Optional[str] = None   # YYYY-MM-DD
    preset: str = "all"           # all | 7d | 30d | 180d | year | custom
    min_kb: float = 0.0
    generate_index: bool = True
    merge_single_file: bool = False


def resolve_time_range(
    preset: str = "all",
    since: Optional[str] = None,
    until: Optional[str] = None,
    now: Optional[datetime.datetime] = None,
) -> Tuple[Optional[int], Optional[int], str]:
    """根据预设或起止日期返回 (since_ts, until_ts, 人类可读描述)。"""
    now = now or datetime.datetime.now()
    p = (preset or "all").strip().lower()

    if p == "all" and not since and not until:
        return None, None, "全部时间"

    if p in ("7d", "30d", "90d", "180d", "365d", "1y") and not since and not until:
        days_map = {"7d": 7, "30d": 30, "90d": 90, "180d": 180, "365d": 365, "1y": 365}
        days = days_map[p]
        start_dt = (now - datetime.timedelta(days=days - 1)).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        return int(start_dt.timestamp()), None, f"近 {days} 天（{start_dt.strftime('%Y-%m-%d')} 起）"

    if p == "year" and not since and not until:
        start_dt = datetime.datetime(now.year, 1, 1, 0, 0, 0)
        return int(start_dt.timestamp()), None, f"今年（{now.year}-01-01 起）"

    # 支持 --recent 形式的灵活短语（如 14d / 6m / 1y）
    m_rel = re.fullmatch(r"(\d+)([dmy])", p)
    if m_rel and not since and not until:
        n, unit = int(m_rel.group(1)), m_rel.group(2)
        days = n if unit == "d" else (n * 30 if unit == "m" else n * 365)
        start_dt = (now - datetime.timedelta(days=max(days - 1, 0))).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        return int(start_dt.timestamp()), None, f"近 {n}{unit}（{start_dt.strftime('%Y-%m-%d')} 起）"

    since_ts = None
    until_ts = None
    if since:
        dt_s = datetime.datetime.strptime(since.strip(), "%Y-%m-%d")
        since_ts = int(dt_s.timestamp())
    if until:
        dt_u = datetime.datetime.strptime(until.strip(), "%Y-%m-%d").replace(
            hour=23, minute=59, second=59
        )
        until_ts = int(dt_u.timestamp())

    if since_ts is not None and until_ts is not None and since_ts > until_ts:
        raise ValueError(f"起始日期（{since}）不能晚于结束日期（{until}）")

    label = f"{since or '不限'} ~ {until or '至今'}"
    return since_ts, until_ts, label


def _build_parsed_messages(
    session: WeChatDataSession,
    username: str,
    since_ts: Optional[int],
    until_ts: Optional[int],
) -> Tuple[List[dict], bool, str, dict]:
    is_group = username.endswith("@chatroom")
    cinfo = session.contacts.get(
        username, {"remark": "", "nick_name": "", "alias": "", "local_type": 0}
    )
    display_title = session.name_map.get(username, username) or username
    raw_rows = session.fetch_raw_messages(username, since_ts=since_ts, until_ts=until_ts)

    parsed: List[dict] = []
    for ltype, sender_wxid, ctime, content, comp in raw_rows:
        txt, kind, prefix_sender = parse_message_content(
            ltype, content, comp, is_group, session.name_map, session.self_wxid
        )
        if not sender_wxid and prefix_sender:
            sender_wxid = prefix_sender
        if kind == "system":
            sender_name = ""
        elif sender_wxid == session.self_wxid:
            sender_name = "我"
        elif sender_wxid:
            sender_name = session.name_map.get(sender_wxid, sender_wxid)
        else:
            sender_name = display_title if not is_group else "未知成员"

        parsed.append({
            "ts": int(ctime or 0),
            "sender": sender_name,
            "text": txt,
            "kind": kind,
        })
    return parsed, is_group, display_title, cinfo


def preview_chat(
    session: WeChatDataSession,
    username: str,
    options: ExportOptions,
    max_messages: int = 250,
) -> dict:
    """按当前时间跨度与压缩设置生成单个会话的实时预览与压缩统计。"""
    since_ts, until_ts, range_label = resolve_time_range(
        options.preset, options.since, options.until
    )
    parsed, is_group, display_title, cinfo = _build_parsed_messages(
        session, username, since_ts, until_ts
    )
    if not parsed:
        return {
            "username": username,
            "title": display_title,
            "range_label": range_label,
            "empty": True,
            "truncated": False,
            "markdown": f"# {display_title}\n\n> 在所选时间跨度（{range_label}）内暂无消息记录。\n",
            "stats": {
                "raw_messages": 0,
                "blocks": 0,
                "timestamps_emitted": 0,
                "username_reduction_pct": 0.0,
                "timestamp_reduction_pct": 0.0,
                "estimated_kb": 0.0,
            },
        }

    # 先对完整消息算一次精确压缩结果，再按需截断预览展示，确保统计 100% 真实
    full_md, full_st = render_chat_markdown(
        chat_title=display_title,
        chat_username=username,
        contact_info=cinfo,
        is_group=is_group,
        messages=parsed,
        self_nick=session.self_nick,
        compression=options.compression,
        merge_minutes=options.merge_minutes,
    )

    truncated = False
    preview_md = full_md
    if max_messages > 0 and len(parsed) > max_messages:
        truncated = True
        sample_msgs = parsed[-max_messages:]
        sample_md, _ = render_chat_markdown(
            chat_title=display_title,
            chat_username=username,
            contact_info=cinfo,
            is_group=is_group,
            messages=sample_msgs,
            self_nick=session.self_nick,
            compression=options.compression,
            merge_minutes=options.merge_minutes,
        )
        preview_md = (
            f"> ℹ️ 预览模式：该会话在所选范围内共 **{len(parsed):,}** 条消息，"
            f"下方展示最新 **{max_messages}** 条的实时压缩效果（正式导出包含全部内容）。\n\n"
            + sample_md
        )

    raw_n = full_st["raw_messages"]
    return {
        "username": username,
        "title": display_title,
        "range_label": range_label,
        "empty": False,
        "truncated": truncated,
        "markdown": preview_md,
        "stats": {
            "raw_messages": raw_n,
            "blocks": full_st["blocks"],
            "timestamps_emitted": full_st["timestamps_emitted"],
            "collapsed_media": full_st["collapsed_media"],
            "first_date": full_st["first_date"],
            "last_date": full_st["last_date"],
            "username_reduction_pct": round((1 - full_st["blocks"] / raw_n) * 100, 1) if raw_n else 0.0,
            "timestamp_reduction_pct": round((1 - full_st["timestamps_emitted"] / raw_n) * 100, 1) if raw_n else 0.0,
            "estimated_kb": round(full_st["bytes"] / 1024.0, 1),
        },
    }


def filter_chats(
    chats: Sequence[ChatSummary],
    scope: str = "all",
    include_filehelper: bool = False,
    keywords: Optional[Sequence[str]] = None,
    wxids: Optional[Sequence[str]] = None,
) -> List[ChatSummary]:
    """按类别、关键词或精确 wxid 列表筛选会话。"""
    wxid_set = {w.strip() for w in (wxids or []) if w.strip()}
    kw_list = [k.strip().lower() for k in (keywords or []) if k.strip()]

    result: List[ChatSummary] = []
    for c in chats:
        if wxid_set:
            if c.username not in wxid_set and c.md5 not in wxid_set:
                continue
        else:
            if scope == "private":
                if c.category not in ("private", "openim"):
                    if not (include_filehelper and c.username == "filehelper"):
                        continue
            elif scope == "group":
                if c.category != "group":
                    continue
            elif scope == "all":
                if c.category == "system" and c.username != "filehelper":
                    continue

        if kw_list:
            hay = f"{c.display_name} {c.remark} {c.nick_name} {c.username}".lower()
            if not any(kw in hay for kw in kw_list):
                continue
        result.append(c)
    result.sort(key=lambda x: (-x.message_count, -x.last_ts))
    return result


def export_chats(
    session: WeChatDataSession,
    usernames: Sequence[str],
    options: ExportOptions,
    progress_cb: Optional[Callable[[int, int, str], None]] = None,
) -> dict:
    """导出指定会话列表到 Markdown 文件，返回详细导出统计。"""
    t0 = time.time()
    since_ts, until_ts, range_label = resolve_time_range(
        options.preset, options.since, options.until
    )
    out_root = os.path.abspath(options.out_dir)
    os.makedirs(out_root, exist_ok=True)

    used_filenames: Dict[str, set] = {"私聊": set(), "群聊": set()}
    index_rows: List[dict] = []
    merged_parts: List[str] = []

    total_target = len(usernames)
    skipped_empty = 0
    skipped_small = 0
    total_raw_msgs = 0
    total_blocks = 0
    total_ts_emitted = 0
    total_collapsed_media = 0
    total_bytes_written = 0

    for idx, username in enumerate(usernames, 1):
        display_title = session.name_map.get(username, username) or username
        if progress_cb:
            progress_cb(idx, total_target, display_title)

        parsed, is_group, display_title, cinfo = _build_parsed_messages(
            session, username, since_ts, until_ts
        )
        if not parsed:
            skipped_empty += 1
            continue

        md_text, st = render_chat_markdown(
            chat_title=display_title,
            chat_username=username,
            contact_info=cinfo,
            is_group=is_group,
            messages=parsed,
            self_nick=session.self_nick,
            compression=options.compression,
            merge_minutes=options.merge_minutes,
        )
        md_bytes = md_text.encode("utf-8")
        if options.min_kb > 0 and len(md_bytes) < options.min_kb * 1024:
            skipped_small += 1
            continue

        total_raw_msgs += st["raw_messages"]
        total_blocks += st["blocks"]
        total_ts_emitted += st["timestamps_emitted"]
        total_collapsed_media += st["collapsed_media"]

        if options.merge_single_file:
            merged_parts.append(md_text)
            index_rows.append({
                "title": display_title,
                "kind": "群聊" if is_group else ("企业微信" if "@openim" in username else "私聊"),
                "rel_link": "",
                "raw_messages": st["raw_messages"],
                "blocks": st["blocks"],
                "first_date": st["first_date"],
                "last_date": st["last_date"],
                "last_ts": st["last_ts"],
                "size_kb": len(md_bytes) / 1024.0,
            })
        else:
            subdir_name = "群聊" if is_group else "私聊"
            subdir = os.path.join(out_root, subdir_name)
            os.makedirs(subdir, exist_ok=True)

            base_fname = sanitize_filename(display_title, username)
            fname = base_fname
            md5 = session.chats[username].md5 if username in session.chats else username[:6]
            if fname.lower() in used_filenames[subdir_name]:
                fname = f"{base_fname}_{md5[:6]}"
            used_filenames[subdir_name].add(fname.lower())

            out_file = os.path.join(subdir, f"{fname}.md")
            with open(out_file, "wb") as f:
                f.write(md_bytes)

            total_bytes_written += len(md_bytes)
            index_rows.append({
                "title": display_title,
                "kind": "群聊" if is_group else ("企业微信" if "@openim" in username else "私聊"),
                "rel_link": f"{subdir_name}/{fname}.md",
                "raw_messages": st["raw_messages"],
                "blocks": st["blocks"],
                "first_date": st["first_date"],
                "last_date": st["last_date"],
                "last_ts": st["last_ts"],
                "size_kb": len(md_bytes) / 1024.0,
            })

    merged_file_path = None
    index_path = None
    now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    block_ratio = (1 - total_blocks / total_raw_msgs) * 100 if total_raw_msgs else 0.0
    ts_ratio = (1 - total_ts_emitted / total_raw_msgs) * 100 if total_raw_msgs else 0.0

    if options.merge_single_file and merged_parts:
        stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        merged_file_path = os.path.join(out_root, f"微信聊天记录合并_{stamp}.md")
        header = (
            f"# 微信聊天记录合并导出\n\n"
            f"> 导出时间：{now_str} | 时间跨度：{range_label} | 压缩模式：`{options.compression}`\n"
            f"> 共包含 **{len(merged_parts)}** 个会话、**{total_raw_msgs:,}** 条消息 → **{total_blocks:,}** 个发言块\n\n---\n\n"
        )
        merged_bytes = (header + "\n---\n\n".join(merged_parts)).encode("utf-8")
        with open(merged_file_path, "wb") as f:
            f.write(merged_bytes)
        total_bytes_written = len(merged_bytes)
    elif options.generate_index and index_rows:
        index_rows.sort(key=lambda x: (-x["raw_messages"], -x["last_ts"]))
        min_note = f" | 体积过滤：≥ {options.min_kb:g} KB" if options.min_kb > 0 else ""
        idx_lines = [
            "# 微信聊天记录导出索引",
            "",
            f"- **导出时间**：{now_str}",
            f"- **账号**：{session.self_nick} (`{session.self_wxid}`)",
            f"- **时间跨度**：{range_label} | **压缩模式**：`{options.compression}`（合并窗口 {options.merge_minutes} 分钟）{min_note}",
            f"- **统计总览**：导出 **{len(index_rows)}** 个会话、**{total_raw_msgs:,}** 条原始消息 → "
            f"压缩为 **{total_blocks:,}** 个发言块（减少 **{block_ratio:.1f}%** 用户名重复），"
            f"保留 **{total_ts_emitted:,}** 个时间戳（减少 **{ts_ratio:.1f}%** 重复），"
            f"折叠连发媒体 **{total_collapsed_media:,}** 条，总大小 **{total_bytes_written / 1024 / 1024:.2f} MB**",
            "",
            "| # | 会话名称 | 类型 | 消息数 | 发言块 | 时间跨度 | 大小 | 文件 |",
            "|---:|---|---|---:|---:|---|---:|---|",
        ]
        for i, r in enumerate(index_rows, 1):
            esc_title = r["title"].replace("|", "\\|")
            url_link = urllib.parse.quote(r["rel_link"], safe="/")
            idx_lines.append(
                f"| {i} | {esc_title} | {r['kind']} | {r['raw_messages']:,} | {r['blocks']:,} | "
                f"{r['first_date']} ~ {r['last_date']} | {r['size_kb']:.1f} KB | [打开]({url_link}) |"
            )
        index_path = os.path.join(out_root, "INDEX.md")
        with open(index_path, "w", encoding="utf-8", newline="\n") as f:
            f.write("\n".join(idx_lines) + "\n")

    return {
        "out_dir": out_root,
        "index_path": index_path,
        "merged_file_path": merged_file_path,
        "range_label": range_label,
        "exported_chats": len(index_rows),
        "skipped_empty": skipped_empty,
        "skipped_small": skipped_small,
        "raw_messages": total_raw_msgs,
        "blocks": total_blocks,
        "timestamps_emitted": total_ts_emitted,
        "collapsed_media": total_collapsed_media,
        "username_reduction_pct": round(block_ratio, 1),
        "timestamp_reduction_pct": round(ts_ratio, 1),
        "total_bytes": total_bytes_written,
        "elapsed_sec": round(time.time() - t0, 2),
    }
