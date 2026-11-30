"""Read selected messages' local images and attachment previews. No CDN requests."""
from collections import Counter
from contextlib import ExitStack, closing
from datetime import datetime
import hashlib
import io
from itertools import chain
import os
from pathlib import Path
import re
import shutil
import sqlite3
import struct
import subprocess
import tempfile
import xml.etree.ElementTree as ET
import zipfile

from Crypto.Cipher import AES
from Crypto.Util.Padding import unpad
from PIL import Image, ImageStat
import pymupdf

from .backend import read_connection
import media_manifest


V2 = b"\x07\x08V2\x08\x07"
V1 = b"\x07\x08V1\x08\x07"
VIDEO_SUFFIXES = {".mp4", ".mov", ".m4v"}
HASH_PREFIX = re.compile(r"[0-9a-fA-F]{32}")
DIRECT_LOOKUPS = 3


def _image_dirs(chat_root):
    for month in chat_root.glob("*/"):
        yield month / "Img"


def _path_rows(folders, *, thumbnails=False):
    for rank, folder in enumerate(folders):
        try:
            with os.scandir(folder) as entries:
                for entry in entries:
                    if thumbnails:
                        identifier = os.path.splitext(entry.name)[0].split("_", 1)[0]
                    else:
                        match = HASH_PREFIX.match(entry.name)
                        if not match:
                            continue
                        identifier = match[0].lower()
                    if entry.is_file():
                        yield identifier, rank, str(folder), entry.name
        except OSError:
            continue


class _MediaIndex:
    """On-demand, disk-backed metadata for one export. Image bytes never enter it."""

    def __init__(self, directory, snapshot):
        self.directory = Path(directory)
        self.snapshot = snapshot
        self.contexts = ExitStack()
        self.sources = {}
        self.calls = Counter()
        self.loaded = set()
        self.db = None

    def close(self):
        self.contexts.close()

    def frequent(self, scope, searches=1):
        self.calls[scope] += searches
        return self.calls[scope] > DIRECT_LOOKUPS

    def source(self, relative):
        if relative not in self.sources:
            path = self.snapshot / relative if self.snapshot is not None else None
            self.sources[relative] = self.contexts.enter_context(read_connection(path)) if path and path.is_file() else None
        return self.sources[relative]

    def disk(self):
        if self.db is None:
            self.db = self.contexts.enter_context(closing(sqlite3.connect(self.directory / "media-index.sqlite3")))
            self.db.executescript('''
                PRAGMA cache_size=-2048;
                PRAGMA temp_store=FILE;
                PRAGMA journal_mode=OFF;
                CREATE TABLE paths(kind TEXT, owner TEXT, identifier TEXT, rank INTEGER, folder TEXT, name TEXT);
                CREATE INDEX path_identifier ON paths(kind, identifier, owner);
                CREATE TABLE resources(local_id TEXT, created INTEGER, type INTEGER, server_id TEXT, identifier TEXT);
                CREATE INDEX resource_message ON resources(local_id, created, type);
                CREATE TABLE links(prefix TEXT, digest TEXT, name TEXT, folder TEXT, month TEXT);
                CREATE INDEX link_prefix ON links(prefix);
                CREATE INDEX link_digest ON links(digest);
            ''')
        return self.db

    def scan(self, kind, owner, folders, *, thumbnails=False):
        key = (kind, owner)
        if key not in self.loaded:
            connection = self.disk()
            with connection:
                connection.executemany('INSERT INTO paths VALUES (?, ?, ?, ?, ?, ?)',
                    ((kind, owner, *row) for row in _path_rows(folders, thumbnails=thumbnails)))
            self.loaded.add(key)

    def paths(self, kind, identifier, *, owner=None):
        query = 'SELECT rowid, rank, folder, name FROM paths WHERE kind=? AND identifier=?'
        if owner is not None:
            return self.disk().execute(query + ' AND owner=? ORDER BY rowid', (kind, identifier, owner))
        return self.disk().execute(query + ' ORDER BY rowid', (kind, identifier))

    def files(self, kind, identifier, *, owner=None):
        return [Path(folder) / name for _, _, folder, name in self.paths(kind, identifier, owner=owner)]


