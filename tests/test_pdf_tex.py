"""Exercise actual XeLaTeX output with synthetic, potentially hostile chat text."""
import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pymupdf
import pytest

from wechat_exporter import backend, pdf_export, self_check


@pytest.fixture
def pdf_engine(tmp_path):
    try:
        pdf_export.pdf_tools()
        pdf_export.chinese_font()
    except RuntimeError as error:
        pytest.skip(str(error))
    work = tmp_path / "work"
    work.mkdir()
    return SimpleNamespace(data_dir=work, snapshot=work / "snapshot",
                           settings={"account": "synthetic", "source_root": str(tmp_path / "source")})


def _render(engine, output, content):
    pdf_export.write_pdf(output, [{"type": "1", "content": content}], engine,
                         {"wxid": "synthetic", "name": "合成测试"}, "",
                         include_time=False, include_sender=False)
    return pymupdf.open(output)


def test_tex_commands_are_literal_and_cannot_read_a_neighbor_file(pdf_engine, tmp_path):
    secret = "SYNTHETIC_FILE_MUST_NOT_BE_INCLUDED"
    (pdf_engine.data_dir / "injection-secret.txt").write_text(secret, encoding="utf-8")
    lines = [r"\input{../injection-secret.txt}", r"\def\Injected{ALTERED}\Injected",
             r"\end{document}TRUNCATION_MARKER", "最终正文必须保留"]
    with _render(pdf_engine, tmp_path / "injection.pdf", "\n".join(lines)) as document:
        rendered = "".join(page.get_text() for page in document)
        compact = "".join(rendered.split())
        assert secret not in rendered
        assert all("".join(line.split()) in compact for line in lines)


def test_tex_special_characters_chinese_emoji_and_windows_paths_survive(pdf_engine, tmp_path):
    text = ("中文字符 😀 ↩\n"
            + r"% # _ & $ ^ ~ { } \ <b>literal</b>" + "\n"
            + r"C:\synthetic\folder_name\a&b.txt" + "\n"
            + "https://example.invalid/" + "long_segment_" * 18 + "?a=1&b=2%20")
    with _render(pdf_engine, tmp_path / "characters.pdf", text) as document:
        rendered = "".join(page.get_text() for page in document)
        assert "".join(rendered.split()) == "".join(text.split())
        for page in document:
            assert all(-1 <= block[0] < block[2] <= page.rect.width + 1
                       for block in page.get_text("blocks"))


def test_pdf_preserves_explicit_newlines_and_blank_line_spacing(pdf_engine, tmp_path):
    with _render(pdf_engine, tmp_path / "newlines.pdf", "FIRST_LINE\r\n\r\nSECOND_LINE\rTHIRD_LINE") as document:
        positions = {word[4]: word[1] for page in document for word in page.get_text("words")}
        assert positions["FIRST_LINE"] < positions["SECOND_LINE"] < positions["THIRD_LINE"]
        blank_gap = positions["SECOND_LINE"] - positions["FIRST_LINE"]
        normal_gap = positions["THIRD_LINE"] - positions["SECOND_LINE"]
        assert blank_gap >= normal_gap * 1.6


def test_self_check_uses_only_synthetic_accounts_and_works_without_stdout(tmp_path):
    destination = tmp_path / "self-check"
    # The executable starts in a fresh process. Avoid creating another Tcl
    # interpreter after the GUI test module has finalized its shared Tk root.
    script = r'''
import os
from pathlib import Path
import sys
import frida
from wechat_exporter import backend, media
from app import main
destination = Path(sys.argv[1])
original_seeds = media.account_seeds
def forbidden(*args, **kwargs):
    raise AssertionError("Self-check must not construct an Engine or connect to WeChat")
def synthetic_seeds():
    assert Path(os.environ["APPDATA"]) == destination / "synthetic-appdata"
    return original_seeds()
backend.Engine.__init__ = forbidden
frida.get_local_device = forbidden
media.account_seeds = synthetic_seeds
os.environ["APPDATA"] = "original-appdata-must-not-be-read"
sys.stdout = sys.stderr = None
result = main(["--self-check", str(destination)])
assert os.environ["APPDATA"] == "original-appdata-must-not-be-read"
raise SystemExit(result)
'''
    completed = subprocess.run([sys.executable, "-c", script, str(destination)],
                               cwd=Path(__file__).resolve().parents[1], capture_output=True, timeout=120)
    assert completed.returncode == 0, completed.stderr.decode(errors="replace")
    report = json.loads((destination / "report.json").read_text(encoding="utf-8"))
    assert report["ok"] and report["synthetic_only"]
    assert all(check["ok"] for check in report["checks"].values())
    assert report["checks"]["pdf"]["embedded_images"] >= 2
    assert Path(report["checks"]["ffmpeg"]["detail"]["path"]).is_file()
    assert report["checks"]["ffmpeg"]["detail"]["version"].startswith("ffmpeg version")
    assert report["checks"]["pdf"]["media"]["emojis"] == 1
    assert (destination / "synthetic.txt").is_file()
    assert not list(destination.rglob("key_windows.txt"))


def test_self_check_failure_is_reported_and_existing_outputs_are_never_overwritten(tmp_path, monkeypatch):
    destination = tmp_path / "failed-self-check"
    monkeypatch.setattr(self_check, "_imports", lambda: {})
    monkeypatch.setattr(self_check, "_tk", lambda: {})
    def fail(*_args):
        raise RuntimeError("synthetic PDF failure")
    monkeypatch.setattr(self_check, "_samples", fail)
    assert self_check.run(destination) == 1
    report = json.loads((destination / "report.json").read_text(encoding="utf-8"))
    assert not report["ok"]
    assert "synthetic PDF failure" in report["checks"]["samples"]["error"]
    original = (destination / "report.json").read_bytes()
    monkeypatch.setattr(sys, "stderr", None)
    assert self_check.run(destination) == 2
    assert (destination / "report.json").read_bytes() == original
