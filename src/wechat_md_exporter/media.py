"""多模态媒体解码与导出管理模块。

架构设计：
  所有特殊消息模态（语音、图片、视频、文件）均通过统一的开关与模态子目录导出，
  位于会话 `.md` 同级（或合并导出文件的同级）目录中：
    - voice/  （v2.0.0 已实现：微信 4.x SILK v3 -> WAV / MP3 解码）
    - image/  （规划中：见 docs/MULTIMODAL_ROADMAP.md）
    - video/  （规划中：见 docs/MULTIMODAL_ROADMAP.md）
    - file/   （规划中：见 docs/MULTIMODAL_ROADMAP.md）
"""

from __future__ import annotations

import datetime
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from typing import Optional, Tuple

try:
    import pysilk
    _HAS_PYSILK = True
except ImportError:
    pysilk = None  # type: ignore[assignment]
    _HAS_PYSILK = False

SILK_MAGIC_WECHAT = b"\x02#!SILK_V3"
SILK_MAGIC_STD = b"#!SILK_V3"

MODALITY_SUBDIRS = {
    "voice": "voice",
    "image": "image",
    "video": "video",
    "file": "file",
}

SUPPORTED_MODALITIES = ("voice",)
PLANNED_MODALITIES = ("image", "video", "file")


@dataclass
class MediaExportOptions:
    """多模态附件导出开关配置（后续扩展 image/video/file 均在此集中管理）。"""

    voice: bool = False
    voice_format: str = "wav"  # wav | mp3（mp3 需系统 ffmpeg，不可用时自动回落 wav）
    voice_sample_rate: int = 24000

    @property
    def any_enabled(self) -> bool:
        return bool(self.voice)

    def normalized_voice_format(self) -> str:
        fmt = (self.voice_format or "wav").strip().lower()
        return "mp3" if fmt == "mp3" else "wav"


def is_silk_decoder_available() -> bool:
    return _HAS_PYSILK


def is_ffmpeg_available() -> bool:
    return bool(shutil.which("ffmpeg"))


def is_valid_silk_blob(data: bytes) -> bool:
    if not data or len(data) < 12:
        return False
    return data.startswith(SILK_MAGIC_WECHAT) or data.startswith(SILK_MAGIC_STD)


def decode_silk_to_wav(silk_data: bytes, sample_rate: int = 24000) -> bytes:
    """将微信 SILK v3 原始字节流解码为标准 16-bit 单声道 RIFF/WAVE 字节。"""
    if not _HAS_PYSILK:
        raise RuntimeError("未安装 SILK 解码库 pysilk-mod，请运行 `pip install pysilk-mod`。")
    if not is_valid_silk_blob(silk_data):
        raise ValueError("不是有效的微信 SILK v3 音频数据（缺少 #!SILK_V3 头）。")
    wav_bytes = pysilk.decode(silk_data, to_wav=True, sample_rate=sample_rate)
    if not wav_bytes or not wav_bytes.startswith(b"RIFF"):
        raise RuntimeError("SILK 解码未产生有效的 WAV 音频数据。")
    return wav_bytes


def transcode_wav_to_mp3(wav_bytes: bytes, bitrate: str = "32k") -> Optional[bytes]:
    """若系统已安装 ffmpeg，将 WAV 字节经管道转码为紧凑 MP3，失败或缺失返回 None。"""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return None
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
    try:
        proc = subprocess.run(
            [
                ffmpeg,
                "-hide_banner",
                "-loglevel",
                "error",
                "-f",
                "wav",
                "-i",
                "pipe:0",
                "-ac",
                "1",
                "-b:a",
                bitrate,
                "-f",
                "mp3",
                "pipe:1",
            ],
            input=wav_bytes,
            capture_output=True,
            timeout=30,
            creationflags=flags,
        )
        if proc.returncode == 0 and proc.stdout:
            return proc.stdout
    except (OSError, subprocess.SubprocessError):
        pass
    return None


def build_voice_stem(
    create_time: int, server_id: int, local_id: int, prefix: str = ""
) -> str:
    """生成按时间排序且不碰撞的纯 ASCII 语音文件名主干（兼容全平台 Markdown 链接）。"""
    try:
        dt_part = datetime.datetime.fromtimestamp(create_time).strftime("%Y%m%d_%H%M%S") if create_time > 0 else "00000000_000000"
    except (OSError, OverflowError, ValueError):
        dt_part = "00000000_000000"
    uid = str(server_id) if server_id else f"loc{local_id}"
    if prefix:
        return f"{prefix}_{dt_part}_{uid}"
    return f"{dt_part}_{uid}"


def export_voice_blob(
    silk_data: bytes,
    voice_dir: str,
    stem: str,
    preferred_format: str = "wav",
    sample_rate: int = 24000,
) -> Tuple[str, str, int]:
    """将单条 SILK 语音解码并写入目标目录，返回 (文件名, 实际格式后缀, 写入字节数)。"""
    wav_bytes = decode_silk_to_wav(silk_data, sample_rate=sample_rate)
    out_bytes = wav_bytes
    ext = "wav"

    if (preferred_format or "wav").strip().lower() == "mp3":
        mp3_bytes = transcode_wav_to_mp3(wav_bytes)
        if mp3_bytes:
            out_bytes = mp3_bytes
            ext = "mp3"

    os.makedirs(voice_dir, exist_ok=True)
    filename = f"{stem}.{ext}"
    out_path = os.path.join(voice_dir, filename)
    with open(out_path, "wb") as f:
        f.write(out_bytes)
    return filename, ext, len(out_bytes)
