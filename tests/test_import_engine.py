import hashlib
import hmac
import json
from pathlib import Path
import sqlite3
import struct
from contextlib import closing

from Crypto.Cipher import AES
import pytest

from wechat_exporter import backend
from wechat_exporter.backend import Engine


DATABASE_KEY = b"\x2a" * 32
OTHER_KEY = b"\x6b" * 32
IMAGE_KEY = b"\x75" * 16
EMOTICON_KEY = b"\xb3" * 16
GROUP = "synthetic@chatroom"
TABLE = "Msg_" + hashlib.md5(GROUP.encode()).hexdigest()


def _database(storage, relative, queries, *, page_size=4096):
    path = storage / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as connection:
        connection.execute(f"PRAGMA page_size={page_size}")
        connection.executescript(queries)
    return path


def _encrypt(source, raw, mode, salt):
    """Generate SQLCipher-compatible pages from small synthetic SQLite leaf pages."""
    data = source.read_bytes()
    key = raw if mode == "derived" else hashlib.pbkdf2_hmac("sha512", raw, salt, 256000, 32)
    mac_key = hashlib.pbkdf2_hmac("sha512", key, bytes(b ^ 0x3A for b in salt), 2, 32)
    output = bytearray(salt)
    for number, start in enumerate(range(0, len(data), 4096), 1):
        page = bytearray(data[start:start + 4096])
        header = 100 if number == 1 else 0
        assert page[header] == 13
        assert page[header + 1:header + 3] == b"\x00\x00"
        position = int.from_bytes(page[header + 5:header + 7], "big")
        count = int.from_bytes(page[header + 3:header + 5], "big")
        assert header + 8 + 2 * count < position - 80
        page[position - 80:4016] = page[position:]
        page[header + 5:header + 7] = (position - 80).to_bytes(2, "big")
        for pointer in range(header + 8, header + 8 + 2 * count, 2):
            original = int.from_bytes(page[pointer:pointer + 2], "big")
            page[pointer:pointer + 2] = (original - 80).to_bytes(2, "big")
        if number == 1:
            page[20] = 80
        iv = number.to_bytes(16, "big")
        plaintext = page[16 if number == 1 else 0:4016]
        ciphertext = AES.new(key, AES.MODE_CBC, iv).encrypt(plaintext)
        authenticated = ciphertext + iv
        output.extend(authenticated)
        output.extend(hmac.digest(mac_key, authenticated + struct.pack("<I", number), "sha512"))
    source.write_bytes(output)


def _account(root, account, *, key=None, mode="raw", page_size=4096):
    storage = root / account / "db_storage"
    contact = _database(storage, "contact/contact.db",
                        "CREATE TABLE contact (username, alias, nick_name, remark);"
                        f"INSERT INTO contact VALUES ('{GROUP}', '', 'Synthetic group', '');",
                        page_size=page_size)
    message = _database(storage, "message/message_0.db",
                        f"CREATE TABLE Name2Id (user_name); INSERT INTO Name2Id VALUES ('{GROUP}');"
                        f"CREATE TABLE {TABLE} (local_id INTEGER PRIMARY KEY, server_id, create_time, local_type, "
                        "real_sender_id, message_content);"
                        f"INSERT INTO {TABLE} VALUES (1, 2, 1790000000, 1, 1, 'synthetic test message');",
                        page_size=page_size)
    if key:
        _encrypt(contact, key, mode, b"\xc9" * 16)
        _encrypt(message, key, mode, b"\xd1" * 16)
    return contact, message


def _key_file(path, key, *, mode=None, with_media=False):
    payload = {"raw_key": key.hex()}
    if mode:
        payload["key_mode"] = mode
    if with_media:
        payload["media"] = {"image_aes_hex": IMAGE_KEY.hex(), "image_xor": 235,
                            "emoticon_aes_hex": EMOTICON_KEY.hex()}
    path.write_text(json.dumps(payload), encoding="utf-8-sig")
    return path


