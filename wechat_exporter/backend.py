"""Desktop adapter for explicitly selected local WeChat databases."""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile
from threading import RLock
import uuid

from ._upstream import WORKSPACE, appmsg, message
from .key_import import load_key_file, normalize_key, snapshot_database, write_json_atomic
from .snapshot import MESSAGE_TABLE, SnapshotReader, numbered_shards, read_connection, time_window

import transcript_render


def sha256_file(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _explicit_root(source_root):
    if not source_root:
        raise ValueError("请选择本机数据目录。")
    return Path(source_root).resolve()


def _account_storage(root, account):
    if (not isinstance(account, str) or not account or account in {".", ".."}
            or any(character in account for character in "/\\:")):
        raise ValueError("请选择该数据目录中的账号。")
    storage = root / account / "db_storage"
    if storage.resolve() != storage or (storage / "message").resolve() != storage / "message":
        raise ValueError("账号数据库必须位于所选数据目录内。")
    return storage


def _key_matches(saved, source_root, account):
    return (isinstance(saved, dict) and source_root and account
            and account == saved.get("account")
            and isinstance(saved.get("source_root"), str)
            and Path(source_root) == Path(saved["source_root"]))


def _check_database(destination, *, contact=False, message_shard=False):
    with read_connection(destination) as connection:
        if [row[0] for row in connection.execute("PRAGMA quick_check")] != ["ok"]:
            raise ValueError("数据库结构未通过校验。")
        if contact:
            connection.execute("SELECT username, alias, nick_name, remark FROM contact LIMIT 0")
        if message_shard:
            names = [row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")]
            has_name_map = any(name.casefold() == "name2id" for name in names)
            if has_name_map:
                connection.execute("SELECT user_name FROM Name2Id LIMIT 0")
            tables = [name for name in names if MESSAGE_TABLE.fullmatch(name)]
            for name in tables:
                connection.execute(f'SELECT local_id, server_id, create_time, local_type, real_sender_id, '
                                   f'message_content FROM "{name}" LIMIT 0')
            return has_name_map or bool(tables)
    return False


class Engine(SnapshotReader):
    def __init__(self, data_dir=None, *, restore_previous=True):
        base = Path(sys.executable).parent if getattr(sys, "frozen", False) else WORKSPACE
        super().__init__(data_dir or base / "private-data-import", restore_previous=restore_previous)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self._connection_lock = RLock()
        self.storage = None

    def save_settings(self):
        with self._connection_lock:
            write_json_atomic(self.settings_path, self.settings)

    def source_roots(self):
        source = self.settings.get("source_root")
        return [source] if source else []

    def accounts(self, source_root):
        if not source_root:
            return []
        root = _explicit_root(source_root)
        if not root.is_dir():
            return []
        accounts = []
        for item in root.iterdir():
            if item.is_dir():
                try:
                    storage = _account_storage(root, item.name)
                except ValueError:
                    continue
                if numbered_shards(storage):
                    accounts.append(item.name)
        return sorted(accounts)

    def _profile(self, source_root=None, account=None):
        saved = self.settings.get("imported_key")
        if not isinstance(saved, dict) or not saved.get("source_root") or not saved.get("account"):
            return None
        if source_root is not None or account is not None:
            if not _key_matches(saved, source_root, account):
                return None
        try:
            return normalize_key(saved)
        except ValueError:
            return None

    def has_key(self, source_root=None, account=None):
        if source_root is not None:
            if not source_root:
                return False
            source_root = _explicit_root(source_root)
        return self._profile(source_root, account) is not None

    def saved_key_account(self) -> str | None:
        saved = self.settings.get("imported_key")
        account = saved.get("account") if isinstance(saved, dict) else None
        return account if isinstance(account, str) and account else None

    def delete_key(self) -> bool:
        """Remove the saved profile and disconnect its active account."""
        with self._connection_lock:
            if "imported_key" not in self.settings:
                return False
            next_settings = dict(self.settings)
            saved = next_settings.pop("imported_key")
            disconnect = _key_matches(saved, next_settings.get("source_root"), next_settings.get("account"))
            if disconnect:
                for field in ("snapshot", "source_root", "account", "captured_at"):
                    next_settings.pop(field, None)
            write_json_atomic(self.settings_path, next_settings)
            self.settings = next_settings
            if disconnect:
                self.snapshot = None
                self.storage = None
                self._self_id_cache = None
                self._contact_cache = None
            return True

    def media_keys(self):
        source, account = self.settings.get("source_root"), self.settings.get("account")
        profile = self._profile(source, account) if self.snapshot and source and account else None
        media = profile["media"] if profile else {}
        images = [(bytes.fromhex(media["image_aes_hex"]), media["image_xor"])] if "image_aes_hex" in media else []
        emoticons = [bytes.fromhex(media["emoticon_aes_hex"])] if "emoticon_aes_hex" in media else []
        return images, emoticons

    def import_key(self, source_root, account, key_file, log=lambda _: None):
        """Validate and activate a user-supplied key for the selected account."""
        with self._connection_lock:
            return self._connect(source_root, account, log, include_media=False, snapshot_parent=None,
                                 imported=load_key_file(key_file))

    def connect(self, source_root, account, log=lambda _: None, include_media=False, *, snapshot_parent=None):
        with self._connection_lock:
            return self._connect(source_root, account, log, include_media, snapshot_parent)

    def _connect(self, source_root, account, log, include_media, snapshot_parent, *, imported=None):
        root = _explicit_root(source_root)
        storage = _account_storage(root, account)
        shards = numbered_shards(storage)
        if not shards:
            raise ValueError("所选目录和账号没有可用的消息数据库。")
        contact = storage / "contact/contact.db"
        if not contact.is_file():
            raise FileNotFoundError("找不到联系人数据库，请核对所选账号。")
        sources = [contact, *shards]
        if include_media:
            sources.extend(p for p in (storage / "message/message_resource.db", storage / "hardlink/hardlink.db")
                           if p.is_file())
        profile = imported if imported is not None else self._profile(root, account)
        persistent = snapshot_parent is None
        parent = (self.data_dir / "snapshots" if persistent else Path(snapshot_parent)).resolve()
        if persistent and not parent.is_relative_to(self.data_dir):
            raise ValueError("默认快照目录应位于本程序数据目录内。")
        if parent.is_relative_to(storage):
            raise ValueError("快照目录应位于所选数据库目录之外。")
        candidate = parent / uuid.uuid4().hex
        candidate.mkdir(parents=True, exist_ok=False)
        snapshot = candidate / account / "db_storage"
        try:
            files, usable_messages, authenticated_messages = [], False, False
            for index, source in enumerate(sources, 1):
                relative = source.relative_to(storage)
                wal = source.with_name(source.name + "-wal")
                if not source.is_file() or any(path.resolve() != path for path in (source, wal)):
                    raise ValueError(f"{relative.as_posix()} 不是所选账号中的普通数据库文件。")
                log(f"正在校验本地数据库 {index}/{len(sources)}")
                destination = snapshot / relative
                is_shard = source in shards
                try:
                    encrypted = snapshot_database(source, destination, profile)
                    usable = _check_database(destination, contact=source == contact, message_shard=is_shard)
                except (ValueError, RuntimeError) as error:
                    raise ValueError(f"{relative.as_posix()}：{error}") from None
                except (OSError, sqlite3.DatabaseError):
                    raise ValueError(f"{relative.as_posix()} 无法读取或结构不受支持。") from None
                usable_messages |= usable
                authenticated_messages |= encrypted and usable
                if persistent:
                    files.append({"file": relative.as_posix(), "bytes": destination.stat().st_size,
                                  "sha256": sha256_file(destination)})
            if not usable_messages:
                raise ValueError("所选数据库未包含受支持的微信消息表。")
            if imported is not None and not authenticated_messages:
                raise ValueError("所选消息数据库是明文 SQLite，可直接读取，无需导入密钥。")

            snapshot_ref = snapshot.relative_to(self.data_dir) if snapshot.is_relative_to(self.data_dir) else snapshot
            next_settings = dict(self.settings, source_root=str(root), account=account,
                                 snapshot=str(snapshot_ref), captured_at=datetime.now().isoformat(timespec="seconds"))
            if imported is not None:
                next_settings["imported_key"] = {**imported, "source_root": str(root), "account": account}
            reader = SnapshotReader(self.data_dir, restore_previous=False)
            reader.settings, reader.snapshot = next_settings, snapshot
            chats = reader.list_chats()
            if persistent:
                write_json_atomic(snapshot / "snapshot.json",
                                  {"captured_at": next_settings["captured_at"], "account": account, "files": files})
                write_json_atomic(self.settings_path, next_settings)
        except BaseException:
            shutil.rmtree(candidate, ignore_errors=True)
            raise
        self.settings, self.storage, self.snapshot = next_settings, storage, snapshot
        self._configure()
        log("本地数据校验通过，可以选择聊天并导出。")
        return chats

    def export(self, chat, output, output_format="markdown", start="", end="", latest=None, log=lambda _: None,
               *, sender_ids=None, include_time=True, include_sender=True, include_title=True,
               forwarded_only=False, output_is_directory=False, hourly_timestamps=False,
               export_originals=True):
        from .forwarded_export import ForwardedWriter, display_record, json_record

        format_folders = {"txt": "聊天正文", "markdown": "Markdown", "html": "HTML", "jsonl": "JSON", "pdf": "PDF"}
        if output_format not in format_folders:
            raise ValueError("不支持该导出格式。")
        output = Path(output)
        output = output.parent.resolve() / output.name
        if output_is_directory:
            export_directory = output
            extension = "md" if output_format == "markdown" else output_format
            output = output.with_name(output.name + "." + extension)
        else:
            export_directory = output.with_name(output.stem)
        if export_directory.exists():
            raise FileExistsError("同名导出目录已存在，请选择新名称。")
        body_folder = format_folders[output_format]
        manifest_file = output.name + ".manifest.json"
        output.parent.mkdir(parents=True, exist_ok=True)
        count = 0
        first = last = None
        seen_ids = defaultdict(set)
        hourly_timestamps = include_time and hourly_timestamps and output_format in ("txt", "pdf")
        label = "合并转发索引" if forwarded_only else "聊天记录"
        header = f"与 {chat['name']} 的{label}\n" if include_title else ""
        if include_time:
            header += f"导出时间：{datetime.now().strftime('%Y-%m-%d %H:%M')}\n"
        media_counts = {}
        def records():
            nonlocal count, first, last
            for row in self.iter_rows(chat, start, end, latest, sender_ids):
                if forwarded_only and message.normalize_type(row["local_type"]) != "49":
                    continue
                record = self.record(row, chat, full=output_format == "jsonl")
                if forwarded_only and "forwarded" not in record:
                    continue
                if not row["_unique_local_id"]:
                    # Legacy tables without a unique local_id still need duplicate detection.
                    ids = seen_ids[row["_shard"]]
                    if row["local_id"] in ids:
                        raise RuntimeError("发现重复的本地消息标识，已停止导出以避免结果不准确。")
                    ids.add(row["local_id"])
                count += 1
                first = first or record["timestamp"]
                last = record["timestamp"]
                if count % 1000 == 0:
                    log(f"已导出 {count:,} 条")
                yield forwards.separate(record)
        with tempfile.TemporaryDirectory(dir=output.parent, prefix=".wechat-export-") as temporary:
            staging = Path(temporary)
            package = staging / "export"
            (package / body_folder).mkdir(parents=True)
            (package / "转发消息").mkdir()
            staged_output = staging / ("transcript" + output.suffix)
            txt_media = None
            if output_format == "txt":
                from .txt_media import TxtMediaWriter
                from .txt_export import YEAR_SPLIT_THRESHOLD, write_txt_files
                (package / "图片").mkdir()
                (package / "视频").mkdir()
                txt_media = TxtMediaWriter(package, self, chat, export_originals=export_originals)
            forwards = ForwardedWriter(package / "转发消息", "转发消息", output_format,
                self, chat, include_time=include_time, include_sender=include_sender,
                include_title=include_title, log=log, txt_media=txt_media, hourly_timestamps=hourly_timestamps)
            if txt_media is not None:
                try:
                    bodies = write_txt_files(staging, output, records(), header,
                                             include_time=include_time, include_sender=include_sender,
                                             hourly_timestamps=hourly_timestamps)
                finally:
                    txt_media.close()
                media_counts = txt_media.counts
            elif output_format == "pdf":
                from .pdf_export import write_pdf
                media_counts = write_pdf(staged_output, records(), self, chat, header,
                                         include_time=include_time, include_sender=include_sender,
                                         hourly_timestamps=hourly_timestamps, log=log)
                for entry in forwards.files:
                    for key, value in entry.get("media", {}).items():
                        media_counts[key] = media_counts.get(key, 0) + value
            else:
                with staged_output.open("x", encoding="utf-8", newline="") as destination:
                    if output_format == "jsonl":
                        for record in records():
                            destination.write(json.dumps(json_record(record, include_time, include_sender), ensure_ascii=False) + "\n")
                    else:
                        destination.writelines(transcript_render.render(header,
                            ((display_record(r, include_time, include_sender), None) for r in records()), output_format))
                    destination.flush()
                    os.fsync(destination.fileno())
            if txt_media is None:
                bodies = [(staged_output, output, count)]
            body_files = []
            for source, target, part_count in bodies:
                relative = Path(body_folder) / target.name
                destination = package / relative
                source.rename(destination)
                body_files.append({"file": relative.as_posix(), "count": part_count, "sha256": sha256_file(destination)})
            main = body_files[0]
            manifest = {"schema": "wechat-export-manifest-v2", "paths_relative_to": "export_root",
                    "conversation": chat["name"],
                    "conversation_id": chat["wxid"], "count": count, "first_timestamp": first if include_time else None,
                    "last_timestamp": last if include_time else None, "format": output_format, "file": main["file"],
                    "sha256": main["sha256"], "snapshot_captured_at": self.settings.get("captured_at"),
                    "start": start or None, "end": end or None, "latest": latest,
                    "source_shards": [p.name for p in numbered_shards(self.snapshot)],
                    "sender_filter_applied": sender_ids is not None, "include_time": include_time,
                    "include_sender": include_sender, "include_title": include_title,
                    "hourly_timestamps": hourly_timestamps,
                    "forwarded_only": forwarded_only, "forwarded_count": len(forwards.files),
                    "forwarded_directory": "转发消息" if forwards.files else None,
                    "forwarded_missing": forwards.missing, "forwarded_files": forwards.files,
                    "media": media_counts or "Image, voice and video are represented by explicit placeholders in this version."}
            if txt_media is not None:
                manifest.update(files=body_files, split_by_year=count > YEAR_SPLIT_THRESHOLD,
                                media=media_counts, export_originals=export_originals,
                                image_directory="图片", video_directory="视频")
            (package / manifest_file).write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
            if export_directory.exists():
                raise FileExistsError("同名导出目录已存在，请选择新名称。")
            # Publish the finished folder in one step. On Windows rename will not replace a concurrent export.
            os.rename(package, export_directory)
        log(f"导出完成：{count:,} 条，校验文件已生成。")
        paths = [str(export_directory / entry["file"]) for entry in body_files]
        result = {**manifest, "path": paths[0], "paths": paths, "export_directory": str(export_directory),
                  "manifest": str(export_directory / manifest_file),
                  "forwarded_directory": str(export_directory / "转发消息") if forwards.files else None}
        if txt_media is not None:
            result.update(image_directory=str(export_directory / "图片"), video_directory=str(export_directory / "视频"))
        return result
