"""SQLCipher 4 逐页 HMAC-SHA512 校验与 WAL 精确合并单元测试。"""

import hashlib
import hmac as hmac_mod
import os
import sqlite3
import struct

from wechat_md_exporter.crypto import (
    HMAC_SZ,
    PAGE_SZ,
    RESERVE_SZ,
    derive_sqlcipher4_mac_key,
    verify_sqlcipher4_key,
    verify_sqlcipher4_page_hmac,
)
from wechat_md_exporter.wechat4 import WAL_HEADER_SZ, decrypt_db_with_wal


def _aes_cbc_encrypt_page(key: bytes, iv: bytes, plaintext: bytes) -> bytes:
    """使用 cryptography 或 Windows bcrypt 加密合成测试页。"""
    try:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

        enc = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
        return enc.update(plaintext) + enc.finalize()
    except ImportError:
        import ctypes
        import ctypes.wintypes as wt

        bcrypt = ctypes.WinDLL("bcrypt")
        h_alg = wt.HANDLE()
        bcrypt.BCryptOpenAlgorithmProvider(ctypes.byref(h_alg), "AES", None, 0)
        mode = "ChainingModeCBC\x00".encode("utf-16-le")
        bcrypt.BCryptSetProperty(h_alg, "ChainingMode", mode, len(mode), 0)
        h_key = wt.HANDLE()
        bcrypt.BCryptGenerateSymmetricKey(h_alg, ctypes.byref(h_key), None, 0, key, len(key), 0)
        iv_buf = ctypes.create_string_buffer(iv, len(iv))
        out_buf = ctypes.create_string_buffer(len(plaintext))
        out_len = ctypes.c_ulong(0)
        st = bcrypt.BCryptEncrypt(
            h_key, plaintext, len(plaintext), None, iv_buf, len(iv), out_buf, len(out_buf), ctypes.byref(out_len), 0
        )
        bcrypt.BCryptDestroyKey(h_key)
        bcrypt.BCryptCloseAlgorithmProvider(h_alg, 0)
        assert st == 0
        return out_buf.raw[: out_len.value]


def _encrypt_sqlcipher4_page(key: bytes, mac_key: bytes, salt: bytes, plain_page: bytes, pgno: int) -> bytes:
    assert len(plain_page) == PAGE_SZ
    iv = hashlib.sha256(salt + struct.pack("<I", pgno)).digest()[:16]
    if pgno == 1:
        ct = _aes_cbc_encrypt_page(key, iv, plain_page[16 : PAGE_SZ - RESERVE_SZ])
        body = salt + ct + iv
        hmac_data = ct + iv
    else:
        ct = _aes_cbc_encrypt_page(key, iv, plain_page[: PAGE_SZ - RESERVE_SZ])
        body = ct + iv
        hmac_data = ct + iv
    hm = hmac_mod.new(mac_key, hmac_data, hashlib.sha512)
    hm.update(struct.pack("<I", pgno))
    page = body + hm.digest()
    assert len(page) == PAGE_SZ
    return page


def _build_encrypted_sqlite(db_path: str, key: bytes, salt: bytes) -> bytes:
    plain_bytes = open(db_path, "rb").read()
    mac_key = derive_sqlcipher4_mac_key(key, salt)
    pages = len(plain_bytes) // PAGE_SZ
    out = bytearray()
    for pgno in range(1, pages + 1):
        p = plain_bytes[(pgno - 1) * PAGE_SZ : pgno * PAGE_SZ]
        out.extend(_encrypt_sqlcipher4_page(key, mac_key, salt, p, pgno))
    return bytes(out)