@pytest.mark.parametrize("mode", ["raw", "derived"])
def test_correct_key_verifies_and_activates_selected_database(tmp_path, mode):
    root = tmp_path / "source"
    paths = _account(root, "alpha", key=DATABASE_KEY, mode=mode)
    originals = {path: path.read_bytes() for path in paths}
    engine = Engine(tmp_path / "app-state")
    key_file = _key_file(tmp_path / "raw_key.json", DATABASE_KEY, mode=mode, with_media=True)
    log = []
    chats = engine.import_key(root, "alpha", key_file, log=log.append)
    assert [chat["wxid"] for chat in chats] == [GROUP]
    assert engine.has_key() and engine.has_key(root, "alpha")
    assert engine.media_keys() == ([(IMAGE_KEY, 235)], [EMOTICON_KEY])
    assert engine.preview(chats[0])[0]["content"] == "synthetic test message"
    result = engine.export(chats[0], tmp_path / "export.md")
    assert result["count"] == 1
    assert "synthetic test message" in Path(result["path"]).read_text(encoding="utf-8")
    assert engine.settings["snapshot"]
    assert all(path.read_bytes() == original for path, original in originals.items())
    assert not any(secret.hex() in "\n".join(log) for secret in (DATABASE_KEY, IMAGE_KEY, EMOTICON_KEY))

    key_file.unlink()
    restarted = Engine(engine.data_dir)
    assert restarted.has_key(root, "alpha")
    assert restarted.list_chats() == chats
    assert restarted.connect(root, "alpha") == chats
    assert restarted.media_keys() == ([(IMAGE_KEY, 235)], [EMOTICON_KEY])


def test_wrong_initial_key_creates_no_saved_profile_or_snapshot(tmp_path):
    root = tmp_path / "source"
    _account(root, "alpha", key=DATABASE_KEY)
    engine = Engine(tmp_path / "app-state")
    bad_key = _key_file(tmp_path / "wrong.json", OTHER_KEY)
    with pytest.raises(ValueError, match="不匹配|完整性校验") as failure:
        engine.import_key(root, "alpha", bad_key)
    assert OTHER_KEY.hex() not in str(failure.value)
    assert not engine.has_key()
    assert not engine.settings_path.exists()
    assert not engine.snapshot
    assert not list((engine.data_dir / "snapshots").iterdir())


def test_failed_replacement_leaves_active_key_snapshot_and_account(tmp_path, monkeypatch):
    root = tmp_path / "source"
    _account(root, "alpha", key=DATABASE_KEY)
    _account(root, "beta", key=OTHER_KEY)
    engine = Engine(tmp_path / "app-state")
    good_key = tmp_path / "legacy.txt"
    good_key.write_text(DATABASE_KEY.hex().upper() + "\n", encoding="ascii")
    chats = engine.import_key(root, "alpha", good_key)
    original_settings = engine.settings_path.read_bytes()
    original_snapshot = engine.snapshot
    snapshots = set((engine.data_dir / "snapshots").iterdir())
    with pytest.raises(ValueError, match="不匹配|完整性校验"):
        engine.import_key(root, "alpha", _key_file(tmp_path / "wrong.json", OTHER_KEY))
    assert engine.settings_path.read_bytes() == original_settings
    assert engine.snapshot == original_snapshot
    assert engine.list_chats() == chats

    def fail_at_settings(path, payload):
        if path == engine.settings_path:
            raise PermissionError("synthetic settings write failure")
        return original_writer(path, payload)

    original_writer = backend.write_json_atomic
    with monkeypatch.context() as current:
        current.setattr(backend, "write_json_atomic", fail_at_settings)
        with pytest.raises(PermissionError, match="synthetic settings write failure"):
            engine.import_key(root, "beta", _key_file(tmp_path / "correct-beta.json", OTHER_KEY))
    assert engine.settings_path.read_bytes() == original_settings
    assert engine.snapshot == original_snapshot
    assert set((engine.data_dir / "snapshots").iterdir()) == snapshots
    assert engine.has_key(root, "alpha") and not engine.has_key(root, "beta")
    assert engine.connect(root, "alpha") == chats


