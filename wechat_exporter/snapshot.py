"""Read the selected local plaintext snapshot without connecting to WeChat."""
from __future__ import annotations

import base64
import contextlib
import hashlib
import heapq
import json
from pathlib import Path
import re
import sqlite3
from datetime import datetime, timedelta
from itertools import islice

from ._upstream import appmsg, message
from .forwarded import card_text, parse_forwarded


MESSAGE_TABLE = re.compile(r"Msg_[0-9a-f]{32}")


def numbered_shards(storage):
    return sorted((p for p in (Path(storage) / "message").glob("message_*.db")
                   if re.fullmatch(r"message_[0-9]+\.db", p.name)),
                  key=lambda p: int(p.stem[8:]))


def time_window(start="", end=""):
    def parse(value, closing=False):
        for format_, step in (("%Y-%m-%d %H:%M", timedelta(minutes=1)),
                              ("%Y-%m-%d", timedelta(days=1))):
            try:
                moment = datetime.strptime(value.strip(), format_)
                return int((moment + step if closing else moment).timestamp())
            except ValueError:
                continue
        raise ValueError("时间请填写 YYYY-MM-DD HH:MM，例如 2026-10-14 12:30。")
    since = parse(start) if start else 0
    until = parse(end, closing=True) if end else 2**62
    if until <= since:
        raise ValueError("结束时间不能早于开始时间。")
    return since, until


@contextlib.contextmanager
def read_connection(path):
    connection = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("PRAGMA query_only=ON")
        yield connection
    finally:
        connection.close()


def _has_name2id(connection):
    return connection.execute("SELECT 1 FROM sqlite_master WHERE name='Name2Id' COLLATE NOCASE").fetchone() is not None


def _sender_source(connection):
    if _has_name2id(connection):
        return "n.user_name", "LEFT JOIN Name2Id n ON n.rowid=m.real_sender_id "
    return "NULL", ""


