"""多模态语音 SILK v3 解码与文件导出单元测试（无隐私依赖，纯合成音频）。"""

import io
import math
import os
import struct
import wave

import pysilk

from wechat_md_exporter.media import (
    MediaExportOptions,
    build_voice_stem,
    decode_silk_to_wav,
    export_voice_blob,
    is_silk_decoder_available,
    is_valid_silk_blob,
)


def _make_synthetic_wechat_silk(duration_sec: float = 0.6, sample_rate: int = 24000) -> bytes:
    """合成标准微信格式 SILK v3 音频（含 0x02 前缀 + #!SILK_V3 魔数）。"""
    n_samples = int(duration_sec * sample_rate)
    pcm = bytearray()
    for i in range(n_samples):
        val = int(12000 * math.sin(2.0 * math.pi * 440.0 * i / sample_rate))
        pcm.extend(struct.pack("<h", val))
    return pysilk.encode(bytes(pcm), sample_rate=sample_rate)


def test_silk_roundtrip_decode_to_wav(tmp_path):
    assert is_silk_decoder_available()
    silk_blob = _make_synthetic_wechat_silk(duration_sec=0.5)
    assert is_valid_silk_blob(silk_blob)
    assert not is_valid_silk_blob(b"not_a_silk_file")

    wav_bytes = decode_silk_to_wav(silk_blob, sample_rate=24000)
    with wave.open(io.BytesIO(wav_bytes), "rb") as w:
        assert w.getnchannels() == 1
        assert w.getsampwidth() == 2
        assert w.getframerate() == 24000
        assert w.getnframes() > 8000

    stem = build_voice_stem(1776400000, 1234567890, 42)
    assert stem.endswith("_1234567890")

    voice_dir = str(tmp_path / "voice")
    fname, ext, nbytes = export_voice_blob(silk_blob, voice_dir, stem, preferred_format="wav")
    assert ext == "wav"
    assert fname == f"{stem}.wav"
    assert nbytes == len(wav_bytes)
    assert os.path.isfile(os.path.join(voice_dir, fname))


def test_media_options_defaults():
    opts = MediaExportOptions()
    assert not opts.any_enabled
    assert opts.normalized_voice_format() == "wav"

    opts2 = MediaExportOptions(voice=True, voice_format="MP3")
    assert opts2.any_enabled
    assert opts2.normalized_voice_format() == "mp3"