def _media_boxes(source, start, end):
    """Read ISO BMFF/QuickTime box boundaries without loading media payloads."""
    while start < end:
        source.seek(start)
        size, kind = struct.unpack(">I4s", source.read(8))
        header = 8
        if size == 1:
            size, = struct.unpack(">Q", source.read(8))
            header = 16
        elif size == 0:
            size = end - start
        if size < header or start + size > end:
            raise ValueError("invalid media box size")
        yield kind, start + header, start + size
        start += size


def _has_video_track(source, start, end):
    for kind, track_start, track_end in _media_boxes(source, start, end):
        if kind != b"trak":
            continue
        for kind, media_start, media_end in _media_boxes(source, track_start, track_end):
            if kind != b"mdia":
                continue
            for kind, handler_start, handler_end in _media_boxes(source, media_start, media_end):
                if kind == b"hdlr" and handler_end - handler_start >= 12:
                    source.seek(handler_start + 8)
                    if source.read(4) == b"vide":
                        return True
    return False


def _is_video_file(path):
    try:
        with path.open("rb") as source:
            size = os.fstat(source.fileno()).st_size
            has_track = has_payload = False
            for kind, start, end in _media_boxes(source, 0, size):
                if kind == b"moov" and _has_video_track(source, start, end):
                    has_track = True
                elif kind == b"mdat" and start < end:
                    has_payload = True
            return has_track and has_payload
    except (OSError, ValueError, struct.error):
        return False


def decode_image(data, candidates=()):
    if data[:6] in (V1, V2):
        if len(data) < 31:
            return None
        aes_size, xor_size = struct.unpack_from("<II", data, 6)
        encrypted_size = aes_size + (16 - aes_size % 16)
        if 15 + encrypted_size + xor_size > len(data):
            return None
        for key, xor in candidates:
            try:
                prefix = unpad(AES.new(key, AES.MODE_ECB).decrypt(data[15:15 + encrypted_size]), 16)
                if len(prefix) != aes_size:
                    continue
                raw_end = len(data) - xor_size
                decoded = prefix + data[15 + encrypted_size:raw_end]
                decoded += bytes(value ^ xor for value in data[raw_end:])
                if decoded.startswith(b"wxgf"):
                    continue  # Prefer the registered JPEG thumbnail for this container.
                with Image.open(io.BytesIO(decoded)) as image:
                    image.verify()
                return decoded
            except (ValueError, OSError, SyntaxError):
                continue
        return None
    try:
        with Image.open(io.BytesIO(data)) as image:
            image.verify()
        return data
    except (ValueError, OSError, SyntaxError):
        return None