def test_saved_key_is_never_used_for_another_explicit_account_or_root(tmp_path, monkeypatch):
    source, alternate = tmp_path / "chosen", tmp_path / "alternate"
    _account(source, "alpha", key=DATABASE_KEY)
    _account(source, "beta", key=OTHER_KEY)
    # Identical key and account name must still require explicit import at another root.
    _account(alternate, "alpha", key=DATABASE_KEY)
    engine = Engine(tmp_path / "state")
    monkeypatch.setenv("WECHAT_DATA_ROOT", str(alternate))
    assert engine.source_roots() == []
    assert engine.accounts(source) == ["alpha", "beta"]
    key = _key_file(tmp_path / "key.json", DATABASE_KEY)
    engine.import_key(source, "alpha", key)
    assert engine.source_roots() == [str(source)]
    for root, account in ((source, "beta"), (alternate, "alpha")):
        assert not engine.has_key(root, account)
        with pytest.raises(ValueError, match="请为该目录和账号导入"):
            engine.connect(root, account)
    with pytest.raises(ValueError, match="不匹配|完整性校验"):
        engine.import_key(source, "beta", key)
    assert engine.settings["account"] == "alpha"


def test_plaintext_connection_reads_committed_wal_without_modifying_source(tmp_path):
    root = tmp_path / "source"
    _, message = _account(root, "plain", page_size=1024)
    with closing(sqlite3.connect(message)) as writer:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute(f"INSERT INTO {TABLE} VALUES (2, 3, 1790000001, 1, 1, 'committed WAL row')")
        writer.commit()
        input_files = {path: path.read_bytes() for path in message.parent.iterdir() if path.is_file()}
        assert message.with_name(message.name + "-wal") in input_files

        engine = Engine(tmp_path / "state")
        scratch = tmp_path / "ephemeral"
        chats = engine.connect(root, "plain", snapshot_parent=scratch)
        assert engine.snapshot.is_relative_to(scratch)
        assert not engine.settings_path.exists()
        assert not engine.has_key()
        assert [row["content"] for row in engine.preview(chats[0])] == ["synthetic test message", "committed WAL row"]
        assert set(message.parent.iterdir()) == set(input_files)
        assert all(path.read_bytes() == content for path, content in input_files.items())

        key = _key_file(tmp_path / "unnecessary.json", DATABASE_KEY)
        with pytest.raises(ValueError, match="明文 SQLite"):
            engine.import_key(root, "plain", key)
        assert not engine.has_key()
        assert engine.connect(root, "plain") == chats
        assert Engine(engine.data_dir).list_chats() == chats


def test_invalid_media_does_not_persist_a_key(tmp_path):
    root = tmp_path / "source"
    _account(root, "alpha", key=DATABASE_KEY)
    engine = Engine(tmp_path / "state")
    key = tmp_path / "incomplete-key.json"
    key.write_text(json.dumps({"raw_key": DATABASE_KEY.hex(), "media": {"image_aes_hex": IMAGE_KEY.hex()}}),
                   encoding="utf-8")
    with pytest.raises(ValueError, match="image_xor") as failure:
        engine.import_key(root, "alpha", key)
    assert DATABASE_KEY.hex() not in str(failure.value)
    assert IMAGE_KEY.hex() not in str(failure.value)
    assert not engine.settings_path.exists()


def test_same_account_can_replace_verified_key_and_media(tmp_path):
    source = tmp_path / "source"
    old_databases = _account(source, "alpha", key=DATABASE_KEY)
    newer_databases = _account(tmp_path / "new-source", "alpha", key=OTHER_KEY)
    engine = Engine(tmp_path / "state")
    old_key = _key_file(tmp_path / "old.json", DATABASE_KEY, with_media=True)
    new_key = _key_file(tmp_path / "new.json", OTHER_KEY)
    chats = engine.import_key(source, "alpha", old_key)
    previous_snapshot = engine.snapshot

    for path, replacement in zip(old_databases, newer_databases):
        path.write_bytes(replacement.read_bytes())
    assert engine.import_key(source, "alpha", new_key) == chats
    assert engine.saved_key_account() == "alpha"
    assert engine.snapshot != previous_snapshot
    assert engine.media_keys() == ([], [])
    with pytest.raises(ValueError, match="不匹配|完整性校验"):
        engine.import_key(source, "alpha", old_key)
    restarted = Engine(engine.data_dir)
    assert restarted.connect(source, "alpha") == chats
    assert restarted.media_keys() == ([], [])


