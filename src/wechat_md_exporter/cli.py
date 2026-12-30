"""命令行与图形界面统一入口。

用法：
  wechat-md-exporter                        # 默认启动离线本地 Web UI
  wechat-md-exporter gui [--port 8765]      # 启动 Web UI（可指定端口/不自动打开浏览器）
  wechat-md-exporter list [--scope private] # 列出本机微信 4.x 会话、消息数与时间跨度
  wechat-md-exporter export [options]       # 按指定会话与时间跨度导出（可选导出语音/图片/视频/文件）
"""

from __future__ import annotations

import argparse
import sys
from typing import List, Optional

from . import __app_name__, __version__
from .exporter import ExportOptions, export_chats, filter_chats
from .media import MODALITY_LABELS_ZH, SUPPORTED_MODALITIES, MediaExportOptions
from .server import start_web_server
from .wechat4 import WeChatDataSession


def _cmd_gui(args: argparse.Namespace) -> int:
    start_web_server(
        host="127.0.0.1",
        port=args.port,
        open_browser=not args.no_browser,
        db_dir=args.db_dir,
        out_dir=args.out_dir,
    )
    return 0


def _cmd_list(args: argparse.Namespace) -> int:
    with WeChatDataSession(db_dir=args.db_dir) as sess:
        kws = [k.strip() for k in args.search.split(",") if k.strip()] if args.search else None
        chats = filter_chats(
            list(sess.chats.values()),
            scope=args.scope,
            include_filehelper=True,
            keywords=kws,
        )
        if args.limit and args.limit > 0:
            chats = chats[: args.limit]
        meta_parts = []
        if sess.voice_db_ready:
            meta_parts.append(f"语音 {sess.voice_count:,}")
        if sess.image_key_ready:
            meta_parts.append("图片 V2 密钥就绪")
        if sess.indexed_file_count:
            meta_parts.append(f"文件索引 {sess.indexed_file_count:,}")
        extra = f" | {' · '.join(meta_parts)}" if meta_parts else ""
        print(f"账号: {sess.self_nick} ({sess.self_wxid}) | 匹配会话: {len(chats)} 个{extra}\n")
        print(f"{'#':>4}  {'类型':<6}  {'消息数':>8}  {'时间跨度':<23}  {'会话名称'}  (username)")
        print("-" * 88)
        cat_zh = {"private": "私聊", "group": "群聊", "openim": "企微", "system": "系统"}
        for i, c in enumerate(chats, 1):
            span = f"{c.first_date} ~ {c.last_date}" if c.first_date else "-"
            print(
                f"{i:>4}  {cat_zh.get(c.category, c.category):<6}  "
                f"{c.message_count:>8,}  {span:<23}  {c.display_name}  ({c.username})"
            )
    return 0


