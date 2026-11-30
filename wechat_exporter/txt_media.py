"""Stage numbered local image and video files for a TXT export."""
import io
from pathlib import Path
import shutil
import sqlite3

from PIL import Image

from .media import LocalMedia


def _local_lookup(lookup, record):
    try:
        return lookup(record)
    except (OSError, ValueError, sqlite3.DatabaseError, Image.DecompressionBombError):
        return None


def _image_suffix(data):
    with Image.open(io.BytesIO(data)) as image:
        preferred = {"JPEG": ".jpg", "PNG": ".png", "TIFF": ".tif", "JPEG2000": ".jp2"}
        return preferred.get(image.format) or next(
            (suffix for suffix, format_ in Image.registered_extensions().items()
             if format_ == image.format), None)


class TxtMediaWriter:
    def __init__(self, package, engine, chat, *, export_originals=True):
        self.package = Path(package)
        self.engine, self.chat = engine, chat
        self.export_originals = export_originals
        self._media = None
        self._number = 0
        self.counts = {f"{kind}_{status}": 0 for kind in ("images", "videos")
                       for status in ("saved", "preview", "missing")}
        if not export_originals:
            self.counts.update(images_skipped=0, videos_skipped=0)

    def close(self):
        if self._media is not None:
            self._media.close()
            self._media = None

    def annotate(self, record):
        kind = record.get("type")
        if kind not in ("3", "43"):
            return record
        self._number += 1
        number = f"{self._number:04d}"
        item, label = ("images", "图片") if kind == "3" else ("videos", "视频")
        if not self.export_originals:
            self.counts[f"{item}_skipped"] += 1
            return self._annotated(record, label, number, "未导出", "skipped")

        if self._media is None:
            self._media = LocalMedia(self.engine, self.chat, temp_dir=self.package)
        source = _local_lookup(self._media.video_file, record) if kind == "43" else None
        destination = None
        if source is not None:
            status = "saved"
            destination = self.package / "视频" / (number + source.suffix.lower())
            shutil.copyfile(source, destination)
        else:
            if kind == "3":
                asset = _local_lookup(self._media.image_asset, record)
                data, preview = asset if asset is not None else (None, False)
            else:
                data = _local_lookup(self._media.video, record)
                preview = True
            suffix = _image_suffix(data) if data else None
            status = "missing"
            if suffix is not None:
                status = "preview" if preview else "saved"
                destination = self.package / "图片" / (number + suffix)
                with destination.open("xb") as handle:
                    handle.write(data)

        self.counts[f"{item}_{status}"] += 1
        if destination is None:
            detail = f"本机未找到可导出的{label}文件"
        else:
            reference = "../" + destination.relative_to(self.package).as_posix()
            if status == "preview":
                preview_notice = "仅有本地预览图" if kind == "3" else "本机未找到视频文件，仅有本地预览图"
                detail = f"{preview_notice} {reference}"
            else:
                detail = reference
        return self._annotated(record, label, number, detail, status)

    @staticmethod
    def _annotated(record, label, number, detail, status):
        content = f"[{label} {number}] {detail}"
        caption = record.get("content", "")
        if caption and caption != f"[{label}]":
            content += "\n" + caption
        return {**record, "content": content, "media_status": status}
