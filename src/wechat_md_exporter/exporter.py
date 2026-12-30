"""高层导出、日期范围计算、实时预览、全模态附件导出与 INDEX.md 索引生成服务。"""

from __future__ import annotations

import datetime
import hashlib
import os
import re
import time
import urllib.parse
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Sequence, Set, Tuple

from .compressor import render_chat_markdown, sanitize_filename
from .media import (
    MODALITY_LABELS_ZH,
    MODALITY_SUBDIRS,
    SUPPORTED_MODALITIES,
    MediaExportOptions,
    build_media_stem,
    export_attachment_file,
    export_image_candidates,
    export_video_file,
    export_voice_blob,
    is_ffmpeg_available,
    is_silk_decoder_available,
)
from .parser import extract_media_xml_meta, parse_message_content
from .wechat4 import ChatSummary, RawMessage, WeChatDataSession


@dataclass
class ExportOptions:
    out_dir: str = "./wechat_exports"
    compression: str = "compact"  # compact | extreme | light
    merge_minutes: int = 5
    since: Optional[str] = None   # YYYY-MM-DD
    until: Optional[str] = None   # YYYY-MM-DD
    preset: str = "all"           # all | 7d | 30d | 180d | year | custom
    min_kb: float = 0.0
    generate_index: bool = True
    merge_single_file: bool = False
    media: MediaExportOptions = field(default_factory=MediaExportOptions)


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


def _detect_msg_modality(local_type: int) -> Optional[str]:
    low = local_type & 0xFFFFFFFF
    high = local_type >> 32
    if low == 34:
        return "voice"
    if low == 3:
        return "image"
    if low == 43:
        return "video"
    if low == 49 and high in (6, 74):
        return "file"
    return None


def _resolve_sender(
    session: WeChatDataSession,
    chat_username: str,
    sender_wxid: str,
    is_group: bool,
    display_title: str,
) -> str:
    if hasattr(session, "resolve_sender_name"):
        return session.resolve_sender_name(chat_username, sender_wxid, is_group, display_title)
    if not sender_wxid:
        return display_title if not is_group else "未知成员"
    if sender_wxid == session.self_wxid:
        return "我"
    return session.name_map.get(sender_wxid, sender_wxid)


def _normalize_raw_message(row) -> RawMessage:
    if isinstance(row, RawMessage):
        return row
    if len(row) >= 8:
        return RawMessage(
            local_id=int(row[0] or 0),
            server_id=int(row[1] or 0),
            local_type=int(row[2] or 0),
            sender_wxid=str(row[3] or ""),
            create_time=int(row[4] or 0),
            message_content=row[5],
            compress_content=row[6],
            packed_info_data=row[7],
        )
    return RawMessage(
        local_id=0,
        server_id=0,
        local_type=int(row[0] or 0),
        sender_wxid=str(row[1] or ""),
        create_time=int(row[2] or 0),
        message_content=row[3],
        compress_content=row[4],
        packed_info_data=None,
    )


def _build_parsed_messages(
    session: WeChatDataSession,
    username: str,
    since_ts: Optional[int],
    until_ts: Optional[int],
    media_handler: Optional[Callable[[RawMessage, str], Optional[Tuple[str, bool]]]] = None,
) -> Tuple[List[dict], bool, str, dict, Dict[str, int]]:
    is_group = username.endswith("@chatroom")
    cinfo = session.contacts.get(
        username, {"remark": "", "nick_name": "", "alias": "", "local_type": 0}
    )
    display_title = session.name_map.get(username, username) or username
    raw_rows = session.fetch_raw_messages(username, since_ts=since_ts, until_ts=until_ts)

    parsed: List[dict] = []
    modality_totals: Dict[str, int] = {m: 0 for m in SUPPORTED_MODALITIES}

    for row in raw_rows:
        msg = _normalize_raw_message(row)
        modality = _detect_msg_modality(msg.local_type)
        media_link: Optional[str] = None
        media_is_thumb = False
        if modality is not None:
            modality_totals[modality] += 1
            if media_handler is not None:
                res = media_handler(msg, modality)
                if res is not None:
                    media_link, media_is_thumb = res

        txt, kind, prefix_sender = parse_message_content(
            msg.local_type,
            msg.message_content,
            msg.compress_content,
            is_group,
            session.name_map,
            session.self_wxid,
            known_sender_wxid=msg.sender_wxid,
            packed_info=msg.packed_info_data,
            media_link=media_link,
            media_is_thumb=media_is_thumb,
        )
        sender_wxid = msg.sender_wxid or (prefix_sender or "")
        if kind == "system":
            sender_name = ""
        else:
            sender_name = _resolve_sender(session, username, sender_wxid, is_group, display_title)

        parsed.append({
            "ts": msg.create_time,
            "sender": sender_name,
            "text": txt,
            "kind": kind,
        })
    return parsed, is_group, display_title, cinfo, modality_totals


