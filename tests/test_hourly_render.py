import pytest

from wechat_exporter import txt_export


def test_txt_hour_markers_restart_after_year_split(tmp_path, monkeypatch):
    monkeypatch.setattr(txt_export, "YEAR_SPLIT_THRESHOLD", 2)
    data = [("2024-12-31 23:40:12", "前一年的正文\n第二行"),
            ("2024-12-31 23:59:59", "前一年的下一条"),
            ("2025-01-01 00:08:31", "新年的正文"),
            ("2025-01-01 03:12:01", "三个小时后")]
    records = ({"time": time, "sender_name": "合成成员", "content": content} for time, content in data)
    files = txt_export.write_txt_files(tmp_path, tmp_path / "朋友.txt", records, "",
                                     include_time=True, include_sender=True, hourly_timestamps=True)
    assert [(target.name, count) for _, target, count in files] == [("朋友_2024.txt", 2), ("朋友_2025.txt", 2)]
    previous, following = [path.read_text(encoding="utf-8").splitlines() for path, _, _ in files]
    assert previous == ["", "[2024-12-31 23:00]", "[合成成员] 前一年的正文", "第二行", "[合成成员] 前一年的下一条"]
    assert following == ["", "[2025-01-01 00:00]", "[合成成员] 新年的正文", "[2025-01-01 03:00]", "[合成成员] 三个小时后"]


@pytest.mark.parametrize(("include_time", "hourly_timestamps", "expected"),
                         [(True, True, ["[2025-01-02 09:00]", "已知时间"]),
                          (False, True, ["已知时间"]),
                          (True, False, ["[2025-01-02 09:31:59] 已知时间"])])
def test_txt_hour_markers_require_known_time_and_respect_time_setting(tmp_path, include_time, hourly_timestamps, expected):
    records = [{"time": "2025-01-02 09:31:59", "content": "已知时间"},
               {"content": "无时间字段"},
               {"time": "2025-01-02", "content": "只有日期"}]
    (path, _, count), = txt_export.write_txt_files(tmp_path, tmp_path / "朋友.txt", records, "",
                                                  include_time=include_time, include_sender=False,
                                                  hourly_timestamps=hourly_timestamps)
    date_only = "[2025-01-02] 只有日期" if include_time and not hourly_timestamps else "只有日期"
    assert count == 3
    assert path.read_text(encoding="utf-8").splitlines() == ["", *expected, "无时间字段", date_only]
