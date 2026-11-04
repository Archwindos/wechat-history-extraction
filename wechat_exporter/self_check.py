"""Offline packaging smoke check. No Engine, account discovery or key capture."""
import hashlib
import html
import io
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
from types import SimpleNamespace


def _imports():
    import frida
    import zstandard
    import pymupdf
    import imageio_ffmpeg
    from Crypto.Cipher import AES
    from PIL import Image
    if os.name == "nt":
        import pythoncom
        import win32com.client
    return {"frida": frida.__version__, "zstandard": zstandard.__version__,
            "pymupdf": pymupdf.VersionBind, "pillow": Image.__version__,
            "imageio_ffmpeg": imageio_ffmpeg.__version__}


def _tk():
    import tkinter
    root = tkinter.Tk()
    try:
        root.withdraw()
        root.update_idletasks()
        return {"version": str(root.tk.call("info", "patchlevel"))}
    finally:
        root.destroy()


def _ffmpeg():
    import imageio_ffmpeg
    executable = imageio_ffmpeg.get_ffmpeg_exe()
    completed = subprocess.run([executable, "-version"], capture_output=True, timeout=30,
                               encoding="utf-8", errors="replace",
                               creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    if completed.returncode:
        raise RuntimeError("FFmpeg could not run: " + completed.stderr[-600:])
    return {"path": executable, "version": completed.stdout.splitlines()[0]}


def _samples(folder, checks, log):
    from Crypto.Cipher import AES
    from Crypto.Util.Padding import pad
    from PIL import Image, ImageDraw
    import pymupdf
    from .backend import appmsg, transcript_render
    from .forwarded import parse_forwarded
    from .forwarded_export import card_text, display_record
    from .media import decode_image
    from .pdf_export import write_pdf

    work = folder / "work"
    work.mkdir()
    source = folder / "synthetic-xwechat_files"
    engine = SimpleNamespace(data_dir=work, snapshot=work / "synthetic-db_storage",
                             settings={"source_root": str(source), "account": "synthetic-account"})
    chat = {"wxid": "synthetic@chatroom", "name": "合成离线验收群"}
    account = source / engine.settings["account"]
    image_id, emoji_id = "a" * 32, "b" * 32
    image = Image.new("RGB", (320, 160), "#e1eee7")
    ImageDraw.Draw(image).rectangle((20, 20, 150, 140), fill="#078443")
    stream = io.BytesIO()
    image.save(stream, "PNG")
    picture = stream.getvalue()
    picture_path = account / "msg/attach" / hashlib.md5(chat["wxid"].encode()).hexdigest() / "2026-01/Img" / (image_id + ".dat")
    picture_path.parent.mkdir(parents=True)
    picture_path.write_bytes(picture)
    sticker = account / "cache/2026-01/Emoticon" / emoji_id[:2] / emoji_id
    sticker.parent.mkdir(parents=True)
    Image.new("RGB", (64, 64), "#efba47").save(sticker, "PNG")
    key, xor = b"synthetic-key-16", 42
    encoded = (b"\x07\x08V2\x08\x07" + struct.pack("<II", 64, 20) + b"\x00"
               + AES.new(key, AES.MODE_ECB).encrypt(pad(picture[:64], 16))
               + picture[64:-20] + bytes(value ^ xor for value in picture[-20:]))
    if decode_image(encoded, [(key, xor)]) != picture:
        raise RuntimeError("Synthetic V2 image did not decode")
    checks["image_decode"] = {"ok": True, "format": "V2 AES and XOR"}

    voice = '<msg><voicemsg voicelength="2500" clientmsgid="synthetic-private-xml"/></msg>'
    quote = ('<msg><appmsg><type>57</type><title>合成引用回复</title><refermsg><type>34</type>'
             '<displayname>合成成员</displayname><content>' + html.escape(voice)
             + '</content></refermsg></appmsg></msg>')
    parsed = appmsg.parse_app_message(quote, 49)
    quote_text = appmsg.format_app_message(parsed, include_url=False)
    if "[语音 2.5秒]" not in quote_text or "voicemsg" in quote_text or "synthetic-private-xml" in quote_text:
        raise RuntimeError("Quoted voice exposed raw XML or lost its duration")
    checks["quoted_voice"] = {"ok": True, "summary": quote_text, "raw_xml_exposed": False}
    payload = ('<msg><?xml version="1.0"?><appmsg><type>19</type><title>合成转发</title>'
               '<recorditem><![CDATA[<recordinfo><datalist count="1"><dataitem datatype="1">'
               '<sourcename>合成内层成员</sourcename><datadesc>合成转发完整正文</datadesc>'
               '</dataitem></datalist></recordinfo>]]></recorditem></appmsg></msg>')
    bundle = parse_forwarded(payload, (19 << 32) | 49)
    if not bundle or bundle["status"] != "available" or bundle["records"][0]["content"] != "合成转发完整正文":
        raise RuntimeError("Wrapped XML declaration in merged forward did not parse")
    checks["forwarded_declaration"] = {"ok": True, "count": len(bundle["records"])}

    def record(type_, content, **extra):
        return {"type": type_, "content": content, "time": "2026-01-01 12:00",
                "sender_name": "合成成员", "local_id": "1", "server_id": "0", **extra}
    records = [record("1", "中文离线验收 😀 ↩\n第二行保留换行。"), record("49", quote_text),
               record("49", card_text(bundle)), record("1", bundle["records"][0]["content"]),
               record("3", "[图片]", _forwarded_item=True, media_ids=[image_id]),
               record("47", "[表情]", original_content=f'<msg><emoji md5="{emoji_id}"/></msg>')]
    txt = folder / "synthetic.txt"
    txt.write_text("".join(transcript_render.render("合成离线验收\n",
                   ((display_record(row, True, True), None) for row in records), "txt")), encoding="utf-8")
    if "合成转发完整正文" not in txt.read_text(encoding="utf-8"):
        raise RuntimeError("TXT content verification failed")
    checks["txt"] = {"ok": True, "file": txt.name, "records": len(records)}
    pdf = folder / "synthetic.pdf"
    counts = write_pdf(pdf, records, engine, chat, "合成离线验收群\n", log=log.append)
    with pymupdf.open(pdf) as document:
        text = "".join(page.get_text() for page in document)
        compact = "".join(text.split())
        embedded = sum(len(page.get_images()) for page in document)
        if not all(value in compact for value in ("中文离线验收", "😀", "↩", "[语音2.5秒]", "合成转发完整正文")):
            raise RuntimeError("PDF Chinese, emoji, quote or forwarded text verification failed")
        if counts["images"] != 1 or counts["emojis"] != 1 or embedded < 2:
            raise RuntimeError("PDF image or sticker embedding verification failed")
        checks["pdf"] = {"ok": True, "file": pdf.name, "pages": document.page_count,
                         "chinese": True, "unicode_emoji": True, "embedded_images": embedded, "media": counts}


def run(output_directory):
    folder = Path(output_directory).resolve()
    try:
        folder.mkdir(parents=True, exist_ok=False)
    except OSError as error:
        if sys.stderr is not None:
            print(f"Self-check needs a new output directory: {error}", file=sys.stderr)
        return 2
    report = {"schema": "wechat-portable-self-check-v1", "synthetic_only": True,
              "output_directory": str(folder), "checks": {}, "log": []}
    checks = report["checks"]
    def check(name, operation):
        try:
            checks[name] = {"ok": True, "detail": operation()}
        except Exception as error:
            checks[name] = {"ok": False, "error": f"{type(error).__name__}: {error}"}
    original_appdata = os.environ.get("APPDATA")
    os.environ["APPDATA"] = str(folder / "synthetic-appdata")
    try:
        check("imports", _imports)
        check("tk", _tk)
        check("ffmpeg", _ffmpeg)
        def tools():
            from .pdf_export import chinese_font, pdf_tools
            return {**pdf_tools(), "chinese_font": chinese_font()}
        check("pdf_tools", tools)
        check("samples", lambda: _samples(folder, checks, report["log"]))
    finally:
        if original_appdata is None:
            os.environ.pop("APPDATA", None)
        else:
            os.environ["APPDATA"] = original_appdata
    report["ok"] = all(value["ok"] for value in checks.values())
    (folder / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0 if report["ok"] else 1