def _fmt_modality_summary(counts: Dict[str, int]) -> str:
    parts = [
        f"{MODALITY_LABELS_ZH[m]} {counts[m]:,}"
        for m in SUPPORTED_MODALITIES
        if counts.get(m, 0) > 0
    ]
    return " / ".join(parts) if parts else "-"


def preview_chat(
    session: WeChatDataSession,
    username: str,
    options: ExportOptions,
    max_messages: int = 250,
) -> dict:
    """按当前时间跨度、压缩与多模态设置生成单个会话的实时只读预览（不写附件文件）。"""
    since_ts, until_ts, range_label = resolve_time_range(
        options.preset, options.since, options.until
    )
    chat_md5 = (
        session.chats[username].md5
        if username in session.chats
        else hashlib.md5(username.encode("utf-8")).hexdigest()
    )

    exportable: Dict[str, int] = {m: 0 for m in SUPPORTED_MODALITIES}
    preview_voice_ext = (
        "mp3"
        if (options.media.normalized_voice_format() == "mp3" and is_ffmpeg_available())
        else "wav"
    )
    max_fbytes = options.media.max_file_bytes()

    def _preview_media(msg: RawMessage, modality: str) -> Optional[Tuple[str, bool]]:
        stem = build_media_stem(msg.create_time, msg.server_id, msg.local_id)
        if modality == "voice":
            if hasattr(session, "has_voice_blob") and session.has_voice_blob(
                msg.server_id, username, msg.local_id
            ):
                exportable["voice"] += 1
                if options.media.voice:
                    return f"{MODALITY_SUBDIRS['voice']}/{stem}.{preview_voice_ext}", False
            return None

        if modality == "image":
            if hasattr(session, "resolve_image_candidates"):
                meta = extract_media_xml_meta(msg.local_type, msg.message_content, msg.compress_content)
                cands = session.resolve_image_candidates(
                    chat_md5, msg, xml_md5=meta.get("md5", ""), prefer_hd=options.media.image_prefer_hd
                )
                if cands:
                    exportable["image"] += 1
                    if options.media.image:
                        return f"{MODALITY_SUBDIRS['image']}/{stem}.jpg", cands[0][1]
            return None

        if modality == "video":
            if hasattr(session, "resolve_video_source"):
                meta = extract_media_xml_meta(msg.local_type, msg.message_content, msg.compress_content)
                src, is_thumb = session.resolve_video_source(
                    msg, xml_md5=meta.get("md5", ""), raw_md5=meta.get("raw_md5", "")
                )
                if src:
                    exportable["video"] += 1
                    if options.media.video:
                        ext = "jpg" if is_thumb else "mp4"
                        suf = "_thumb" if is_thumb else ""
                        return f"{MODALITY_SUBDIRS['video']}/{stem}{suf}.{ext}", is_thumb
            return None

        if modality == "file":
            if hasattr(session, "resolve_file_source"):
                meta = extract_media_xml_meta(msg.local_type, msg.message_content, msg.compress_content)
                src = session.resolve_file_source(
                    msg, xml_md5=meta.get("md5", ""), xml_title=meta.get("title", "")
                )
                if src and os.path.isfile(src):
                    if max_fbytes == 0 or os.path.getsize(src) <= max_fbytes:
                        exportable["file"] += 1
                        if options.media.file:
                            fname = sanitize_filename(
                                os.path.splitext(meta.get("title") or os.path.basename(src))[0], "file"
                            ) + os.path.splitext(src)[1]
                            return f"{MODALITY_SUBDIRS['file']}/{urllib.parse.quote(fname)}", False
            return None
        return None

    parsed, is_group, display_title, cinfo, totals = _build_parsed_messages(
        session, username, since_ts, until_ts, media_handler=_preview_media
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
                "voice_messages": 0,
                "exportable_voices": 0,
                "media_messages": totals,
                "exportable_media": exportable,
            },
        }

    extra_meta: List[str] = []
    enabled_parts = [
        f"{MODALITY_LABELS_ZH[m]} {exportable[m]} 项 (`{MODALITY_SUBDIRS[m]}/`)"
        for m in options.media.enabled_modalities
        if exportable[m] > 0
    ]
    if enabled_parts:
        extra_meta.append(f"多模态附件预计导出：{'，'.join(enabled_parts)}")

    full_md, full_st = render_chat_markdown(
        chat_title=display_title,
        chat_username=username,
        contact_info=cinfo,
        is_group=is_group,
        messages=parsed,
        self_nick=session.self_nick,
        compression=options.compression,
        merge_minutes=options.merge_minutes,
        extra_meta_lines=extra_meta,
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
            extra_meta_lines=extra_meta,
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
            "voice_messages": totals["voice"],
            "exportable_voices": exportable["voice"],
            "media_messages": totals,
            "exportable_media": exportable,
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


def _cleanup_created_files(paths: Sequence[str], dirs_to_prune: Sequence[str]) -> None:
    for p in paths:
        try:
            if os.path.isfile(p):
                os.remove(p)
        except OSError:
            pass
    for d in dirs_to_prune:
        if not d:
            continue
        try:
            if os.path.isdir(d) and not os.listdir(d):
                os.rmdir(d)
        except OSError:
            pass


def export_chats(
    session: WeChatDataSession,
    usernames: Sequence[str],
    options: ExportOptions,
    progress_cb: Optional[Callable[[int, int, str], None]] = None,
) -> dict:
    """导出指定会话列表到 Markdown（及可选语音/图片/视频/文件多模态目录），返回详细统计。

    目录布局规范：
      - 纯文本模式（未开启任何多模态开关）：
          <out_dir>/<私聊|群聊>/<会话名>.md
      - 多模态目录包模式（开启任意开关）：
          <out_dir>/<私聊|群聊>/<会话名>/<会话名>.md
          <out_dir>/<私聊|群聊>/<会话名>/{voice,image,video,file}/...
      - 合并单文件模式（merge_single_file=True）：
          <out_dir>/微信聊天记录合并_<时间戳>.md
          <out_dir>/{voice,image,video,file}/...
    """
    t0 = time.time()
    since_ts, until_ts, range_label = resolve_time_range(
        options.preset, options.since, options.until
    )
    out_root = os.path.abspath(options.out_dir)
    os.makedirs(out_root, exist_ok=True)

    media_opts = options.media
    if media_opts.voice and not is_silk_decoder_available():
        raise RuntimeError("已开启语音导出，但当前环境缺少 SILK 解码库 pysilk-mod。")
    preferred_voice_fmt = media_opts.normalized_voice_format()
    max_file_bytes = media_opts.max_file_bytes()
    bundle_mode = bool(media_opts.any_enabled)

    used_filenames: Dict[str, Set[str]] = {"私聊": set(), "群聊": set()}
    used_merge_prefixes: Set[str] = set()
    merged_used_file_names: Set[str] = set()
    index_rows: List[dict] = []
    merged_parts: List[str] = []

    total_target = len(usernames)
    skipped_empty = 0
    skipped_small = 0
    total_raw_msgs = 0
    total_blocks = 0
    total_ts_emitted = 0
    total_collapsed_media = 0
    total_md_bytes = 0

    tot_media_counts: Dict[str, int] = {m: 0 for m in SUPPORTED_MODALITIES}
    tot_media_bytes: Dict[str, int] = {m: 0 for m in SUPPORTED_MODALITIES}
    tot_media_failed: Dict[str, int] = {m: 0 for m in SUPPORTED_MODALITIES}
    used_voice_exts: Set[str] = set()

    img_aes_key = getattr(session, "image_aes_key", None)
    img_xor_key = getattr(session, "image_xor_key", None)

    reader_cm = (
        session.open_voice_reader()
        if (media_opts.voice and hasattr(session, "open_voice_reader"))
        else None
    )

    def _run_export(voice_reader) -> None:
        nonlocal skipped_empty, skipped_small
        nonlocal total_raw_msgs, total_blocks, total_ts_emitted
        nonlocal total_collapsed_media, total_md_bytes

        for idx, username in enumerate(usernames, 1):
            display_title = session.name_map.get(username, username) or username
            if progress_cb:
                progress_cb(idx, total_target, display_title)

            is_group = username.endswith("@chatroom")
            subdir_name = "群聊" if is_group else "私聊"
            chat_md5 = (
                session.chats[username].md5
                if username in session.chats
                else hashlib.md5(username.encode("utf-8")).hexdigest()
            )

            base_fname = sanitize_filename(display_title, username)
            if options.merge_single_file:
                fname = base_fname
                if fname.lower() in used_merge_prefixes:
                    fname = f"{base_fname}_{chat_md5[:6]}"
                used_merge_prefixes.add(fname.lower())
                chat_bundle_dir = out_root
                media_prefix = sanitize_filename(fname, chat_md5[:8])[:24]
                chat_used_file_names = merged_used_file_names
            else:
                fname = base_fname
                if fname.lower() in used_filenames[subdir_name]:
                    fname = f"{base_fname}_{chat_md5[:6]}"
                used_filenames[subdir_name].add(fname.lower())
                subdir = os.path.join(out_root, subdir_name)
                chat_bundle_dir = os.path.join(subdir, fname) if bundle_mode else subdir
                media_prefix = ""
                chat_used_file_names = set()

            modality_dirs = {
                m: os.path.join(chat_bundle_dir, MODALITY_SUBDIRS[m])
                for m in SUPPORTED_MODALITIES
            }

            chat_counts: Dict[str, int] = {m: 0 for m in SUPPORTED_MODALITIES}
            chat_bytes: Dict[str, int] = {m: 0 for m in SUPPORTED_MODALITIES}
            chat_failed: Dict[str, int] = {m: 0 for m in SUPPORTED_MODALITIES}
            chat_voice_exts: Set[str] = set()
            created_files: List[str] = []
            used_stems: Dict[str, Set[str]] = {m: set() for m in SUPPORTED_MODALITIES}

            def _unique_stem(modality: str, msg: RawMessage) -> str:
                stem = build_media_stem(
                    msg.create_time, msg.server_id, msg.local_id, prefix=media_prefix
                )
                pool = used_stems[modality]
                if stem in pool:
                    stem = f"{stem}_{len(pool) + 1}"
                pool.add(stem)
                return stem

            def _export_one_media(msg: RawMessage, modality: str) -> Optional[Tuple[str, bool]]:
                if not getattr(media_opts, modality, False):
                    return None
                mdir = modality_dirs[modality]
                sub = MODALITY_SUBDIRS[modality]

                if modality == "voice":
                    if voice_reader is None:
                        return None
                    blob = voice_reader.get_blob(msg.server_id, username, msg.local_id)
                    if not blob:
                        return None
                    stem = _unique_stem("voice", msg)
                    try:
                        v_fname, actual_ext, nbytes = export_voice_blob(
                            blob, mdir, stem,
                            preferred_format=preferred_voice_fmt,
                            sample_rate=media_opts.voice_sample_rate,
                        )
                        created_files.append(os.path.join(mdir, v_fname))
                        chat_counts["voice"] += 1
                        chat_bytes["voice"] += nbytes
                        chat_voice_exts.add(actual_ext)
                        return f"{sub}/{urllib.parse.quote(v_fname)}", False
                    except Exception:
                        chat_failed["voice"] += 1
                        return None

                if modality == "image":
                    if not hasattr(session, "resolve_image_candidates"):
                        return None
                    meta = extract_media_xml_meta(msg.local_type, msg.message_content, msg.compress_content)
                    cands = session.resolve_image_candidates(
                        chat_md5, msg, xml_md5=meta.get("md5", ""), prefer_hd=media_opts.image_prefer_hd
                    )
                    if not cands:
                        return None
                    stem = _unique_stem("image", msg)
                    try:
                        res = export_image_candidates(
                            cands, mdir, stem, aes_key=img_aes_key, xor_key=img_xor_key
                        )
                        if res is None:
                            chat_failed["image"] += 1
                            return None
                        i_fname, _ext, nbytes, is_thumb = res
                        created_files.append(os.path.join(mdir, i_fname))
                        chat_counts["image"] += 1
                        chat_bytes["image"] += nbytes
                        return f"{sub}/{urllib.parse.quote(i_fname)}", is_thumb
                    except Exception:
                        chat_failed["image"] += 1
                        return None

                if modality == "video":
                    if not hasattr(session, "resolve_video_source"):
                        return None
                    meta = extract_media_xml_meta(msg.local_type, msg.message_content, msg.compress_content)
                    src, is_thumb = session.resolve_video_source(
                        msg, xml_md5=meta.get("md5", ""), raw_md5=meta.get("raw_md5", "")
                    )
                    if not src:
                        return None
                    stem = _unique_stem("video", msg)
                    try:
                        v_fname, _ext, nbytes = export_video_file(src, mdir, stem, is_thumb=is_thumb)
                        created_files.append(os.path.join(mdir, v_fname))
                        chat_counts["video"] += 1
                        chat_bytes["video"] += nbytes
                        return f"{sub}/{urllib.parse.quote(v_fname)}", is_thumb
                    except Exception:
                        chat_failed["video"] += 1
                        return None

                if modality == "file":
                    if not hasattr(session, "resolve_file_source"):
                        return None
                    meta = extract_media_xml_meta(msg.local_type, msg.message_content, msg.compress_content)
                    src = session.resolve_file_source(
                        msg, xml_md5=meta.get("md5", ""), xml_title=meta.get("title", "")
                    )
                    if not src:
                        return None
                    pref_name = meta.get("title") or os.path.basename(src)
                    if media_prefix:
                        pref_name = f"{media_prefix}_{pref_name}"
                    try:
                        res = export_attachment_file(
                            src, mdir, pref_name, chat_used_file_names, max_bytes=max_file_bytes
                        )
                        if res is None:
                            return None
                        f_fname, nbytes = res
                        created_files.append(os.path.join(mdir, f_fname))
                        chat_counts["file"] += 1
                        chat_bytes["file"] += nbytes
                        return f"{sub}/{urllib.parse.quote(f_fname)}", False
                    except Exception:
                        chat_failed["file"] += 1
                        return None
                return None

            prune_dirs = list(modality_dirs.values()) + (
                [chat_bundle_dir] if (bundle_mode and not options.merge_single_file) else []
            )

            parsed, is_group, display_title, cinfo, _totals = _build_parsed_messages(
                session,
                username,
                since_ts,
                until_ts,
                media_handler=_export_one_media if bundle_mode else None,
            )
            if not parsed:
                _cleanup_created_files(created_files, prune_dirs)
                skipped_empty += 1
                continue

            extra_meta: List[str] = []
            exported_parts = []
            for m in SUPPORTED_MODALITIES:
                if chat_counts[m] > 0:
                    kb = chat_bytes[m] / 1024.0
                    sz_s = f"{kb / 1024:.2f} MB" if kb >= 1024 else f"{kb:.1f} KB"
                    exported_parts.append(
                        f"{MODALITY_LABELS_ZH[m]} {chat_counts[m]} 项 (`{MODALITY_SUBDIRS[m]}/`，{sz_s})"
                    )
            if exported_parts:
                extra_meta.append(f"多模态附件：{'，'.join(exported_parts)}")

            md_text, st = render_chat_markdown(
                chat_title=display_title,
                chat_username=username,
                contact_info=cinfo,
                is_group=is_group,
                messages=parsed,
                self_nick=session.self_nick,
                compression=options.compression,
                merge_minutes=options.merge_minutes,
                extra_meta_lines=extra_meta,
            )
            md_bytes = md_text.encode("utf-8")
            if options.min_kb > 0 and len(md_bytes) < options.min_kb * 1024:
                _cleanup_created_files(created_files, prune_dirs)
                skipped_small += 1
                continue

            total_raw_msgs += st["raw_messages"]
            total_blocks += st["blocks"]
            total_ts_emitted += st["timestamps_emitted"]
            total_collapsed_media += st["collapsed_media"]
            for m in SUPPORTED_MODALITIES:
                tot_media_counts[m] += chat_counts[m]
                tot_media_bytes[m] += chat_bytes[m]
                tot_media_failed[m] += chat_failed[m]
            used_voice_exts.update(chat_voice_exts)

            if options.merge_single_file:
                merged_parts.append(md_text)
                index_rows.append({
                    "title": display_title,
                    "kind": "群聊" if is_group else ("企业微信" if "@openim" in username else "私聊"),
                    "rel_link": "",
                    "raw_messages": st["raw_messages"],
                    "blocks": st["blocks"],
                    "media_counts": dict(chat_counts),
                    "first_date": st["first_date"],
                    "last_date": st["last_date"],
                    "last_ts": st["last_ts"],
                    "size_kb": len(md_bytes) / 1024.0,
                })
            else:
                os.makedirs(chat_bundle_dir, exist_ok=True)
                out_file = os.path.join(chat_bundle_dir, f"{fname}.md")
                with open(out_file, "wb") as f:
                    f.write(md_bytes)

                total_md_bytes += len(md_bytes)
                rel_link = (
                    f"{subdir_name}/{fname}/{fname}.md"
                    if bundle_mode
                    else f"{subdir_name}/{fname}.md"
                )
                index_rows.append({
                    "title": display_title,
                    "kind": "群聊" if is_group else ("企业微信" if "@openim" in username else "私聊"),
                    "rel_link": rel_link,
                    "raw_messages": st["raw_messages"],
                    "blocks": st["blocks"],
                    "media_counts": dict(chat_counts),
                    "first_date": st["first_date"],
                    "last_date": st["last_date"],
                    "last_ts": st["last_ts"],
                    "size_kb": len(md_bytes) / 1024.0,
                })

    if reader_cm is not None:
        with reader_cm as vr:
            _run_export(vr)
    else:
        _run_export(None)

    merged_file_path = None
    index_path = None
    now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    block_ratio = (1 - total_blocks / total_raw_msgs) * 100 if total_raw_msgs else 0.0
    ts_ratio = (1 - total_ts_emitted / total_raw_msgs) * 100 if total_raw_msgs else 0.0
    total_media_files = sum(tot_media_counts.values())
    total_media_bytes = sum(tot_media_bytes.values())

    if options.merge_single_file and merged_parts:
        stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        merged_file_path = os.path.join(out_root, f"微信聊天记录合并_{stamp}.md")
        media_hdr = (
            f" | 多模态附件：{_fmt_modality_summary(tot_media_counts)}（{total_media_bytes / 1024 / 1024:.2f} MB）"
            if total_media_files > 0
            else ""
        )
        header = (
            f"# 微信聊天记录合并导出\n\n"
            f"> 导出时间：{now_str} | 时间跨度：{range_label} | 压缩模式：`{options.compression}`\n"
            f"> 共包含 **{len(merged_parts)}** 个会话、**{total_raw_msgs:,}** 条消息 → **{total_blocks:,}** 个发言块{media_hdr}\n\n---\n\n"
        )
        merged_bytes = (header + "\n---\n\n".join(merged_parts)).encode("utf-8")
        with open(merged_file_path, "wb") as f:
            f.write(merged_bytes)
        total_md_bytes = len(merged_bytes)
    elif options.generate_index and index_rows:
        index_rows.sort(key=lambda x: (-x["raw_messages"], -x["last_ts"]))
        min_note = f" | 体积过滤：≥ {options.min_kb:g} KB" if options.min_kb > 0 else ""
        media_note = (
            f" | 多模态附件：{_fmt_modality_summary(tot_media_counts)}（{total_media_bytes / 1024 / 1024:.2f} MB）"
            if bundle_mode
            else ""
        )
        idx_lines = [
            "# 微信聊天记录导出索引",
            "",
            f"- **导出时间**：{now_str}",
            f"- **账号**：{session.self_nick} (`{session.self_wxid}`)",
            f"- **时间跨度**：{range_label} | **压缩模式**：`{options.compression}`（合并窗口 {options.merge_minutes} 分钟）{min_note}{media_note}",
            f"- **统计总览**：导出 **{len(index_rows)}** 个会话、**{total_raw_msgs:,}** 条原始消息 → "
            f"压缩为 **{total_blocks:,}** 个发言块（减少 **{block_ratio:.1f}%** 用户名重复），"
            f"保留 **{total_ts_emitted:,}** 个时间戳（减少 **{ts_ratio:.1f}%** 重复），"
            f"折叠连发媒体 **{total_collapsed_media:,}** 条，Markdown 大小 **{total_md_bytes / 1024 / 1024:.2f} MB**",
            "",
        ]
        if bundle_mode:
            idx_lines.extend([
                "| # | 会话名称 | 类型 | 消息数 | 发言块 | 导出附件 | 时间跨度 | MD 大小 | 文件 |",
                "|---:|---|---|---:|---:|---|---|---:|---|",
            ])
        else:
            idx_lines.extend([
                "| # | 会话名称 | 类型 | 消息数 | 发言块 | 时间跨度 | 大小 | 文件 |",
                "|---:|---|---|---:|---:|---|---:|---|",
            ])
        for i, r in enumerate(index_rows, 1):
            esc_title = r["title"].replace("|", "\\|")
            url_link = urllib.parse.quote(r["rel_link"], safe="/")
            if bundle_mode:
                att_str = _fmt_modality_summary(r["media_counts"])
                idx_lines.append(
                    f"| {i} | {esc_title} | {r['kind']} | {r['raw_messages']:,} | {r['blocks']:,} | "
                    f"{att_str} | {r['first_date']} ~ {r['last_date']} | {r['size_kb']:.1f} KB | [打开]({url_link}) |"
                )
            else:
                idx_lines.append(
                    f"| {i} | {esc_title} | {r['kind']} | {r['raw_messages']:,} | {r['blocks']:,} | "
                    f"{r['first_date']} ~ {r['last_date']} | {r['size_kb']:.1f} KB | [打开]({url_link}) |"
                )
        index_path = os.path.join(out_root, "INDEX.md")
        with open(index_path, "w", encoding="utf-8", newline="\n") as f:
            f.write("\n".join(idx_lines) + "\n")

    total_bytes_written = total_md_bytes + total_media_bytes
    media_stats = {
        m: {
            "count": tot_media_counts[m],
            "bytes": tot_media_bytes[m],
            "failed": tot_media_failed[m],
        }
        for m in SUPPORTED_MODALITIES
    }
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
        "md_bytes": total_md_bytes,
        "exported_voices": tot_media_counts["voice"],
        "voice_bytes": tot_media_bytes["voice"],
        "voice_failed": tot_media_failed["voice"],
        "voice_formats": sorted(used_voice_exts),
        "media_stats": media_stats,
        "total_media_files": total_media_files,
        "total_media_bytes": total_media_bytes,
        "total_bytes": total_bytes_written,
        "elapsed_sec": round(time.time() - t0, 2),
    }