class SnapshotReader:
    def __init__(self, data_dir, *, restore_previous=True):
        self.data_dir = Path(data_dir).resolve()
        self.settings_path = self.data_dir / "settings.json"
        self.settings = {}
        if self.settings_path.exists():
            self.settings = json.loads(self.settings_path.read_text(encoding="utf-8"))
        self.snapshot = None
        self._self_id_cache = None
        self._contact_cache = None
        active = self.settings.get("snapshot")
        if restore_previous and active:
            candidate = (self.data_dir / active).resolve()
            if candidate.is_relative_to(self.data_dir) and numbered_shards(candidate):
                self.snapshot = candidate

    def _configure(self):
        self._contact_cache = None

    def _account(self):
        return self.settings.get("account") or self.snapshot.parent.name

    @staticmethod
    def _name2ids(connection):
        if not _has_name2id(connection):
            return ()
        return tuple(row[0] for row in connection.execute("SELECT user_name FROM Name2Id") if row[0])

    def self_id(self):
        """Return the confirmed account ID for the selected snapshot, if found."""
        if not self.snapshot:
            return None
        account = self.snapshot.parent.name
        if self.settings.get("account", account) != account:
            return None
        identity_key = self.snapshot, account
        cached = getattr(self, "_self_id_cache", None)
        if cached is not None and cached[0] == identity_key:
            return cached[1]

        base, separator, suffix = account.rpartition("_")
        shortened = base if separator and base and base != "wxid" and re.fullmatch(r"[A-Za-z0-9]+", suffix) else None
        confirmed = None
        for shard in numbered_shards(self.snapshot):
            with read_connection(shard) as connection:
                names = self._name2ids(connection)
            if account in names:
                confirmed = account
                break
            if shortened in names:
                confirmed = shortened
        self._self_id_cache = identity_key, confirmed
        return confirmed

    def _contact_names(self):
        cached = getattr(self, "_contact_cache", None)
        if cached is not None and cached[0] == self.snapshot:
            return cached[1]
        names = {}
        if self.snapshot:
            contact_db = self.snapshot / "contact/contact.db"
            if contact_db.is_file():
                with read_connection(contact_db) as connection:
                    rows = connection.execute("SELECT username, alias, nick_name, remark FROM contact")
                    for username, alias, nickname, remark in rows:
                        if username:
                            names[username] = {"alias": (alias or "").strip(), "nick_name": (nickname or "").strip(),
                                               "remark": (remark or "").strip()}
        try:
            overrides = json.loads((self.data_dir / "contacts.json").read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            overrides = {}
        for username, override in overrides.items():
            info = names.setdefault(username, {})
            if override.get("nickname"):
                info["nick_name"] = override["nickname"]
            if override.get("remark"):
                info["remark"] = override["remark"]
        self._contact_cache = self.snapshot, names
        return names

    def _contact_name(self, username):
        info = self._contact_names().get(username, {})
        if "@chatroom" in username:
            return info.get("remark") or info.get("nick_name") or f"群聊({username.split('@')[0]})"
        return info.get("remark") or info.get("nick_name") or info.get("alias") or username

    def _nickname(self, username):
        info = self._contact_names().get(username, {})
        return info.get("nick_name") or info.get("remark") or info.get("alias") or username

    def list_chats(self, *, include_unmapped=False):
        if not self.snapshot:
            return []
        self._configure()
        names = {}
        table_names = set()
        for shard in numbered_shards(self.snapshot):
            with read_connection(shard) as connection:
                names.update(dict.fromkeys(self._name2ids(connection)))
                table_names.update(row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'"))
        if include_unmapped:
            for wxid in self._contact_names():
                names.setdefault(wxid, None)
        chats = {}
        for wxid in names:
            table = f"Msg_{hashlib.md5(wxid.encode()).hexdigest()}"
            if table in table_names:
                chats[table] = {"wxid": wxid, "table": table, "name": self._contact_name(wxid),
                                "kind": "群聊" if "@chatroom" in wxid else "单聊"}
        if include_unmapped:
            for table in sorted(table_names - chats.keys()):
                if MESSAGE_TABLE.fullmatch(table):
                    chats[table] = {"wxid": table, "table": table, "name": f"未识别会话（{table[4:12]}）", "kind": "未知"}
        return sorted(chats.values(), key=lambda chat: chat["name"].casefold())

    def list_senders(self, chat):
        senders = set()
        for shard in numbered_shards(self.snapshot):
            with read_connection(shard) as connection:
                if not connection.execute("SELECT 1 FROM sqlite_master WHERE name=?", (chat["table"],)).fetchone():
                    continue
                sender, join = _sender_source(connection)
                senders.update(row[0] for row in connection.execute(
                    'SELECT DISTINCT CASE WHEN (CAST(m.local_type AS INTEGER) & 65535) IN (10000,10002) '
                    f"THEN '__system__' ELSE COALESCE({sender},'__unknown__') END "
                    f'FROM "{chat["table"]}" m {join}'))
        def name(sender):
            if sender == "__system__":
                return "系统消息"
            if sender == "__unknown__":
                return "未知发送人"
            return self._contact_name(sender)
        return sorted([{"id": sender, "name": name(sender)} for sender in senders],
                      key=lambda item: (item["name"].casefold(), item["id"]))

    def _shard_rows(self, shard, table, since, until, descending, sender_ids=None, *,
                    keys_only=False, floor=None, limit=None):
        if not MESSAGE_TABLE.fullmatch(table):
            raise ValueError("消息表名称不合法。")
        with read_connection(shard) as connection:
            if not connection.execute("SELECT 1 FROM sqlite_master WHERE name=?", (table,)).fetchone():
                return
            order = "DESC" if descending else "ASC"
            sender, join = ("NULL", "") if keys_only and sender_ids is None else _sender_source(connection)
            columns = ("m.create_time,m.local_id" if keys_only else
                       f"m.local_id,m.server_id,m.create_time,m.local_type,m.real_sender_id,m.message_content,{sender} AS sender_wxid")
            query = (f'SELECT {columns} FROM "{table}" m {join}'
                     'WHERE m.create_time>=? AND m.create_time<?')
            parameters = [since, until]
            if floor is not None:
                query += ' AND (m.create_time,m.local_id)>=(?,?)'
                parameters.extend(floor)
            if sender_ids is not None:
                if not sender_ids:
                    return
                clauses = []
                people = sorted(set(sender_ids) - {"__system__", "__unknown__"})
                human = '(CAST(m.local_type AS INTEGER) & 65535) NOT IN (10000,10002)'
                if people:
                    clauses.append(f'({human} AND {sender} IN ({",".join("?" for _ in people)}))')
                    parameters.extend(people)
                if "__system__" in sender_ids:
                    clauses.append('(CAST(m.local_type AS INTEGER) & 65535) IN (10000,10002)')
                if "__unknown__" in sender_ids:
                    clauses.append(f'({human} AND {sender} IS NULL)')
                query += ' AND (' + ' OR '.join(clauses) + ')'
            query += f' ORDER BY m.create_time {order},m.local_id {order}'
            if limit is not None:
                query += ' LIMIT ?'
                parameters.append(limit)
            cursor = connection.execute(query, parameters)
            if keys_only:
                for stamp, local_id in cursor:
                    yield int(stamp), int(local_id), shard
                return
            primary_key = [col for col in connection.execute(f'PRAGMA table_info("{table}")') if col["pk"]]
            unique_id = (len(primary_key) == 1 and primary_key[0]["name"] == "local_id" and
                         primary_key[0]["type"].upper() == "INTEGER")
            db_path, shard_name = str(shard), shard.name
            while batch := cursor.fetchmany(256):
                for row in batch:
                    item = dict(row)
                    item["_db"] = db_path
                    item["_shard"] = shard_name
                    item["_unique_local_id"] = unique_id
                    yield item

    def iter_rows(self, chat, start="", end="", latest=None, sender_ids=None):
        if not self.snapshot:
            raise RuntimeError("请先连接微信。")
        since, until = time_window(start, end)
        shards = numbered_shards(self.snapshot)
        floors, limits = {}, {}
        if latest is not None:
            if type(latest) is not int or latest <= 0:
                raise ValueError("最近消息数量应为正整数。")
            latest = min(latest, 2**63 - 1)
            # Find each shard's start using only index keys. Large message bodies are
            # then streamed once, in chronological order, including across shards.
            with contextlib.ExitStack() as keys:
                streams = [keys.enter_context(contextlib.closing(self._shard_rows(
                    p, chat["table"], since, until, True, sender_ids, keys_only=True, limit=latest)))
                           for p in reversed(shards)]
                newest = heapq.merge(*streams, key=lambda key: key[:2], reverse=True)
                for stamp, local_id, shard in islice(newest, latest):
                    floors[shard] = (stamp, local_id)
                    limits[shard] = limits.get(shard, 0) + 1
            shards = [shard for shard in shards if shard in floors]
        with contextlib.ExitStack() as rows:
            streams = [rows.enter_context(contextlib.closing(self._shard_rows(
                p, chat["table"], since, until, False, sender_ids, floor=floors.get(p), limit=limits.get(p))))
                       for p in shards]
            yield from heapq.merge(*streams, key=lambda row: (int(row["create_time"]), int(row["local_id"])))

    def record(self, row, chat, *, full=True):
        raw = row["message_content"]
        original = message.decode_message_content(raw)
        local_type = message.normalize_type(row["local_type"])
        sender = row.get("sender_wxid")
        sender_name = self._contact_name(sender) if sender else "未知发送人"
        content = original
        extra = {}
        if local_type == "49":
            parsed = appmsg.parse_app_message(original, row["local_type"])
            if parsed["kind"] == "quote":
                identity = parsed.get("quoted_sender_id") or parsed.get("quoted_sender", "")
                if identity:
                    nickname = self._nickname(identity)
                    if nickname != identity:
                        parsed["quoted_sender"] = nickname
                parsed["summary"] = appmsg.format_app_message(parsed)
            content = f"[{parsed['label']}] {parsed['summary']}"
            extra["app"] = parsed
            if parsed["kind"] in ("chat_history", "forwarded"):
                bundle = parse_forwarded(original, row["local_type"], self._nickname)
                if bundle is not None:
                    extra["forwarded"] = bundle
                    content = card_text(bundle)
        elif local_type in ("10000", "10002"):
            event = message.parse_system_message(original, default_event="recall" if local_type == "10002" else "")
            content = event["text"]
            sender_name = "系统"
            extra["system"] = event
        elif local_type != "1":
            content = f"[{message.MSG_TYPES.get(local_type, '其他消息')}]"
            extra["media_status"] = "not_exported"
        timestamp = int(row["create_time"] or 0)
        record = {"record_id": f"{self._account()}/{row['_shard']}/{row['local_id']}",
                "local_id": str(row["local_id"]), "server_id": str(row["server_id"] or "0"),
                "timestamp": timestamp, "time": message.format_time(timestamp), "sender_name": sender_name,
                "type": local_type, "content": content, "original_content": original, **extra}
        if full:
            record.update({"shard": row["_shard"], "conversation_id": chat["wxid"], "conversation": chat["name"],
                "sender_id": sender,
                "is_self": bool(sender and local_type not in ("10000", "10002") and sender == self.self_id()),
                "original_blob_base64": base64.b64encode(raw).decode() if isinstance(raw, bytes) else None})
        return record

    def preview(self, chat, count=20):
        return [self.record(row, chat) for row in self.iter_rows(chat, latest=count)]
