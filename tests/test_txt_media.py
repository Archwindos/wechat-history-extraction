"""Media export acceptance using only synthetic files and database rows."""
from collections import Counter
from contextlib import contextmanager
from datetime import datetime
import glob
import hashlib
import os
from pathlib import Path
import sqlite3
import subprocess

import imageio_ffmpeg
from PIL import Image

from test_desktop_backend import engine
from test_forwarded_export import _card, _feed, _item, _record
from wechat_exporter import media, txt_export, txt_media


def _image(path, format_, color):
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (16, 16), color).save(path, format_)
    return path


def _video(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run([imageio_ffmpeg.get_ffmpeg_exe(), "-v", "error", "-nostdin", "-f", "lavfi",
                    "-i", "color=c=red:s=16x16:r=5", "-frames:v", "2", "-c:v", "mpeg4", str(path)],
                   check=True, timeout=20)
    return path


def _register_image(engine, chat, identifier, stamp):
    with sqlite3.connect(engine.snapshot / "message/message_resource.db") as connection:
        connection.execute("CREATE TABLE ChatName2Id(user_name TEXT)")
        connection.execute("INSERT INTO ChatName2Id VALUES (?)", (chat["wxid"],))
        connection.execute("CREATE TABLE MessageResourceInfo(chat_id INTEGER,message_local_id INTEGER,"
                           "message_svr_id INTEGER,message_create_time INTEGER,message_local_type INTEGER,packed_info BLOB)")
        connection.execute("INSERT INTO MessageResourceInfo VALUES (1,100,10000,?,3,?)",
                           (stamp, b"\x12\x22\x0a\x20" + identifier.encode()))


def test_txt_media_keeps_numbering_across_years_and_nested_forward_details(engine, tmp_path, monkeypatch):
    monkeypatch.setattr(txt_export, "YEAR_SPLIT_THRESHOLD", 2)
    engine.settings["source_root"] = str(tmp_path / "source")
    account = tmp_path / "source" / engine.settings["account"]
    older = int(datetime(2025, 12, 31, 12).timestamp())
    newer = int(datetime(2026, 1, 1, 12).timestamp())
    image_id, video_id, preview_id, inner_video_id, spoof_id = (character * 32 for character in "abcde")

    nested_video = _item("内层视频说明", datatype=4, extra=f"<fullmd5>{inner_video_id}</fullmd5>")
    nested = _item("", index=2, datatype=17,
                   extra="<recordxml>" + _record([nested_video]) + "</recordxml>")
    image_preview = _item("", datatype=2, extra=f"<thumbfullmd5>{preview_id}</thumbfullmd5>")
    chat = _feed(engine, [(older, 3, 2, "<msg><img/></msg>"),
                          (newer, 43, 2, f'<msg><videomsg md5="{video_id}"/></msg>'),
                          (newer + 1, 49, 2, _card([image_preview, nested])),
                          (newer + 2, 43, 2, f'<msg><videomsg md5="{spoof_id}"/></msg>'),
                          (newer + 3, 3, 2, "<msg><img/></msg>")])
    _register_image(engine, chat, image_id, older)

    chat_folder = hashlib.md5(chat["wxid"].encode()).hexdigest()
    original_image = _image(account / "msg/attach" / chat_folder / "2025-12/Img" / f"{image_id}.dat",
                            "PNG", "green")
    preview_image = _image(account / "msg/attach" / ("f" * 32) / "2026-01/Img" / f"{preview_id}.dat",
                           "JPEG", "blue")
    videos = account / "msg/video/2026-01"
    original_video = _video(videos / f"{video_id}.mp4")
    inner_video = _video(videos / f"{inner_video_id}.mp4")
    _image(videos / f"{spoof_id}.mp4", "JPEG", "yellow")
    video_preview = _image(videos / f"{spoof_id}_thumb.jpg", "JPEG", "red")

    result = engine.export(chat, tmp_path / "聊天.txt", "txt", include_time=False)
    package = Path(result["export_directory"])
    old_body, new_body = (Path(path).relative_to(package) for path in result["paths"])
    assert result["split_by_year"] and old_body.stem.endswith("_2025") and new_body.stem.endswith("_2026")
    assert old_body.parent == new_body.parent == Path("聊天正文")
    outer_detail, inner_detail = [Path(entry["file"]) for entry in result["forwarded_files"]]
    assert outer_detail.parent == inner_detail.parent == Path("转发消息")
    assert Path(result["image_directory"]) == package / "图片"
    assert Path(result["video_directory"]) == package / "视频"

    moved = package.rename(tmp_path / "搬动后的导出")
    for document, label, relative, original_path in (
        (old_body, "[图片 0001]", "../图片/0001.png", original_image),
        (new_body, "[视频 0002]", "../视频/0002.mp4", original_video),
        (outer_detail, "[图片 0003] 仅有本地预览图", "../图片/0003.jpg", preview_image),
        (inner_detail, "[视频 0004]", "../视频/0004.mp4", inner_video),
        (new_body, "[视频 0005] 本机未找到视频文件，仅有本地预览图", "../图片/0005.jpg", video_preview),
    ):
        assert f"{label} {relative}" in (moved / document).read_text(encoding="utf-8")
        assert (moved / document.parent / relative).read_bytes() == original_path.read_bytes()
    assert "内层视频说明" in (moved / inner_detail).read_text(encoding="utf-8")
    assert "[图片 0006] 本机未找到可导出的图片文件" in (moved / new_body).read_text(encoding="utf-8")
    assert sorted(path.name for path in (moved / "图片").iterdir()) == ["0001.png", "0003.jpg", "0005.jpg"]
    assert sorted(path.name for path in (moved / "视频").iterdir()) == ["0002.mp4", "0004.mp4"]
    assert result["media"] == {"images_saved": 1, "images_preview": 1, "images_missing": 1,
                               "videos_saved": 2, "videos_preview": 1, "videos_missing": 0}


def test_txt_missing_media_leaves_classified_directories_empty(engine, tmp_path):
    digest = "a" * 32
    engine.settings["source_root"] = str(tmp_path / "source")
    root = tmp_path / "source" / engine.settings["account"] / "msg/video/2026-01"
    root.mkdir(parents=True)
    subprocess.run([imageio_ffmpeg.get_ffmpeg_exe(), "-v", "error", "-nostdin", "-f", "lavfi", "-i", "anullsrc",
                    "-t", "0.1", "-c:a", "aac", str(root / f"{digest}.mp4")], check=True, timeout=20)
    stamp = int(datetime(2026, 1, 1, 12).timestamp())
    chat = _feed(engine, [(stamp, 43, 2, f'<msg><videomsg md5="{digest}"/></msg>')])

    result = engine.export(chat, tmp_path / "missing.txt", "txt")
    assert "[视频 0001] 本机未找到可导出的视频文件" in Path(result["path"]).read_text(encoding="utf-8")
    assert result["media"]["videos_missing"] == 1
    assert not list(Path(result["image_directory"]).iterdir())
    assert not list(Path(result["video_directory"]).iterdir())


def test_plain_media_can_match_xml_when_resource_index_is_unavailable(engine, tmp_path):
    engine.settings["source_root"] = str(tmp_path / "source")
    account = tmp_path / "source" / engine.settings["account"]
    full_id, preview_id, preview_only_id, video_id = (character * 32 for character in "abcd")
    stamp = int(datetime(2026, 1, 1, 12).timestamp())
    chat = _feed(engine, [(stamp, 3, 2, f'<msg><img thumbmd5="{preview_id}" rawmd5="{full_id}"/></msg>'),
                          (stamp + 1, 3, 2, f'<msg><img thumbmd5="{preview_only_id}"/></msg>'),
                          (stamp + 2, 43, 2, f'<msg><videomsg md5="{video_id}"/></msg>')])
    # An older or incomplete snapshot can have the resource file without the index tables.
    with sqlite3.connect(engine.snapshot / "message/message_resource.db") as connection:
        connection.execute("CREATE TABLE UnsupportedResources(dummy INTEGER)")

    chat_folder = hashlib.md5(chat["wxid"].encode()).hexdigest()
    images = account / "msg/attach" / chat_folder / "2026-01/Img"
    full = _image(images / f"{full_id}.dat", "PNG", "green")
    _image(images / f"{preview_id}.dat", "JPEG", "blue")
    preview_only = _image(images / f"{preview_only_id}.dat", "JPEG", "yellow")
    video = _video(account / "msg/video/2026-01" / f"{video_id}.mp4")

    result = engine.export(chat, tmp_path / "xml.txt", "txt")
    body = Path(result["path"]).read_text(encoding="utf-8")
    assert "[图片 0001] ../图片/0001.png" in body
    assert "[图片 0002] 仅有本地预览图 ../图片/0002.jpg" in body
    assert "[视频 0003] ../视频/0003.mp4" in body
    images = Path(result["image_directory"])
    assert (images / "0001.png").read_bytes() == full.read_bytes()
    assert (images / "0002.jpg").read_bytes() == preview_only.read_bytes()
    assert (Path(result["video_directory"]) / "0003.mp4").read_bytes() == video.read_bytes()


def test_disabling_media_preserves_numbering_without_accessing_media(engine, tmp_path, monkeypatch):
    stamp = int(datetime(2026, 1, 1, 12).timestamp())
    forwarded = _card([_item("视频说明", datatype=4)])
    chat = _feed(engine, [(stamp, 3, 2, "<msg><img/></msg>"), (stamp + 1, 49, 2, forwarded),
                          (stamp + 2, 43, 2, "<msg><videomsg/></msg>")])

    def fail(*args, **kwargs):
        raise AssertionError("media access is disabled")

    monkeypatch.setattr(txt_media, "LocalMedia", fail)
    result = engine.export(chat, tmp_path / "skipped.txt", "txt", export_originals=False)
    body = Path(result["path"]).read_text(encoding="utf-8")
    detail, = result["forwarded_files"]
    forward = (Path(result["export_directory"]) / detail["file"]).read_text(encoding="utf-8")
    assert "[图片 0001] 未导出" in body and "[视频 0003] 未导出" in body
    assert "[视频 0002] 未导出\n视频说明" in forward
    assert result["media"]["images_missing"] == result["media"]["videos_missing"] == 0
    assert (result["media"]["images_skipped"], result["media"]["videos_skipped"]) == (1, 2)
    assert not list(Path(result["image_directory"]).iterdir())
    assert not list(Path(result["video_directory"]).iterdir())


def test_frequent_lookups_index_one_chat_without_rescanning(engine, tmp_path, monkeypatch):
    chat = engine.list_chats()[0]
    engine.settings["source_root"] = str(tmp_path / "source")
    attach = tmp_path / "source" / engine.settings["account"] / "msg/attach"
    folder = hashlib.md5(chat["wxid"].encode()).hexdigest()
    image_dir = attach / folder / "2026-01/Img"
    other_dir = attach / ("a" * 32) / "2026-01/Img"
    image_dir.mkdir(parents=True)
    other_dir.mkdir(parents=True)
    ids = [hashlib.md5(str(number).encode()).hexdigest() for number in range(60)]
    for identifier in ids:
        (image_dir / (identifier + ".dat")).touch()
    forward_id = "f" * 32
    registered_forward = other_dir / "existing-forward.dat"
    registered_forward.touch()
    resource_path = engine.snapshot / "message/message_resource.db"
    with sqlite3.connect(resource_path) as connection:
        connection.execute("CREATE TABLE ChatName2Id(user_name TEXT)")
        connection.execute("INSERT INTO ChatName2Id VALUES (?)", (chat["wxid"],))
        connection.execute("CREATE TABLE MessageResourceInfo(chat_id INTEGER,message_local_id INTEGER,"
                           "message_svr_id INTEGER,message_create_time INTEGER,message_local_type INTEGER,packed_info BLOB)")
        connection.executemany("INSERT INTO MessageResourceInfo VALUES (1,?,8,100,3,?)",
                               ((i, b"\x12\x22\x0a\x20" + identifier.encode()) for i, identifier in enumerate(ids)))
    link_path = engine.snapshot / "hardlink/hardlink.db"
    link_path.parent.mkdir()
    with sqlite3.connect(link_path) as connection:
        connection.execute("CREATE TABLE dir2id(username TEXT)")
        connection.executemany("INSERT INTO dir2id VALUES (?)", [(folder,), ("2026-01",), (other_dir.parents[1].name,)])
        connection.execute("CREATE TABLE image_hardlink_info_v4(file_name TEXT, md5 TEXT, dir1 INTEGER, dir2 INTEGER)")
        connection.executemany("INSERT INTO image_hardlink_info_v4 VALUES (?,?,1,2)",
                               ((identifier + ".dat", identifier) for identifier in ids))
        connection.execute("INSERT INTO image_hardlink_info_v4 VALUES (?,?,3,2)", (registered_forward.name, forward_id))

    directory_scans, opens, selects = Counter(), Counter(), Counter()
    list_directory, open_source = os.scandir, media.read_connection

    def scan(path=None):
        if isinstance(path, (str, os.PathLike)):
            directory_scans[Path(path)] += 1
        return list_directory(path)

    @contextmanager
    def connect(path):
        opens[path] += 1
        with open_source(path) as connection:
            def count(statement):
                if statement.startswith("SELECT "):
                    selects[path] += 1

            connection.set_trace_callback(count)
            yield connection

    monkeypatch.setattr(media.os, "scandir", scan)
    if hasattr(glob, "_StringGlobber"):
        monkeypatch.setattr(glob._StringGlobber, "scandir", staticmethod(scan))
    monkeypatch.setattr(media, "read_connection", connect)
    reader = media.LocalMedia(engine, chat)
    try:
        for i, identifier in enumerate(ids):
            record = dict(local_id=str(i), server_id="8", timestamp=100, type="3")
            assert reader._resource_ids(record) == [identifier]
            assert reader._image_paths([identifier], False) == [image_dir / (identifier + ".dat")]
            if i == 0:
                assert reader.index.db is None
        assert opens == {resource_path: 1, link_path: 1}
        assert selects == {resource_path: media.DIRECT_LOOKUPS + 1, link_path: media.DIRECT_LOOKUPS + 1}
        assert directory_scans[image_dir] <= media.DIRECT_LOOKUPS + 1
        assert directory_scans[attach] == directory_scans[other_dir] == 0

        for _ in range(12):
            assert reader._image_paths([forward_id], True) == [registered_forward]
        assert selects[link_path] == 2 * (media.DIRECT_LOOKUPS + 1)
        assert directory_scans[other_dir] <= media.DIRECT_LOOKUPS + 1
    finally:
        reader.close()
    assert not Path(reader.temp.name).exists()