def _cmd_export(args: argparse.Namespace) -> int:
    kws = [k.strip() for k in args.contacts.split(",") if k.strip()] if args.contacts else None
    wxids = [w.strip() for w in args.wxids.split(",") if w.strip()] if args.wxids else None

    with WeChatDataSession(db_dir=args.db_dir) as sess:
        targets = filter_chats(
            list(sess.chats.values()),
            scope=args.scope,
            include_filehelper=args.include_filehelper,
            keywords=kws,
            wxids=wxids,
        )
        if not targets:
            print("未找到符合条件的会话。", file=sys.stderr)
            return 1

        export_all = bool(args.export_all_media)
        media_opts = MediaExportOptions(
            voice=export_all or bool(args.export_voice),
            voice_format=args.voice_format,
            image=export_all or bool(args.export_image),
            image_prefer_hd=not bool(args.image_thumb_only),
            video=export_all or bool(args.export_video),
            file=export_all or bool(args.export_file),
            max_file_mb=float(args.max_file_mb),
        )

        preset = args.recent or "all"
        opts = ExportOptions(
            out_dir=args.out_dir,
            compression=args.compression,
            merge_minutes=args.merge_minutes,
            preset=preset,
            since=args.since,
            until=args.until,
            min_kb=args.min_kb,
            generate_index=not args.no_index,
            merge_single_file=args.merge_single,
            media=media_opts,
        )

        def _prog(done: int, total: int, name: str) -> None:
            print(f"  [{done}/{total}] {name}", end="\r", flush=True)

        res = export_chats(sess, [c.username for c in targets], opts, progress_cb=_prog)
        print(" " * 60, end="\r")
        print(f"导出完成！耗时 {res['elapsed_sec']}s")
        print(f"  时间跨度      : {res['range_label']}")
        print(f"  导出会话数    : {res['exported_chats']} (空跳过 {res['skipped_empty']}, 小文件跳过 {res['skipped_small']})")
        print(f"  原始消息数    : {res['raw_messages']:,}")
        print(f"  压缩发言块    : {res['blocks']:,} (用户名重复 -{res['username_reduction_pct']}%)")
        print(f"  保留时间戳    : {res['timestamps_emitted']:,} (时间戳重复 -{res['timestamp_reduction_pct']}%)")
        if media_opts.any_enabled:
            mstats = res.get("media_stats", {})
            for m in SUPPORTED_MODALITIES:
                if getattr(media_opts, m, False):
                    ms = mstats.get(m, {})
                    cnt = ms.get("count", 0)
                    mb = ms.get("bytes", 0) / 1024 / 1024
                    fail = ms.get("failed", 0)
                    extra = ""
                    if m == "voice" and res.get("voice_formats"):
                        extra = f", 格式 {'/'.join(f.upper() for f in res['voice_formats'])}"
                    if fail:
                        extra += f", 失败 {fail}"
                    print(f"  导出{MODALITY_LABELS_ZH[m]:<6}  : {cnt:,} 项 ({mb:.2f} MB{extra})")
        print(f"  总输出大小    : {res['total_bytes'] / 1024 / 1024:.2f} MB")
        print(f"  输出目录      : {res['out_dir']}")
        if res["index_path"]:
            print(f"  索引文件      : {res['index_path']}")
        if res["merged_file_path"]:
            print(f"  合并文件      : {res['merged_file_path']}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="WeChatMDExporter",
        description=f"{__app_name__} v{__version__} — 电脑版微信 4.x 聊天记录与全模态（语音/图片/视频/文件）导出工具（无参数默认启动图形界面）",
    )
    parser.add_argument("-V", "--version", action="version", version=f"%(prog)s {__version__}")

    sub = parser.add_subparsers(dest="command")

    # gui
    p_gui = sub.add_parser("gui", help="启动本地离线 Web 图形界面（默认行为）")
    p_gui.add_argument("--port", type=int, default=0, help="监听端口（默认自动分配空闲端口）")
    p_gui.add_argument("--no-browser", action="store_true", help="仅启动服务，不自动打开浏览器")
    p_gui.add_argument("--db-dir", default=None, help="手动指定微信 db_storage 目录")
    p_gui.add_argument("--out-dir", default=None, help="默认导出目录")
    p_gui.set_defaults(func=_cmd_gui)

    # list
    p_list = sub.add_parser("list", help="列出本机微信 4.x 会话列表、消息数与时间跨度")
    p_list.add_argument("--db-dir", default=None, help="手动指定 db_storage 目录")
    p_list.add_argument("--scope", choices=("all", "private", "group"), default="all", help="筛选会话类型")
    p_list.add_argument("--search", default=None, help="按名称/备注/wxid 关键词过滤（逗号分隔）")
    p_list.add_argument("--limit", type=int, default=50, help="最多显示条数（默认 50，0 为全部）")
    p_list.set_defaults(func=_cmd_list)

    # export
    p_exp = sub.add_parser("export", help="按指定会话与时间跨度导出为压缩 Markdown（可选导出语音/图片/视频/文件）")
    p_exp.add_argument("--db-dir", default=None, help="手动指定 db_storage 目录")
    p_exp.add_argument("--out-dir", default="./wechat_exports", help="输出目录（默认 ./wechat_exports）")
    p_exp.add_argument("--scope", choices=("private", "group", "all"), default="private", help="默认导出范围")
    p_exp.add_argument("--include-filehelper", action="store_true", help="private 模式下包含文件传输助手")
    p_exp.add_argument("--contacts", default=None, help="按名称/备注关键词指定会话（逗号分隔）")
    p_exp.add_argument("--wxids", default=None, help="按精确 wxid / 群号指定会话（逗号分隔）")
    p_exp.add_argument("--recent", default=None, help="快捷时间跨度，如 7d / 30d / 180d / year / 6m / 1y")
    p_exp.add_argument("--since", default=None, help="起始日期 YYYY-MM-DD（含）")
    p_exp.add_argument("--until", default=None, help="截止日期 YYYY-MM-DD（含）")
    p_exp.add_argument("--compression", choices=("compact", "extreme", "light"), default="compact", help="压缩模式")
    p_exp.add_argument("--merge-minutes", type=int, default=5, help="同人连续发言合并窗口（分钟）")
    p_exp.add_argument("--min-kb", type=float, default=0.0, help="跳过小于指定 KB 的 Markdown 文件")
    p_exp.add_argument("--no-index", action="store_true", help="不生成 INDEX.md")
    p_exp.add_argument("--merge-single", action="store_true", help="将所选会话合并导出为单个 .md 文件")
    # 多模态附件开关
    p_exp.add_argument("--export-all-media", action="store_true", help="一键开启语音、图片、视频、文件全模态导出")
    p_exp.add_argument("--export-voice", action="store_true", help="解码并导出语音消息到 voice/ 子目录")
    p_exp.add_argument(
        "--voice-format",
        choices=("wav", "mp3"),
        default="wav",
        help="语音导出音频格式（默认 wav；选择 mp3 需系统已安装 ffmpeg，否则自动回落 wav）",
    )
    p_exp.add_argument("--export-image", action="store_true", help="解密并导出图片到 image/ 子目录（支持 V2/V1/XOR/WXGF）")
    p_exp.add_argument("--image-thumb-only", action="store_true", help="图片导出优先使用缩略图以减小输出体积")
    p_exp.add_argument("--export-video", action="store_true", help="导出本地已下载的视频（未下载时导出封面）到 video/ 子目录")
    p_exp.add_argument("--export-file", action="store_true", help="导出本地已下载的文件附件到 file/ 子目录")
    p_exp.add_argument("--max-file-mb", type=float, default=100.0, help="单文件附件导出体积上限（MB，默认 100，0 为不限）")
    p_exp.set_defaults(func=_cmd_export)

    return parser


def _ensure_utf8_stdio() -> None:
    """在英文版 Windows（cp1252）或重定向管道下避免中文输出触发 UnicodeEncodeError。"""
    for stream in (sys.stdout, sys.stderr):
        if stream is not None and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def main(argv: Optional[List[str]] = None) -> int:
    _ensure_utf8_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.command:
        return _cmd_gui(argparse.Namespace(port=0, no_browser=False, db_dir=None, out_dir=None))
    try:
        return int(args.func(args))
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
