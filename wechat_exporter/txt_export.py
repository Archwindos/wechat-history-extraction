"""Write the main TXT transcript, splitting large selections by local message year."""
from itertools import groupby
import os
import shutil

from .forwarded_export import display_record, with_hour_markers


YEAR_SPLIT_THRESHOLD = 5000


def _message_year(record):
    # The reader supplies local time even when the user hides timestamps in the text.
    year = (record.get("time") or "").partition("-")[0]
    return year if len(year) == 4 and year.isdecimal() else "年份未知"


def write_txt_files(staging, output, records, header, *, include_time, include_sender, hourly_timestamps=False):
    prefix = (header + "\n").encode("utf-8")
    segments = []
    hourly_timestamps = include_time and hourly_timestamps
    include_message_time = include_time and not hourly_timestamps
    marked = with_hour_markers(records, hourly_timestamps)
    for year, group in groupby(marked, key=lambda entry: _message_year(entry[1])):
        path = staging / f"body-{len(segments)}.txt"
        count = 0
        with path.open("xb") as handle:
            handle.write(prefix)
            for marker, record in group:
                text = display_record(record, include_message_time, include_sender, hour_marker=marker)
                handle.write((text + "\n").encode("utf-8"))
                count += 1
        segments.append((year, path, count))

    if not segments:
        path = staging / "body-empty.txt"
        path.write_bytes(prefix)
        return [(path, output, 0)]

    split = sum(count for _, _, count in segments) > YEAR_SPLIT_THRESHOLD
    destinations = {}
    for year, path, count in segments:
        target = output.with_name(f"{output.stem}_{year}{output.suffix}") if split else output
        destinations.setdefault(target, []).append((path, count))

    files = []
    for target, chunks in destinations.items():
        first = chunks[0][0]
        with first.open("ab") as handle:
            for path, _ in chunks[1:]:
                with path.open("rb") as fragment:
                    fragment.seek(len(prefix))
                    shutil.copyfileobj(fragment, handle)
            handle.flush()
            os.fsync(handle.fileno())
        files.append((first, target, sum(count for _, count in chunks)))
    return files
