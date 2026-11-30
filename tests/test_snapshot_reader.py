import hashlib
import json
from pathlib import Path
import sqlite3
import subprocess
import sys

from wechat_exporter.snapshot import SnapshotReader


ACCOUNT = "wxid_example_a54f"
BASE_ID = "wxid_example"
PEER = "wxid_peer"
CHAT = "12345@chatroom"
TABLE = "Msg_" + hashlib.md5(CHAT.encode()).hexdigest()


def _write_shard(data_dir, version, account, shard, names, messages=(), *, table=TABLE):
    snapshot = data_dir / "snapshots" / version / account / "db_storage"
    path = snapshot / "message" / f"message_{shard}.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    try:
        with connection:
            if names is not None:
                connection.execute("CREATE TABLE Name2Id(user_name TEXT)")
                connection.executemany("INSERT INTO Name2Id VALUES (?)", [(name,) for name in names])
            connection.execute(f'CREATE TABLE "{table}" (local_id INTEGER, server_id INTEGER, create_time INTEGER, '
                               "local_type INTEGER, real_sender_id INTEGER, message_content BLOB)")
            connection.executemany(f'INSERT INTO "{table}" VALUES (?,?,?,?,?,?)', messages)
    finally:
        connection.close()
    return snapshot


def _select(data_dir, snapshot, account):
    (data_dir / "settings.json").write_text(json.dumps(
        {"snapshot": str(snapshot.relative_to(data_dir)), "account": account}), encoding="utf-8")


def test_self_id_precedence_and_cache_follow_selected_snapshot(tmp_path):
    both = _write_shard(tmp_path, "both", ACCOUNT, 0, [BASE_ID, CHAT])
    _write_shard(tmp_path, "both", ACCOUNT, 1, [ACCOUNT, CHAT])
    fallback = _write_shard(tmp_path, "fallback", ACCOUNT, 0, [BASE_ID, PEER, CHAT])
    unresolved = _write_shard(tmp_path, "unresolved", ACCOUNT, 0, ["wxid", PEER, CHAT])
    _select(tmp_path, both, ACCOUNT)

    reader = SnapshotReader(tmp_path)
    assert reader.self_id() == ACCOUNT
    reader.settings["account"] = BASE_ID
    assert reader.self_id() is None
    reader.settings["account"] = ACCOUNT
    reader.snapshot = fallback
    assert reader.self_id() == BASE_ID
    reader.snapshot = unresolved
    assert reader.self_id() is None


def test_all_chats_includes_unmapped_messages_without_sender_metadata(tmp_path):
    snapshot = _write_shard(tmp_path, "selected", ACCOUNT, 0, [ACCOUNT, CHAT])
    unknown_table = "Msg_" + "a" * 32
    _write_shard(tmp_path, "selected", ACCOUNT, 1, None, [
        (1, 1001, 1767225600, 1, 1, b"unmapped chat"),
    ], table=unknown_table)
    _select(tmp_path, snapshot, ACCOUNT)

    reader = SnapshotReader(tmp_path)
    assert [chat["wxid"] for chat in reader.list_chats()] == [CHAT]
    chats = {chat["wxid"]: chat for chat in reader.list_chats(include_unmapped=True)}
    assert set(chats) == {CHAT, unknown_table}
    unknown = chats[unknown_table]
    assert unknown["name"] == "未识别会话（aaaaaaaa）"
    row, = reader.iter_rows(unknown, sender_ids=["__unknown__"])
    record = reader.record(row, unknown)
    assert record["content"] == "unmapped chat" and record["sender_id"] is None and not record["is_self"]
    assert list(reader.iter_rows(unknown, sender_ids=[ACCOUNT])) == []


def test_read_only_in_fresh_process_including_forwarded_app_messages(tmp_path):
    with_link = ('<msg><appmsg><type>19</type><title>Synthetic</title>'
                 '<recorditem><![CDATA[<recordinfo><datalist count="1">'
                 '<dataitem datatype="5"><datatitle>Link</datatitle>'
                 '<dataurl>https://example.invalid/synthetic</dataurl>'
                 '</dataitem></datalist></recordinfo>]]></recorditem></appmsg></msg>')
    snapshot = _write_shard(tmp_path, "selected", ACCOUNT, 0, [ACCOUNT, PEER, CHAT], [
        (1, 1001, 1767225600, 1, 1, b"example account"),
        (2, 1002, 1767225601, 1, 2, b"example peer"),
        (3, 1003, 1767225602, (1 << 16) | 10002, 1, b"synthetic event"),
        (4, 1004, 1767225603, 49, 1, with_link.encode()),
    ])
    _select(tmp_path, snapshot, ACCOUNT)
    before = {path.relative_to(tmp_path): path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()}
    script = """
from pathlib import Path
import sys

class RejectDesktopImports:
    def find_spec(self, name, *args):
        forbidden = {'config', 'contacts', 'db', 'crypto', 'decrypt_all', 'extract_raw_key', 'frida',
                     'wechat_exporter.backend', 'wechat_exporter.forwarded_export', 'wechat_exporter.pdf_export'}
        assert name not in forbidden, name

sys.meta_path.insert(0, RejectDesktopImports())
from wechat_exporter.snapshot import SnapshotReader
folder = Path(sys.argv[1])
missing = folder / 'missing'
empty = SnapshotReader(missing)
assert empty.snapshot is None
assert empty.list_chats() == [] and empty.self_id() is None
assert not missing.exists()

reader = SnapshotReader(folder)
chat, = reader.list_chats()
assert chat['wxid'] == '12345@chatroom'
assert reader.self_id() == 'wxid_example_a54f'
messages = [reader.record(row, chat) for row in reader.iter_rows(chat)]
assert [item['is_self'] for item in messages] == [True, False, False, True]
assert messages[2]['type'] == '10002'
assert messages[3]['forwarded']['records'][0]['app']['kind'] == 'link'
reader.settings['account'] = 'wxid_peer'
assert reader.self_id() is None
assert not any(reader.record(row, chat)['is_self'] for row in reader.iter_rows(chat))
"""
    completed = subprocess.run([sys.executable, "-B", "-c", script, str(tmp_path)], check=False,
                               cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True,
                               encoding="utf-8", errors="replace", timeout=15)
    assert completed.returncode == 0, completed.stderr
    after = {path.relative_to(tmp_path): path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()}
    assert after == before
