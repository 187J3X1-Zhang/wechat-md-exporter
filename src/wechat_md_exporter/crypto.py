"""高性能本地 AES（CBC/ECB）与 SQLCipher 4 页面加解密/完整性校验模块。

优先使用 cryptography（若已安装）；在纯标准库或精简打包环境下，自动使用
Windows 系统自带 CNG（bcrypt.dll）并复用算法/密钥句柄实现硬件 AES-NI 加速，
无需额外 OpenSSL 动态库依赖。
"""

from __future__ import annotations

import ctypes
import hashlib
import hmac as hmac_mod
import struct
import sys
from typing import Optional

PAGE_SZ = 4096
RESERVE_SZ = 80  # IV(16) + HMAC-SHA512(64)
HMAC_SZ = 64

try:
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    _HAS_CRYPTOGRAPHY = True
except ImportError:
    _HAS_CRYPTOGRAPHY = False

if sys.platform == "win32":
    import ctypes.wintypes as wt

    _bcrypt = ctypes.WinDLL("bcrypt")
    _bcrypt.BCryptOpenAlgorithmProvider.argtypes = [
        ctypes.POINTER(wt.HANDLE), ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_ulong,
    ]
    _bcrypt.BCryptOpenAlgorithmProvider.restype = ctypes.c_long
    _bcrypt.BCryptSetProperty.argtypes = [
        wt.HANDLE, ctypes.c_wchar_p, ctypes.c_char_p, ctypes.c_ulong, ctypes.c_ulong,
    ]
    _bcrypt.BCryptSetProperty.restype = ctypes.c_long
    _bcrypt.BCryptGenerateSymmetricKey.argtypes = [
        wt.HANDLE, ctypes.POINTER(wt.HANDLE), ctypes.c_char_p, ctypes.c_ulong,
        ctypes.c_char_p, ctypes.c_ulong, ctypes.c_ulong,
    ]
    _bcrypt.BCryptGenerateSymmetricKey.restype = ctypes.c_long
    _bcrypt.BCryptDecrypt.argtypes = [
        wt.HANDLE, ctypes.c_char_p, ctypes.c_ulong, ctypes.c_void_p,
        ctypes.c_char_p, ctypes.c_ulong, ctypes.c_char_p, ctypes.c_ulong,
        ctypes.POINTER(ctypes.c_ulong), ctypes.c_ulong,
    ]
    _bcrypt.BCryptDecrypt.restype = ctypes.c_long
    _bcrypt.BCryptDestroyKey.argtypes = [wt.HANDLE]
    _bcrypt.BCryptCloseAlgorithmProvider.argtypes = [wt.HANDLE, ctypes.c_ulong]


class _BaseAESDecryptor:
    """Windows CNG / cryptography 双后端 AES 解密基类。"""

    def __init__(self, key: bytes, expected_len: int, cng_mode: str) -> None:
        if len(key) != expected_len:
            raise ValueError(f"AES key must be {expected_len} bytes, got {len(key)}")
        self._key = key
        self._cng_mode = cng_mode
        self._h_alg = None
        self._h_key = None
        self._use_crypto = _HAS_CRYPTOGRAPHY

    def __enter__(self):
        if not self._use_crypto:
            if sys.platform != "win32":
                raise RuntimeError("需要安装 cryptography 库（非 Windows 平台无 bcrypt.dll）")
            h_alg = wt.HANDLE()
            st = _bcrypt.BCryptOpenAlgorithmProvider(ctypes.byref(h_alg), "AES", None, 0)
            if st != 0:
                raise RuntimeError(f"BCryptOpenAlgorithmProvider failed: {st:#x}")
            mode = (self._cng_mode + "\x00").encode("utf-16-le")
            st = _bcrypt.BCryptSetProperty(h_alg, "ChainingMode", mode, len(mode), 0)
            if st != 0:
                _bcrypt.BCryptCloseAlgorithmProvider(h_alg, 0)
                raise RuntimeError(f"BCryptSetProperty failed: {st:#x}")
            h_key = wt.HANDLE()
            st = _bcrypt.BCryptGenerateSymmetricKey(
                h_alg, ctypes.byref(h_key), None, 0, self._key, len(self._key), 0
            )
            if st != 0:
                _bcrypt.BCryptCloseAlgorithmProvider(h_alg, 0)
                raise RuntimeError(f"BCryptGenerateSymmetricKey failed: {st:#x}")
            self._h_alg = h_alg
            self._h_key = h_key
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if self._h_key is not None:
            _bcrypt.BCryptDestroyKey(self._h_key)
            self._h_key = None
        if self._h_alg is not None:
            _bcrypt.BCryptCloseAlgorithmProvider(self._h_alg, 0)
            self._h_alg = None


