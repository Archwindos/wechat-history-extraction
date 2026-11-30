"""Read user-supplied database keys and authenticate local database snapshots.

SQLCipher v4 page handling is adapted from the MIT-licensed wechat-decrypt
scripts/windows/decrypt_all.py. See vendor/wechat-decrypt/LICENSE.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import struct
import tempfile

from Crypto.Cipher import AES

from wal_snapshot import read_snapshot


SQLITE_HEADER = b"SQLite format 3\x00"
PAGE_SIZE, RESERVE, SALT_SIZE = 4096, 80, 16
KEY_FILE_LIMIT = 64 * 1024


def _hex(value, length):
    return isinstance(value, str) and len(value) == length and re.fullmatch(r"[0-9a-fA-F]+", value)


def normalize_key(payload):
    if not isinstance(payload, dict) or not _hex(payload.get("raw_key"), 64):
        raise ValueError("密钥文件应包含 64 位十六进制的 raw_key。")
    mode = payload.get("key_mode", "raw")
    if mode not in ("raw", "derived"):
        raise ValueError("密钥文件中的 key_mode 应为 raw 或 derived。")
    media = payload.get("media", {})
    if not isinstance(media, dict):
        raise ValueError("密钥文件中的 media 应为 JSON 对象。")
    image_key, image_xor = media.get("image_aes_hex"), media.get("image_xor")
    emoticon_key = media.get("emoticon_aes_hex")
    if "image_aes_hex" in media or "image_xor" in media:
        if not _hex(image_key, 32) or type(image_xor) is not int or not 0 <= image_xor <= 255:
            raise ValueError("图片密钥需要 32 位十六进制的 image_aes_hex 和 0 至 255 的整数 image_xor。")
    if "emoticon_aes_hex" in media and not _hex(emoticon_key, 32):
        raise ValueError("表情密钥需要 32 位十六进制的 emoticon_aes_hex。")
    normalized = {"raw_key": payload["raw_key"].lower(), "key_mode": mode, "media": {}}
    if image_key:
        normalized["media"].update(image_aes_hex=image_key.lower(), image_xor=image_xor)
    if emoticon_key:
        normalized["media"]["emoticon_aes_hex"] = emoticon_key.lower()
    return normalized


def load_key_file(path):
    try:
        file = Path(path)
        if not file.is_file():
            raise FileNotFoundError()
        with file.open("rb") as stream:
            content = stream.read(KEY_FILE_LIMIT + 1)
        if len(content) > KEY_FILE_LIMIT:
            raise ValueError("密钥文件超过 64 KB，请核对所选文件。")
        text = content.decode("utf-8-sig").strip()
    except (OSError, UnicodeError):
        raise ValueError("无法打开所选密钥文件，请选择 UTF-8 JSON 或旧版纯文本密钥文件。") from None
    if _hex(text, 64):
        return normalize_key({"raw_key": text})
    try:
        payload = json.loads(text)
    except (ValueError, RecursionError):
        raise ValueError("无法解析所选密钥文件，请选择 JSON 或旧版纯文本密钥文件。") from None
    return normalize_key(payload)


def write_json_atomic(path, payload):
    fd, name = tempfile.mkstemp(prefix=".settings-", suffix=".tmp", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def snapshot_database(source, destination, profile):
    """Copy an explicitly selected database, verifying every encrypted page."""
    try:
        data = read_snapshot(str(source))
    except ValueError:
        raise RuntimeError("数据库或提交日志正在变化，或其格式无法读取。请稍后重试或选择稳定的备份。") from None
    if data.startswith(SQLITE_HEADER):
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(data)
        return False
    if profile is None:
        raise ValueError("所选账号的数据库已加密，请为该目录和账号导入密钥文件。")
    if len(data) < PAGE_SIZE or len(data) % PAGE_SIZE:
        raise ValueError("加密数据库格式不受支持，或文件尚未写完。")
    material = bytes.fromhex(profile["raw_key"])
    salt = data[:SALT_SIZE]
    key = (material if profile["key_mode"] == "derived"
           else hashlib.pbkdf2_hmac("sha512", material, salt, 256000, 32))
    mac_salt = bytes(value ^ 0x3A for value in salt)
    mac_key = hashlib.pbkdf2_hmac("sha512", key, mac_salt, 2, 32)
    encrypted_end = PAGE_SIZE - RESERVE
    destination.parent.mkdir(parents=True, exist_ok=True)
    # The destination belongs to a new, unpublished snapshot discarded on failure.
    with destination.open("xb") as stream:
        stream.write(SQLITE_HEADER)
        for number, start in enumerate(range(0, len(data), PAGE_SIZE), 1):
            page = data[start:start + PAGE_SIZE]
            offset = SALT_SIZE if number == 1 else 0
            authenticated = page[offset:PAGE_SIZE - 64] + struct.pack("<I", number)
            expected = hmac.new(mac_key, authenticated, hashlib.sha512).digest()
            if not hmac.compare_digest(expected, page[-64:]):
                raise ValueError("密钥和数据库不匹配，或数据库没有通过完整性校验。")
            iv = page[encrypted_end:encrypted_end + 16]
            plaintext = AES.new(key, AES.MODE_CBC, iv).decrypt(page[offset:encrypted_end])
            if number == 1 and (plaintext[:2] != b"\x10\x00" or plaintext[4:8] != b"\x50\x40\x20\x20"):
                raise ValueError("加密数据库头格式不受支持。")
            stream.write(plaintext)
            stream.write(page[encrypted_end:])
    return True
