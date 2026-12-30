"""多模态媒体解码（语音 SILK / 图片 V2·V1·XOR / 视频 / 文件）单元测试（纯合成数据，无隐私依赖）。"""

import hashlib
import io
import math
import os
import struct
import wave

import pysilk

from wechat_md_exporter.media import (
    DAT_V1_AES_KEY,
    DAT_V1_MAGIC,
    DAT_V2_MAGIC,
    MediaExportOptions,
    build_media_stem,
    decode_silk_to_wav,
    decrypt_wechat_dat,
    derive_v2_image_keys,
    derive_v2_image_keys_from_uin,
    detect_image_format,
    export_attachment_file,
    export_image_candidates,
    export_video_file,
    export_voice_blob,
    is_silk_decoder_available,
    is_valid_silk_blob,
)


def _aes128_ecb_encrypt(key: bytes, plaintext: bytes) -> bytes:
    """使用 cryptography 或 Windows CNG bcrypt 进行 AES-128-ECB 合成加密。"""
    try:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

        enc = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
        return enc.update(plaintext) + enc.finalize()
    except ImportError:
        import ctypes
        import ctypes.wintypes as wt

        bcrypt = ctypes.WinDLL("bcrypt")
        h_alg = wt.HANDLE()
        bcrypt.BCryptOpenAlgorithmProvider(ctypes.byref(h_alg), "AES", None, 0)
        mode = "ChainingModeECB\x00".encode("utf-16-le")
        bcrypt.BCryptSetProperty(h_alg, "ChainingMode", mode, len(mode), 0)
        h_key = wt.HANDLE()
        bcrypt.BCryptGenerateSymmetricKey(h_alg, ctypes.byref(h_key), None, 0, key, len(key), 0)
        out_buf = ctypes.create_string_buffer(len(plaintext))
        out_len = ctypes.c_ulong(0)
        st = bcrypt.BCryptEncrypt(
            h_key, plaintext, len(plaintext), None, None, 0, out_buf, len(out_buf), ctypes.byref(out_len), 0
        )
        bcrypt.BCryptDestroyKey(h_key)
        bcrypt.BCryptCloseAlgorithmProvider(h_alg, 0)
        assert st == 0
        return out_buf.raw[: out_len.value]


def _make_v_dat(magic: bytes, aes_key: bytes, xor_key: int, plain_img: bytes, aes_len: int = 1024, xor_cap: int = 2048) -> bytes:
    head = plain_img[:aes_len]
    rem = plain_img[aes_len:]
    pad_n = 16 - (len(head) % 16)
    aes_ct = _aes128_ecb_encrypt(aes_key, head + bytes([pad_n]) * pad_n)
    if len(rem) > xor_cap:
        mid = rem[: len(rem) - xor_cap]
        tail_plain = rem[len(rem) - xor_cap :]
    else:
        mid = b""
        tail_plain = rem
    tail_xor = bytes(b ^ xor_key for b in tail_plain)
    hdr = magic + struct.pack("<IIB", len(head), len(tail_xor), 1)
    return hdr + aes_ct + mid + tail_xor


def _make_synthetic_wechat_silk(duration_sec: float = 0.5, sample_rate: int = 24000) -> bytes:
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

    stem = build_media_stem(1776400000, 1234567890, 42)
    assert stem.endswith("_1234567890")

    voice_dir = str(tmp_path / "voice")
    fname, ext, nbytes = export_voice_blob(silk_blob, voice_dir, stem, preferred_format="wav")
    assert ext == "wav"
    assert fname == f"{stem}.wav"
    assert nbytes == len(wav_bytes)
    assert os.path.isfile(os.path.join(voice_dir, fname))