class AES256CBCDecryptor(_BaseAESDecryptor):
    """可复用句柄的 AES-256-CBC 无填充解密器（用于 SQLCipher 4 数据页）。"""

    def __init__(self, key: bytes) -> None:
        super().__init__(key, 32, "ChainingModeCBC")

    def decrypt(self, iv: bytes, data: bytes) -> bytes:
        if self._use_crypto:
            dec = Cipher(algorithms.AES(self._key), modes.CBC(iv)).decryptor()
            return dec.update(data) + dec.finalize()
        iv_buf = ctypes.create_string_buffer(iv, len(iv))
        out_buf = ctypes.create_string_buffer(len(data))
        out_len = ctypes.c_ulong(0)
        st = _bcrypt.BCryptDecrypt(
            self._h_key, data, len(data), None,
            iv_buf, len(iv),
            out_buf, len(out_buf), ctypes.byref(out_len), 0,
        )
        if st != 0:
            raise RuntimeError(f"BCryptDecrypt failed: {st:#x}")
        return out_buf.raw[:out_len.value]


class AES128ECBDecryptor(_BaseAESDecryptor):
    """可复用句柄的 AES-128-ECB 无填充解密器（用于微信 4.x V1/V2 图片 .dat）。"""

    def __init__(self, key: bytes) -> None:
        super().__init__(key, 16, "ChainingModeECB")

    def decrypt(self, data: bytes) -> bytes:
        if not data:
            return b""
        if len(data) % 16 != 0:
            raise ValueError(f"AES-ECB ciphertext length must be multiple of 16, got {len(data)}")
        if self._use_crypto:
            dec = Cipher(algorithms.AES(self._key), modes.ECB()).decryptor()
            return dec.update(data) + dec.finalize()
        out_buf = ctypes.create_string_buffer(len(data))
        out_len = ctypes.c_ulong(0)
        st = _bcrypt.BCryptDecrypt(
            self._h_key, data, len(data), None,
            None, 0,
            out_buf, len(out_buf), ctypes.byref(out_len), 0,
        )
        if st != 0:
            raise RuntimeError(f"BCryptDecrypt ECB failed: {st:#x}")
        return out_buf.raw[:out_len.value]


def derive_sqlcipher4_mac_key(enc_key: bytes, salt: bytes) -> bytes:
    """从 SQLCipher 4 原始 32 字节密钥与 16 字节 salt 派生 HMAC-SHA512 校验密钥。"""
    if len(enc_key) != 32:
        raise ValueError(f"enc_key must be 32 bytes, got {len(enc_key)}")
    if len(salt) != 16:
        raise ValueError(f"salt must be 16 bytes, got {len(salt)}")
    mac_salt = bytes(b ^ 0x3A for b in salt)
    return hashlib.pbkdf2_hmac("sha512", enc_key, mac_salt, 2, dklen=32)


def verify_sqlcipher4_page_hmac(mac_key: bytes, page: bytes, pgno: int) -> bool:
    """使用 SQLCipher 4 逐页 HMAC-SHA512 精确验证任意数据页（含溢出页/指针映射页）的完整性。"""
    if len(page) != PAGE_SZ or pgno < 1:
        return False
    start = 16 if pgno == 1 else 0
    hmac_data = page[start : PAGE_SZ - HMAC_SZ]
    stored_hmac = page[PAGE_SZ - HMAC_SZ : PAGE_SZ]
    hm = hmac_mod.new(mac_key, hmac_data, hashlib.sha512)
    hm.update(struct.pack("<I", pgno))
    return hmac_mod.compare_digest(hm.digest(), stored_hmac)


def verify_sqlcipher4_key(
    enc_key: bytes, page1: bytes, salt: Optional[bytes] = None
) -> bool:
    """用数据库第 1 页的 HMAC-SHA512 强校验 SQLCipher 4 密钥是否正确。"""
    if len(page1) < PAGE_SZ:
        return False
    if len(enc_key) == 48 and salt is None:
        enc_key, salt = enc_key[:32], enc_key[32:]
    if len(enc_key) != 32:
        return False
    if salt is None:
        salt = page1[:16]
    elif len(salt) != 16:
        return False
    mac_key = derive_sqlcipher4_mac_key(enc_key, salt)
    return verify_sqlcipher4_page_hmac(mac_key, page1[:PAGE_SZ], pgno=1)


def decrypt_sqlcipher4_page(
    dec: AES256CBCDecryptor, page: bytes, pgno: int, plaintext_header: bool = False
) -> bytes:
    """解密单个 SQLCipher 4 数据页（4096B）。"""
    iv = page[PAGE_SZ - RESERVE_SZ : PAGE_SZ - RESERVE_SZ + 16]
    if pgno == 1:
        encrypted = page[16 : PAGE_SZ - RESERVE_SZ]
        header = page[:16] if plaintext_header else b"SQLite format 3\x00"
        return header + dec.decrypt(iv, encrypted) + b"\x00" * RESERVE_SZ
    encrypted = page[: PAGE_SZ - RESERVE_SZ]
    return dec.decrypt(iv, encrypted) + b"\x00" * RESERVE_SZ
