from datetime import datetime
import json
from pathlib import Path

import pytest

from test_desktop_backend import engine
from test_forwarded_export import _card, _feed, _item
from wechat_exporter.backend import sha256_file


DECEMBER = int(datetime(2024, 12, 31, 23, 59, 59).timestamp())
JANUARY = int(datetime(2025, 1, 1).timestamp())


def test_5000_outer_messages_keep_one_txt_even_with_forwarded_children(engine, tmp_path):
    rows = [(DECEMBER, 1, 2, "旧年")] * 4999
    rows.append((JANUARY, 49, 2, _card([_item("内层一"), _item("内层二")])))
    chat = _feed(engine, rows)
    output = tmp_path / "记录.txt"
    result = engine.export(chat, output, "txt")
    package = Path(result["export_directory"])
    body_path = package / "聊天正文" / output.name
    assert result["paths"] == [str(body_path)] and not result["split_by_year"]
    assert result["count"] == 5000 and result["forwarded_count"] == 1
    body = body_path.read_text("utf-8")
    assert body.count("旧年") == 4999 and "[合并转发 0001]" in body
    detail = result["forwarded_files"][0]["file"]
    assert "../" + detail in body and (package / detail).is_file()


def test_5001_writes_only_yearly_bodies_with_valid_hashes_and_references(engine, tmp_path):
    chat = _feed(engine, [(DECEMBER, 1, 2, "前一年的正文\n第二行")] * 4999 +
                 [(JANUARY, 1, 2, "新年的正文"), (JANUARY, 49, 2, _card([_item("转发正文")]))])
    output = tmp_path / "记录.txt"
    result = engine.export(chat, output, "txt", include_time=False, include_sender=False, include_title=False)
    one, two = map(Path, result["paths"])
    assert [one.name, two.name] == ["记录_2024.txt", "记录_2025.txt"]
    assert not output.exists() and result["split_by_year"] and result["path"] == str(one)
    assert one.read_text("utf-8").count("前一年的正文\n第二行") == 4999
    later = two.read_text("utf-8")
    assert "前一年的正文" not in later and later.startswith("\n新年的正文\n")
    package = Path(result["export_directory"])
    assert (package / result["forwarded_files"][0]["file"]).is_file()
    assert "../" + result["forwarded_files"][0]["file"] in later
    manifest = json.loads(Path(result["manifest"]).read_text("utf-8"))
    assert [(item["file"], item["count"], item["sha256"]) for item in manifest["files"]] == [
        ("聊天正文/" + one.name, 4999, sha256_file(one)), ("聊天正文/" + two.name, 2, sha256_file(two))]
    assert manifest["count"] == 5001


def test_single_year_and_sender_filter_use_actual_export_count(engine, tmp_path):
    chat = _feed(engine, [(JANUARY, 1, 2, "他人发言")] * 5000 + [(JANUARY, 1, 1, "自己发言")])
    full = engine.export(chat, tmp_path / "全部.txt", "txt")
    assert full["split_by_year"] and full["paths"] == [str(tmp_path / "全部/聊天正文/全部_2025.txt")]
    filtered = engine.export(chat, tmp_path / "筛选.txt", "txt", sender_ids=["wxid_peer"])
    assert filtered["count"] == 5000 and filtered["paths"] == [str(tmp_path / "筛选/聊天正文/筛选.txt")]
    assert not filtered["split_by_year"]


def test_collision_on_later_year_keeps_previous_file_and_publishes_nothing(engine, tmp_path):
    chat = _feed(engine, [(DECEMBER, 1, 2, "消息")] * 5000 + [(JANUARY, 1, 2, "最后一条")])
    existing = tmp_path / "记录/聊天正文/记录_2025.txt"
    existing.parent.mkdir(parents=True)
    existing.write_text("保留", encoding="utf-8")
    with pytest.raises(FileExistsError):
        engine.export(chat, tmp_path / "记录.txt", "txt")
    assert existing.read_text("utf-8") == "保留"
    assert not (existing.parent / "记录_2024.txt").exists()
    assert not (tmp_path / "记录/记录.txt.manifest.json").exists()
    assert not list(tmp_path.glob(".wechat-export-*"))