class LocalMedia:
    def __init__(self, engine, chat, *, temp_dir=None):
        self.engine, self.chat = engine, chat
        self.account = Path(engine.settings.get("source_root", engine.data_dir / "original")) / engine.settings["account"]
        self.account_root = self.account.resolve()
        self.chat_folder = hashlib.md5(chat["wxid"].encode()).hexdigest()
        self.keys, self.emoticon_keys = engine.media_keys() if hasattr(engine, "media_keys") else ([], [])
        self.decoded_stickers = {}
        self.decoded_wxgf = {}
        self.office = {}
        self.com_initialized = False
        self.temp = tempfile.TemporaryDirectory(prefix="covers-", dir=temp_dir or engine.data_dir)
        self.index = _MediaIndex(self.temp.name, engine.snapshot)
        self.link_columns = {}
        self.fast_resources = None

    def close(self):
        collections = {"Word": "Documents", "PowerPoint": "Presentations", "Excel": "Workbooks"}
        for kind, application in self.office.items():
            try:
                if getattr(application, collections[kind]).Count == 0:
                    application.Quit()
            except Exception:
                pass
        if self.com_initialized:
            import pythoncom
            pythoncom.CoUninitialize()
        self.index.close()
        self.temp.cleanup()

    def _read_image(self, path):
        if not path.resolve().is_relative_to(self.account_root) or not path.is_file():
            return None
        try:
            data = path.read_bytes()
            return decode_image(data, self.keys or [])
        except (OSError, ValueError):
            return None

    def _resource_ids(self, record):
        if record.get("_forwarded_item"):
            # Inner messages have their own identifiers; their local_id is not
            # a row in the surrounding chat's message/resource database.
            return [value.lower() for value in record.get("media_ids", [])
                    if re.fullmatch(r"[0-9a-fA-F]{32}", value)]
        source = "message/message_resource.db"
        joins = ('FROM MessageResourceInfo i JOIN ChatName2Id c ON c.rowid=i.chat_id WHERE c.user_name=?')
        query = ('SELECT i.packed_info ' + joins + ' AND i.message_local_id=? AND i.message_create_time=? '
                 'AND (i.message_local_type & 65535)=?')
        parameters = [self.chat["wxid"], record["local_id"], record["timestamp"], int(record["type"])]
        if record["server_id"] != "0":
            query += ' AND CAST(i.message_svr_id AS TEXT)=?'
            parameters.append(record["server_id"])
        try:
            connection = self.index.source(source)
            if connection is None:
                return []
            if self.index.frequent("resources"):
                if self.fast_resources is None:
                    plan = connection.execute('EXPLAIN QUERY PLAN ' + query, parameters)
                    self.fast_resources = any(row[3].startswith("SEARCH i ") and
                        ("message_local_id=?" in row[3] or "message_create_time=?" in row[3]) for row in plan)
                if not self.fast_resources:
                    return self._indexed_resource_ids(connection, joins, record)
            rows = connection.execute(query, parameters)
            return list(dict.fromkeys(identifier for row in rows
                for identifier in self._parse_resource_ids(row[0], int(record["type"]))))
        except (OSError, sqlite3.DatabaseError):
            self.index.sources[source] = None
            return []

    @staticmethod
    def _parse_resource_ids(blob, kind):
        if not blob:
            return
        if isinstance(blob, str):
            blob = blob.encode()
        if kind in (3, 43):
            identifier = media_manifest._image_resource_id(blob.hex())
            if identifier:
                yield identifier
        else:
            yield from (value.decode().lower() for value in re.findall(rb"[0-9a-fA-F]{32}", blob))

    def _indexed_resource_ids(self, source, joins, record):
        connection = self.index.disk()
        if "resources" not in self.index.loaded:
            rows = source.execute('SELECT i.message_local_id, i.message_create_time, (i.message_local_type & 65535), '
                                  'CAST(i.message_svr_id AS TEXT), i.packed_info ' + joins, (self.chat["wxid"],))
            with connection:
                connection.executemany('INSERT INTO resources VALUES (?, ?, ?, ?, ?)',
                    ((str(local), created, kind, server, identifier) for local, created, kind, server, blob in rows
                     for identifier in self._parse_resource_ids(blob, kind)))
            self.index.loaded.add("resources")
        query = 'SELECT identifier FROM resources WHERE local_id=? AND created=? AND type=?'
        parameters = [str(record["local_id"]), record["timestamp"], int(record["type"])]
        if record["server_id"] != "0":
            query += ' AND server_id=?'
            parameters.append(record["server_id"])
        return list(dict.fromkeys(row[0] for row in connection.execute(query + ' ORDER BY rowid', parameters)))

    def _registered_paths(self, identifiers, table, category, *, forwarded=False):
        connection = self.index.source("hardlink/hardlink.db")
        if connection is None:
            return []
        if table not in self.link_columns:
            self.link_columns[table] = {row["name"] for row in connection.execute(f'PRAGMA table_info("{table}")')}
        columns = self.link_columns[table]
        if not columns:
            return []
        joins = (f'FROM "{table}" h JOIN dir2id d1 ON d1.rowid=h.dir1 JOIN dir2id d2 ON d2.rowid=h.dir2')
        match_md5 = forwarded and "md5" in columns
        scope = "forwarded-image-links" if forwarded else "image-links"
        use_index = table == "image_hardlink_info_v4" and self.index.frequent(scope, len(identifiers))
        if use_index:
            self._index_image_links(connection, joins, columns, forwarded)
        paths = []
        for identifier in identifiers:
            if use_index:
                match = "(prefix=? OR digest=?)" if match_md5 else "prefix=?"
            else:
                match = "lower(substr(h.file_name,1,32))=?"
                if match_md5:
                    match += " OR lower(h.md5)=?"
            parameters = [identifier, identifier] if match_md5 else [identifier]
            if use_index:
                if not forwarded:
                    match += " AND folder=?"
                    parameters.append(self.chat_folder)
                rows = self.index.disk().execute('SELECT name,folder,month FROM links WHERE ' + match +
                                                 ' ORDER BY rowid', parameters)
            else:
                rows = connection.execute('SELECT h.file_name,d1.username,d2.username ' + joins + ' WHERE ' + match,
                                          parameters)
            for filename, directory, month in rows:
                if any(not item or re.search(r"[/\\:\x00]", item) or item in (".", "..")
                       for item in (filename, directory, month)):
                    continue
                if category == "Img":
                    if not forwarded and directory != self.chat_folder:
                        continue
                    paths.append(self.account / "msg/attach" / directory / month / "Img" / filename)
                else:
                    paths.extend((self.account / "msg/file" / directory / month / filename,
                                  self.account / "msg/file" / directory / filename,
                                  self.account / "msg/file" / month / filename))
        return list(dict.fromkeys(paths))

    def _index_image_links(self, source, joins, columns, forwarded):
        loaded = self.index.loaded
        if "all-links" in loaded or (not forwarded and "chat-links" in loaded):
            return
        digest = "lower(h.md5)" if "md5" in columns else "NULL"
        query = 'SELECT lower(substr(h.file_name,1,32)), ' + digest + ', h.file_name,d1.username,d2.username ' + joins
        connection = self.index.disk()
        # Rebuild only when a forward requires the full registry, preserving its row order.
        query, parameters = (query, ()) if forwarded else (query + ' WHERE d1.username=?', (self.chat_folder,))
        with connection:
            connection.execute('DELETE FROM links')
            connection.executemany('INSERT INTO links VALUES (?, ?, ?, ?, ?)', source.execute(query, parameters))
        loaded.add("all-links" if forwarded else "chat-links")

    def _registered_image_paths(self, identifiers, forwarded):
        if not identifiers:
            return []
        try:
            return self._registered_paths(identifiers, "image_hardlink_info_v4", "Img", forwarded=forwarded)
        except (OSError, sqlite3.DatabaseError):
            return []

    def _image_paths(self, identifiers, forwarded, *, registered=None):
        if not identifiers:
            return []
        paths = self._registered_image_paths(identifiers, forwarded) if registered is None else list(registered)
        # Hardlink rows can be pruned while the actual files are still present.
        attach = self.account / "msg/attach"
        root = attach / self.chat_folder
        indexed = self.index.frequent("images", len(identifiers))
        indexed_global = forwarded and self.index.frequent("forwarded-images", len(identifiers))
        if indexed:
            self.index.scan("images", self.chat_folder, _image_dirs(root))
            if indexed_global and "forwarded-images" not in self.index.loaded:
                for chat_root in attach.glob("*/"):
                    self.index.scan("images", chat_root.name, _image_dirs(chat_root))
                self.index.loaded.add("forwarded-images")
        for identifier in identifiers:
            if indexed:
                paths.extend(self.index.files("images", identifier, owner=None if indexed_global else self.chat_folder))
            else:
                paths.extend(root.glob("*/Img/" + identifier + "*"))
            if forwarded and not indexed_global:
                paths.extend(attach.glob("*/*/Img/" + identifier + "*"))
        # Windows often registers only the original; its JPEG thumbnails are siblings.
        expanded = set(identifiers)
        for folder, identifier in dict.fromkeys((path.parent, path.stem.split("_", 1)[0]) for path in paths):
            if not HASH_PREFIX.fullmatch(identifier) or identifier.lower() in expanded:
                continue
            owner = folder.parents[1].name
            if indexed and (indexed_global or owner == self.chat_folder):
                paths.extend(path for path in self.index.files("images", identifier.lower(), owner=owner)
                             if path.parent == folder)
            else:
                paths.extend(folder.glob(identifier + "*"))
        return list(dict.fromkeys(paths))

    def image_asset(self, record):
        """Return the best saved image bytes and whether they are a preview."""
        identifiers = self._resource_ids(record)
        forwarded = record.get("_forwarded_item", False)
        original_ids, preview_ids = [], []
        for name, identifier in self._xml_media_ids(record):
            if "md5" in name:
                identifiers_by_kind = preview_ids if "thumb" in name else original_ids
                identifiers_by_kind.append(identifier)
        preview_ids = [key for key in dict.fromkeys(preview_ids) if key not in original_ids]
        originals = [key for key in dict.fromkeys(identifiers + original_ids) if key not in preview_ids]
        registered = self._registered_image_paths(originals, forwarded)
        checked = set()
        for path in registered:
            if path.stem.lower().endswith(("_t", "_thumb", "_h")):
                continue
            # These registered candidates also rank first in the complete search.
            data = self._read_image(path)
            if data:
                return data, False
            checked.add(path)
        paths = {path: path.stem.lower().endswith(("_t", "_thumb"))
                 for path in self._image_paths(originals, forwarded, registered=registered)}
        for path in self._image_paths(preview_ids, forwarded):
            paths.setdefault(path, True)
        for path in sorted(paths, key=lambda path: (paths[path], path.stem.lower().endswith("_h"))):
            if path in checked:
                continue
            data = self._read_image(path)
            if data:
                return data, paths[path]
        data = self.thumbnail(record)
        return (data, True) if data else None

    def image(self, record):
        asset = self.image_asset(record)
        return asset[0] if asset else None

    @staticmethod
    def _xml(record):
        raw = record.get("original_content", "")
        try:
            return ET.fromstring(raw[raw.find("<"):])
        except ET.ParseError:
            return None

    def _xml_media_ids(self, record):
        root = self._xml(record)
        if root is None:
            return
        for node in root.iter():
            for name, value in (*node.attrib.items(), (node.tag, node.text or "")):
                identifier = value.strip().lower()
                if re.fullmatch(r"[0-9a-f]{32}", identifier):
                    yield name.rsplit("}", 1)[-1].lower(), identifier

    def video_file(self, record):
        """Find a locally saved video file linked to this message."""
        xml_ids = list(self._xml_media_ids(record))
        preview_ids = {identifier for name, identifier in xml_ids if "thumb" in name}
        identifiers = [] if record.get("_forwarded_item") else self._resource_ids(record)
        identifiers.extend(identifier for name, identifier in xml_ids
                           if name == "dataid" or ("md5" in name and "thumb" not in name))
        identifiers = [identifier for identifier in dict.fromkeys(identifiers) if identifier not in preview_ids]
        for identifier, paths in self._video_paths(identifiers):
            for path in paths:
                if path.suffix.lower() not in VIDEO_SUFFIXES or path.stem.lower() not in (
                        identifier, identifier + "_h", identifier + "_raw"):
                    continue
                resolved = path.resolve()
                if resolved.is_relative_to(self.account_root) and _is_video_file(resolved):
                    return path
        return None

    def _video_paths(self, identifiers):
        if not identifiers:
            return
        root = self.account / "msg/video"
        indexed = self.index.frequent("videos", len(identifiers))
        if indexed:
            self.index.scan("videos", "", chain(root.glob("*/"), (root,)))
        for identifier in identifiers:
            paths = self.index.files("videos", identifier) if indexed else (
                *root.glob("*/" + identifier + "*"), *root.glob(identifier + "*"))
            yield identifier, paths

    def video(self, record):
        thumbnail = self.thumbnail(record)
        if thumbnail:
            return thumbnail
        identifiers = self._resource_ids(record)
        identifiers.extend(identifier for name, identifier in self._xml_media_ids(record) if "md5" in name)
        root = self.account / "msg/video"
        for identifier, paths in self._video_paths(dict.fromkeys(identifiers)):
            for extension in ("_thumb.", ".jpg", ".png"):
                for path in paths:
                    name = path.name.lower()
                    matches = name.startswith(identifier + extension) if extension == "_thumb." else name == identifier + extension
                    if path.parent == root or not matches:
                        continue
                    image = self._read_image(path)
                    if image:
                        return image
        return None

    def _wxgf(self, data):
        digest = hashlib.sha256(data).hexdigest()
        if digest in self.decoded_wxgf:
            return self.decoded_wxgf[digest]
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            return None
        folder = Path(self.temp.name) / digest
        folder.mkdir(exist_ok=True)
        try:
            subprocess.run([ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error",
                            "-threads", "1", "-f", "hevc", "-i", "pipe:0", "-frames:v", "8", str(folder / "%02d.png")],
                           input=data[4:], capture_output=True, timeout=30,
                           creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
            best, score = None, 0
            for path in sorted(folder.glob("*.png")):
                with Image.open(path) as image:
                    detail = sum(ImageStat.Stat(image.convert("RGB")).stddev)
                    if detail > score:
                        best, score = path, detail
            result = best.read_bytes() if best else None
        except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired):
            result = None
        self.decoded_wxgf[digest] = result
        return result

    @staticmethod
    def _sticker_frame(data):
        try:
            with Image.open(io.BytesIO(data)) as image:
                best, score = None, -1
                for frame in range(min(getattr(image, "n_frames", 1), 8)):
                    image.seek(frame)
                    candidate = image.convert("RGBA")
                    detail = sum(ImageStat.Stat(candidate.convert("RGB")).stddev)
                    if detail > score:
                        best, score = candidate.copy(), detail
                output = io.BytesIO()
                best.save(output, "PNG")
                return output.getvalue()
        except (OSError, ValueError, SyntaxError):
            return None

    def emoji(self, record):
        root = self._xml(record)
        if root is None:
            return None
        identifiers = []
        for node in root.iter():
            values = [value for name, value in node.attrib.items() if "md5" in name]
            if "md5" in node.tag:
                values.append(node.text or "")
            identifiers.extend(value.lower() for value in values if re.fullmatch(r"[0-9a-fA-F]{32}", value))
        for identifier in dict.fromkeys(identifiers):
            if identifier in self.decoded_stickers:
                if self.decoded_stickers[identifier]:
                    return self.decoded_stickers[identifier]
                continue
            paths = []
            for category in ("Persist", "PersistStore", "Thumb", "ThumbStore", "Temp"):
                paths.extend((self.account / "business/emoticon" / category / identifier[:2]).glob(identifier + "*"))
            paths.extend((self.account / "cache").glob("*/Emoticon/" + identifier[:2] + "/" + identifier + "*"))
            result = None
            for path in paths:
                if not path.is_file() or not path.resolve().is_relative_to(self.account.resolve()):
                    continue
                try:
                    data = path.read_bytes()
                except OSError:
                    continue
                result = self._sticker_frame(data)
                if not result and len(data) % 16 == 0:
                    for key in self.emoticon_keys:
                        try:
                            decoded = unpad(AES.new(key, AES.MODE_CBC, iv=key).decrypt(data), 16)
                        except ValueError:
                            continue
                        result = self._wxgf(decoded) if decoded.startswith(b"wxgf") else self._sticker_frame(decoded)
                        if result:
                            break
                if result:
                    break
            self.decoded_stickers[identifier] = result
            if result:
                return result
        return self.thumbnail(record)

    def thumbnail(self, record):
        identifiers = self._resource_ids(record)
        app = record.get("app", {})
        if app.get("thumb_url"):
            identifiers.append(hashlib.md5(app["thumb_url"].encode()).hexdigest())
        xml = self._xml(record)
        if xml is not None:
            for node in xml.iter():
                values = [(name, value) for name, value in node.attrib.items()]
                values.append((node.tag, node.text or ""))
                for name, value in values:
                    if "thumb" in name and "url" in name and value:
                        identifiers.append(hashlib.md5(value.encode()).hexdigest())
                    if "thumb" in name and "md5" in name and re.fullmatch(r"[0-9a-fA-F]{32}", value):
                        identifiers.append(value.lower())
        server_id = str(int(record["server_id"]) & ((1 << 64) - 1)) if str(record["server_id"]).lstrip("-").isdigit() else "0"
        if server_id != "0":
            identifiers.append(server_id)
        if not identifiers:
            return None
        identifiers = list(dict.fromkeys(identifiers))
        for path in self._thumbnail_paths(record, identifiers):
            data = self._read_image(path)
            if data:
                return data
        hashes = [identifier for identifier in identifiers if HASH_PREFIX.fullmatch(identifier)]
        if hashes:
            cache = self.account / "cache"
            indexed = self.index.frequent("http", len(hashes))
            if indexed:
                self.index.scan("http", "", cache.glob("*/HttpResource"))
            for identifier in hashes:
                paths = self.index.files("http", identifier.lower()) if indexed else cache.glob("*/HttpResource/" + identifier + "*")
                for path in paths:
                    data = self._read_image(path)
                    if data:
                        return data
        return None

    def _thumbnail_paths(self, record, identifiers):
        cache = self.account / "cache"
        month = datetime.fromtimestamp(record["timestamp"]).strftime("%Y-%m") if record.get("timestamp") else ""
        suffix = "Message/" + self.chat_folder + "/Thumb"
        preferred = cache / month / suffix
        if not self.index.frequent("thumbnails"):
            for root in dict.fromkeys((preferred, *cache.glob("*/" + suffix))):
                if not root.is_dir():
                    continue
                matches = [path for path in root.iterdir() if path.is_file() and
                           path.stem.split("_", 1)[0] in identifiers]
                yield from sorted(matches, key=lambda path: path.stat().st_size, reverse=True)
            return
        ungrouped = cache / suffix
        self.index.scan("thumbnails", "", chain(cache.glob("*/" + suffix), (ungrouped,)), thumbnails=True)
        matches = []
        for identifier in identifiers:
            for rowid, rank, folder, name in self.index.paths("thumbnails", identifier):
                root = Path(folder)
                if root == ungrouped and root != preferred:
                    continue
                path = root / name
                try:
                    matches.append((root != preferred, rank, -path.stat().st_size, rowid, path))
                except OSError:
                    continue
        for _, _, _, _, path in sorted(matches):
            yield path

    def _attachment(self, record):
        app = record["app"]
        name, digest = app.get("file_name", ""), app.get("file_md5", "").lower()
        paths = []
        index = self.engine.snapshot / "hardlink/hardlink.db"
        if re.fullmatch(r"[0-9a-f]{32}", digest) and index.is_file():
            with read_connection(index) as connection:
                rows = connection.execute('SELECT h.file_name,d1.username,d2.username '
                    'FROM file_hardlink_info_v4 h JOIN dir2id d1 ON d1.rowid=h.dir1 '
                    'JOIN dir2id d2 ON d2.rowid=h.dir2 WHERE lower(h.md5)=?', (digest,)).fetchall()
                for filename, directory, month in rows:
                    if any(re.search(r"[/\\:\x00]", item or "") or item in (".", "..")
                           for item in (filename, directory, month)):
                        continue
                    paths.extend((self.account / "msg/file" / directory / month / filename,
                                  self.account / "msg/file" / directory / filename,
                                  self.account / "msg/file" / month / filename))
        if name and Path(name).name == name:
            root = self.account / "msg/file"
            if root.is_dir():
                paths.extend(path for path in root.glob("*/*") if path.is_file() and path.name == name)
                paths.append(root / name)
        existing = [path for path in dict.fromkeys(paths)
                    if path.resolve().is_relative_to(self.account.resolve()) and path.is_file()]
        if digest:
            for path in existing:
                checksum = hashlib.md5()
                with path.open("rb") as handle:
                    for block in iter(lambda: handle.read(1024 * 1024), b""):
                        checksum.update(block)
                if checksum.hexdigest() == digest:
                    return path
            return None
        return existing[0] if len(existing) == 1 else None

    @staticmethod
    def _pdf_cover(path):
        try:
            with pymupdf.open(path) as document:
                if document.page_count and not document.needs_pass:
                    return document[0].get_pixmap(matrix=pymupdf.Matrix(1.4, 1.4), alpha=False).tobytes("png")
        except (RuntimeError, ValueError):
            pass
        return None

    def _office_cover(self, path):
        suffix = path.suffix.lower()
        kind = ("Word" if suffix in (".doc", ".docx", ".rtf", ".odt") else
                "PowerPoint" if suffix in (".ppt", ".pptx") else
                "Excel" if suffix in (".xls", ".xlsx") else None)
        if not kind:
            return None
        document = None
        try:
            import pythoncom
            import win32com.client
            if not self.com_initialized:
                pythoncom.CoInitialize()
                self.com_initialized = True
            if kind not in self.office:
                application = win32com.client.DispatchEx(kind + ".Application")
                collection = {"Word": "Documents", "PowerPoint": "Presentations", "Excel": "Workbooks"}[kind]
                if getattr(application, collection).Count:
                    return None
                self.office[kind] = application
                application.AutomationSecurity = 3
                if kind != "PowerPoint":
                    application.Visible = False
                    application.DisplayAlerts = False if kind == "Excel" else 0
            application = self.office[kind]
            output = Path(self.temp.name) / (hashlib.sha256(str(path).encode()).hexdigest() + ".pdf")
            if kind == "Word":
                document = application.Documents.Open(str(path), ReadOnly=True, AddToRecentFiles=False,
                                                       Visible=False, ConfirmConversions=False)
                document.ExportAsFixedFormat(str(output), 17, OpenAfterExport=False, Range=3, From=1, To=1)
            elif kind == "Excel":
                document = application.Workbooks.Open(str(path), UpdateLinks=0, ReadOnly=True)
                document.Worksheets(1).ExportAsFixedFormat(0, str(output), From=1, To=1, OpenAfterPublish=False)
            else:
                document = application.Presentations.Open(str(path), ReadOnly=-1, Untitled=0, WithWindow=0)
                png = output.with_suffix(".png")
                height = max(1, int(1100 * document.PageSetup.SlideHeight / document.PageSetup.SlideWidth))
                document.Slides(1).Export(str(png), "PNG", 1100, height)
                return png.read_bytes()
            return self._pdf_cover(output)
        except Exception:
            return None
        finally:
            if document is not None:
                try:
                    document.Close() if kind == "PowerPoint" else document.Close(False)
                except Exception:
                    pass

    def cover(self, record):
        thumbnail = self.thumbnail(record)
        if thumbnail:
            return thumbnail
        if record.get("app", {}).get("kind") != "file":
            return None
        path = self._attachment(record)
        if not path:
            return None
        if path.suffix.lower() == ".pdf":
            return self._pdf_cover(path)
        if path.suffix.lower() in (".docx", ".pptx", ".xlsx"):
            try:
                with zipfile.ZipFile(path) as archive:
                    for name in ("docProps/thumbnail.jpeg", "docProps/thumbnail.jpg", "docProps/thumbnail.png"):
                        if name in archive.namelist():
                            preview = decode_image(archive.read(name))
                            if preview:
                                return preview
            except (OSError, ValueError, zipfile.BadZipFile):
                pass
        return self._office_cover(path)