def test_per_page_hmac_and_wal_merge(tmp_path):
    key = bytes(range(32))
    salt = bytes(range(100, 116))
    mac_key = derive_sqlcipher4_mac_key(key, salt)

    # 1. 创建预留 80 字节页尾空间的 SQLite 数据库（与 SQLCipher 4 一致，带多页溢出 BLOB）
    base_plain = str(tmp_path / "base.sqlite")
    conn = sqlite3.connect(base_plain)
    conn.execute("PRAGMA page_size = 4096")
    conn.execute("CREATE TABLE _init(x INT)")
    conn.execute("DROP TABLE _init")
    conn.commit()
    conn.close()
    # 按 SQLite 文件格式将第 1 页偏移 20 字节设为 RESERVE_SZ(80)，并同步调整空根页 cell 起始偏移 (105..106)
    raw_init = bytearray(open(base_plain, "rb").read())
    raw_init[20] = RESERVE_SZ
    struct.pack_into(">H", raw_init, 105, PAGE_SZ - RESERVE_SZ)
    open(base_plain, "wb").write(raw_init)

    conn = sqlite3.connect(base_plain)
    conn.execute("CREATE TABLE items(id INTEGER PRIMARY KEY, val TEXT, payload BLOB)")
    conn.execute("INSERT INTO items VALUES (1, 'v1', ?)", (b"A" * 6000,))
    conn.commit()
    conn.close()

    # 2. 构造更新版本以生成差异页放入 WAL
    updated_plain = str(tmp_path / "updated.sqlite")
    open(updated_plain, "wb").write(open(base_plain, "rb").read())
    conn2 = sqlite3.connect(updated_plain)
    conn2.execute("INSERT INTO items VALUES (2, 'from_wal', ?)", (b"B" * 6000,))
    conn2.commit()
    conn2.close()

    enc_base = _build_encrypted_sqlite(base_plain, key, salt)
    enc_upd = _build_encrypted_sqlite(updated_plain, key, salt)

    # 验证第 1 页和第 2 页 HMAC 均通过，篡改任意字节或页号后失败
    p1 = enc_base[:PAGE_SZ]
    p2 = enc_base[PAGE_SZ : 2 * PAGE_SZ]
    assert verify_sqlcipher4_key(key, p1)
    assert verify_sqlcipher4_page_hmac(mac_key, p2, pgno=2)
    assert not verify_sqlcipher4_page_hmac(mac_key, p2, pgno=3)
    tampered = bytearray(p2)
    tampered[20] ^= 0xFF
    assert not verify_sqlcipher4_page_hmac(mac_key, bytes(tampered), pgno=2)

    # 3. 写入加密主库 + 加密 WAL（包含全部更新页 + 尾随旧 salt 脏帧）
    src_db = str(tmp_path / "enc.db")
    open(src_db, "wb").write(enc_base)

    upd_pages = len(enc_upd) // PAGE_SZ
    wsalt = b"\x11\x22\x33\x44\x55\x66\x77\x88"
    stale_salt = b"\x99\x88\x77\x66\x55\x44\x33\x22"
    wal_buf = bytearray(struct.pack(">IIIIIIII", 0x377F0682, 3007000, PAGE_SZ, 1, 0x11223344, 0x55667788, 0, 0))
    assert len(wal_buf) == WAL_HEADER_SZ
    for pgno in range(1, upd_pages + 1):
        commit_sz = upd_pages if pgno == upd_pages else 0
        wal_buf.extend(struct.pack(">II", pgno, commit_sz) + wsalt + b"\x00" * 8)
        wal_buf.extend(enc_upd[(pgno - 1) * PAGE_SZ : pgno * PAGE_SZ])
    # 尾随一帧不同 salt 的坏页（模拟上次 checkpoint 遗留的旧 WAL 帧），应在此处停止而不影响合并
    wal_buf.extend(struct.pack(">II", 1, upd_pages) + stale_salt + b"\x00" * 8)
    wal_buf.extend(b"\xff" * PAGE_SZ)
    open(src_db + "-wal", "wb").write(wal_buf)

    dst_db = str(tmp_path / "dec.sqlite")
    applied = decrypt_db_with_wal(src_db, dst_db, key)
    assert applied == upd_pages

    c = sqlite3.connect(dst_db)
    rows = c.execute("SELECT id, val, length(payload) FROM items ORDER BY id").fetchall()
    c.close()
    assert rows == [(1, "v1", 6000), (2, "from_wal", 6000)]
