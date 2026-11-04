"""First connection checks use clean directories and a mocked extractor only."""
import contextlib
from pathlib import Path
import shutil
import sqlite3
import sys

import pytest

from wechat_exporter import backend


@pytest.fixture
def local_account(tmp_path):
    source = tmp_path / "xwechat_files"
    storage = source / "synthetic-account" / "db_storage"
    (storage / "message").mkdir(parents=True)
    (storage / "message/message_0.db").write_bytes(b"synthetic database")
    return source, storage


def test_discovery_uses_the_selected_root_and_numbered_message_shards(tmp_path, local_account, monkeypatch):
    source, storage = local_account
    engine = backend.Engine(tmp_path / "state")
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "clean-home")
    monkeypatch.setenv("WECHAT_DATA_ROOT", str(source))
    (source / "not-an-account/db_storage/message").mkdir(parents=True)
    (source / "not-an-account/db_storage/message/message_resource.db").touch()
    assert engine.source_roots() == [str(source)]
    assert engine.accounts(source) == ["synthetic-account"]
    assert backend.numbered_shards(storage) == [storage / "message/message_0.db"]


@pytest.mark.parametrize("content,valid", [("", False), ("invalid", False), ("ab" * 32 + "\n", True)])
def test_existing_key_is_recognized_without_extracting(tmp_path, content, valid):
    engine = backend.Engine(tmp_path / "state")
    assert not engine.has_key()
    engine.key_path.write_text(content, encoding="ascii")
    assert engine.has_key() is valid


def test_capture_uses_mocked_extractor_and_restores_global_state_without_a_console(tmp_path, local_account, monkeypatch):
    source, storage = local_account
    engine = backend.Engine(tmp_path / "state")
    original_key_file = backend.extract_raw_key.KEY_FILE
    original_finder = backend.extract_raw_key.find_message_dbs
    secret = "ab" * 32
    messages = []
    def extract(arguments):
        assert arguments == ["180"]
        assert backend.extract_raw_key.find_message_dbs() == [str(storage / "message/message_0.db")]
        assert backend.extract_raw_key.KEY_FILE == str(engine.key_path)
        print("synthetic capture " + secret)
        Path(backend.extract_raw_key.KEY_FILE).write_text(secret, encoding="ascii")
        return 0
    monkeypatch.setattr(backend.extract_raw_key, "main", extract)
    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", None)
    engine.capture_key(source, "synthetic-account", messages.append)
    assert engine.has_key()
    assert backend.extract_raw_key.KEY_FILE == original_key_file
    assert backend.extract_raw_key.find_message_dbs is original_finder
    assert any("手动登录" in message for message in messages)
    assert any("[密钥已隐藏]" in message for message in messages)
    assert all(secret not in message for message in messages)


def test_failed_capture_restores_extractor_and_can_be_retried(tmp_path, local_account, monkeypatch):
    source, _storage = local_account
    engine = backend.Engine(tmp_path / "state")
    original_key_file = backend.extract_raw_key.KEY_FILE
    original_finder = backend.extract_raw_key.find_message_dbs
    def fail(_arguments):
        raise RuntimeError("synthetic extraction failure")
    monkeypatch.setattr(backend.extract_raw_key, "main", fail)
    with pytest.raises(RuntimeError, match="synthetic extraction failure"):
        engine.capture_key(source, "synthetic-account")
    assert backend.extract_raw_key.KEY_FILE == original_key_file
    assert backend.extract_raw_key.find_message_dbs is original_finder
    assert not engine.has_key()
    monkeypatch.setattr(backend.extract_raw_key, "main", lambda _arguments: 1)
    with pytest.raises(RuntimeError, match="没有捕获到有效密钥"):
        engine.capture_key(source, "synthetic-account")


def test_capture_rejects_an_account_outside_the_selected_directory(tmp_path, local_account, monkeypatch):
    source, _storage = local_account
    engine = backend.Engine(tmp_path / "state")
    def forbidden(_arguments):
        pytest.fail("The real extractor must never run in this test")
    monkeypatch.setattr(backend.extract_raw_key, "main", forbidden)
    with pytest.raises(ValueError, match="不属于"):
        engine.capture_key(source, "../synthetic-account")


def test_connect_reuses_existing_key_and_preserves_settings(tmp_path, local_account, monkeypatch):
    source, storage = local_account
    engine = backend.Engine(tmp_path / "state")
    for relative in ("contact/contact.db", "message/message_0.db"):
        path = storage / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.unlink(missing_ok=True)
        with sqlite3.connect(path) as connection:
            connection.execute("CREATE TABLE synthetic(value TEXT)")
    engine.key_path.write_text("ab" * 32, encoding="ascii")
    engine.settings["close_to_tray"] = True
    def decrypt(_key, original, destination):
        Path(destination).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(original, destination)
        return True
    def forbidden(*_args, **_kwargs):
        pytest.fail("An existing key must be reused unless recapture is explicitly requested")
    monkeypatch.setattr(engine, "capture_key", forbidden)
    monkeypatch.setattr(backend.decrypt_all, "decrypt_db", decrypt)
    monkeypatch.setattr(engine, "_configure", lambda: None)
    monkeypatch.setattr(engine, "list_chats", lambda: [])
    assert engine.connect(source, "synthetic-account") == []
    restored = backend.Engine(engine.data_dir)
    assert restored.settings["source_root"] == str(source.resolve())
    assert restored.settings["account"] == "synthetic-account"
    assert restored.settings["close_to_tray"] is True


def test_log_writer_flushes_partial_lines_and_handles_print_without_stdout(monkeypatch):
    messages = []
    writer = backend.LogWriter(messages.append)
    writer.write("partial " + "ab" * 32)
    writer.flush()
    assert messages == ["partial [密钥已隐藏]"]
    monkeypatch.setattr(sys, "stdout", None)
    writer = backend.LogWriter(print)
    with contextlib.redirect_stdout(writer):
        print("synthetic callback without a console")
    assert writer.pending == ""