def test_delete_active_key_works_with_missing_source_and_blocks_new_queries(tmp_path):
    from datetime import datetime
    from wechat_exporter.llm_export import ChatSession

    source = tmp_path / "source"
    databases = _account(source, "alpha", key=DATABASE_KEY)
    engine = Engine(tmp_path / "state")
    key_file = _key_file(tmp_path / "key.json", DATABASE_KEY, with_media=True)
    chats = engine.import_key(source, "alpha", key_file)
    snapshot = engine.snapshot
    assert engine.list_chats() == chats
    engine.self_id()
    assert engine._self_id_cache is not None
    assert engine._contact_cache is not None
    engine.settings["close_to_tray"] = True
    engine.save_settings()

    session = ChatSession(engine.data_dir, tmp_path / "exports", clock=lambda: datetime.fromtimestamp(1790000000))
    exported = session.extract(chat=chats[0]["name"])
    assert exported["message_count"] == 1
    export_file = Path(exported["file"])
    previous_settings = engine.settings_path.read_bytes()
    source.rename(tmp_path / "unavailable")
    with pytest.raises(ValueError, match="没有可用的消息数据库"):
        engine.connect(source, "alpha")
    assert engine.settings_path.read_bytes() == previous_settings
    assert engine.saved_key_account() == "alpha"

    assert engine.delete_key()
    assert not engine.delete_key()
    assert engine.settings == {"close_to_tray": True}
    assert engine.snapshot is None and engine.storage is None
    assert engine._self_id_cache is None and engine._contact_cache is None
    assert engine.saved_key_account() is None
    assert engine.media_keys() == ([], [])
    assert engine.list_chats() == []
    assert snapshot.is_dir() and key_file.is_file() and export_file.is_file()

    (tmp_path / "unavailable").rename(source)
    assert all(path.is_file() for path in databases)
    restarted = Engine(engine.data_dir)
    assert restarted.saved_key_account() is None
    assert restarted.snapshot is None and restarted.source_roots() == []
    with pytest.raises(ValueError, match="请为该目录和账号导入"):
        restarted.connect(source, "alpha")
    with pytest.raises(ValueError, match="在桌面导出程序中选择并连接"):
        session.extract(chat=chats[0]["name"])


def test_delete_inactive_key_keeps_other_plaintext_connection(tmp_path):
    source = tmp_path / "source"
    _account(source, "alpha", key=DATABASE_KEY)
    _account(source, "plain")
    engine = Engine(tmp_path / "state")
    engine.import_key(source, "alpha", _key_file(tmp_path / "key.json", DATABASE_KEY))
    chats = engine.connect(source, "plain")
    snapshot = engine.snapshot
    assert engine.saved_key_account() == "alpha"
    assert engine.delete_key()
    assert engine.saved_key_account() is None
    assert engine.settings["account"] == "plain"
    assert engine.snapshot == snapshot
    assert Engine(engine.data_dir).list_chats() == chats


def test_failed_delete_keeps_persisted_profile_and_connection(tmp_path, monkeypatch):
    source = tmp_path / "source"
    _account(source, "alpha", key=DATABASE_KEY)
    engine = Engine(tmp_path / "state")
    chats = engine.import_key(source, "alpha", _key_file(tmp_path / "key.json", DATABASE_KEY, with_media=True))
    snapshot = engine.snapshot
    previous_settings = engine.settings_path.read_bytes()

    def fail_atomic_write(path, payload):
        raise PermissionError("synthetic settings write failure")

    monkeypatch.setattr(backend, "write_json_atomic", fail_atomic_write)
    with pytest.raises(PermissionError, match="synthetic settings write failure"):
        engine.delete_key()
    assert engine.settings_path.read_bytes() == previous_settings
    assert engine.saved_key_account() == "alpha"
    assert engine.has_key(source, "alpha")
    assert engine.media_keys() == ([(IMAGE_KEY, 235)], [EMOTICON_KEY])
    assert engine.snapshot == snapshot
    assert engine.list_chats() == chats