def test_image_v2_v1_xor_and_kvcomm_derivation(tmp_path):
    uin = 123456789
    wxid = "wxid_demo"
    aes_key, xor_key = derive_v2_image_keys_from_uin(uin, wxid)
    assert aes_key == hashlib.md5(f"{uin}{wxid}".encode()).hexdigest()[:16].encode("ascii")
    assert xor_key == (uin & 0xFF)

    # 1. 合成带明文中段的大号 JPEG（触发 AES + raw middle + XOR tail 三段式解密）
    fake_jpg = b"\xff\xd8\xff\xe0\x00\x10JFIF" + (b"M" * 4500) + b"\xff\xd9"
    v2_bytes = _make_v_dat(DAT_V2_MAGIC, aes_key, xor_key, fake_jpg, aes_len=1024, xor_cap=1024)
    dec_v2 = decrypt_wechat_dat(v2_bytes, aes_key=aes_key, xor_key=xor_key)
    assert dec_v2 == (fake_jpg, "jpg")

    # 即使不传 xor_key，也能从 JPG 尾标 FF D9 自动反推 XOR 密钥
    dec_v2_auto = decrypt_wechat_dat(v2_bytes, aes_key=aes_key, xor_key=None)
    assert dec_v2_auto == (fake_jpg, "jpg")

    # 2. 验证从模拟 %APPDATA%\Tencent\xwechat\net\kvcomm\key_<uin>_*.statistic 自动派生并校验密钥
    kv_dir = tmp_path / "appdata" / "Tencent" / "xwechat" / "net" / "kvcomm"
    kv_dir.mkdir(parents=True)
    (kv_dir / f"key_{uin}_4065600013_1_1798600000_1_3600_input.statistic").write_bytes(b"")
    v2_file = tmp_path / "sample.dat"
    v2_file.write_bytes(v2_bytes)
    derived = derive_v2_image_keys(wxid, sample_v2_dats=[str(v2_file)], appdata_dir=str(tmp_path / "appdata"))
    assert derived == (aes_key, xor_key)

    # 3. V1 固定密钥 PNG 解密
    fake_png = b"\x89PNG\r\n\x1a\n" + (b"P" * 1800) + b"IEND\xaeB`\x82"
    v1_bytes = _make_v_dat(DAT_V1_MAGIC, DAT_V1_AES_KEY, 0x33, fake_png, aes_len=1024, xor_cap=2048)
    assert decrypt_wechat_dat(v1_bytes, xor_key=0x33) == (fake_png, "png")

    # 4. 旧版单字节全文件 XOR 解密
    legacy_xor = bytes(b ^ 0x5A for b in fake_png)
    assert decrypt_wechat_dat(legacy_xor) == (fake_png, "png")

    # 5. WXGF 无法解码时自动回落至候选列表中的缩略图 _t.dat
    bad_wxgf = tmp_path / "mid.dat"
    bad_wxgf.write_bytes(b"wxgf\x00\x00not_valid_hevc_stream")
    thumb_dat = tmp_path / "mid_t.dat"
    thumb_dat.write_bytes(v2_bytes)
    res = export_image_candidates(
        [(str(bad_wxgf), False), (str(thumb_dat), True)],
        str(tmp_path / "image"),
        "20260417_100000_1",
        aes_key=aes_key,
        xor_key=xor_key,
    )
    assert res is not None
    fname, ext, nbytes, is_thumb = res
    assert fname == "20260417_100000_1.jpg" and ext == "jpg" and is_thumb is True
    assert nbytes == len(fake_jpg)
    assert detect_image_format(b"RIFF1234WEBPxxxx") == "webp"


def test_video_and_attachment_file_export(tmp_path):
    # 视频与封面导出
    src_mp4 = tmp_path / "src.mp4"
    src_mp4.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"V" * 200)
    src_thumb = tmp_path / "src_thumb.jpg"
    src_thumb.write_bytes(b"\xff\xd8\xff\xe0thumb\xff\xd9")

    vdir = str(tmp_path / "video")
    vf, vext, vsz = export_video_file(str(src_mp4), vdir, "20260417_100000_9", is_thumb=False)
    assert vf == "20260417_100000_9.mp4" and vext == "mp4" and vsz == src_mp4.stat().st_size

    tf, text, _ = export_video_file(str(src_thumb), vdir, "20260417_100001_10", is_thumb=True)
    assert tf == "20260417_100001_10_thumb.jpg" and text == "jpg"

    # 文件附件导出：重名防碰撞 + 体积上限过滤
    src_pdf = tmp_path / "doc.pdf"
    src_pdf.write_bytes(b"%PDF-1.7\n" + b"X" * 1024)
    fdir = str(tmp_path / "file")
    used = set()
    r1 = export_attachment_file(str(src_pdf), fdir, "季度报告.pdf", used, max_bytes=10_000)
    r2 = export_attachment_file(str(src_pdf), fdir, "季度报告.pdf", used, max_bytes=10_000)
    r_skip = export_attachment_file(str(src_pdf), fdir, "超大.pdf", used, max_bytes=100)
    assert r1 == ("季度报告.pdf", src_pdf.stat().st_size)
    assert r2 == ("季度报告_2.pdf", src_pdf.stat().st_size)
    assert r_skip is None


def test_media_options_defaults():
    opts = MediaExportOptions()
    assert not opts.any_enabled
    assert opts.enabled_modalities == ()
    assert opts.normalized_voice_format() == "wav"
    assert opts.max_file_bytes() == 100 * 1024 * 1024

    opts2 = MediaExportOptions(voice=True, voice_format="MP3", image=True, video=True, file=True, max_file_mb=0)
    assert opts2.any_enabled
    assert opts2.enabled_modalities == ("voice", "image", "video", "file")
    assert opts2.max_file_bytes() == 0
