"""Render Chinese transcripts with local media directly through XeLaTeX."""
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

from PIL import Image, ImageOps

from .forwarded_export import with_hour_markers
from .media import LocalMedia


TEMPLATE = r"""\documentclass[10pt,a4paper]{article}
\usepackage[margin=15mm]{geometry}
\usepackage{fontspec}
\usepackage{xeCJK}
\setmainfont{$chinese-font$}
\setCJKmainfont{$chinese-font$}
$if(emoji-font)$
\newfontfamily\wechatemojiLatin{$emoji-font$}
\setCJKfamilyfont{wechatemojiCJK}{$emoji-font$}
\newcommand{\wechatemoji}{\wechatemojiLatin\CJKfamily{wechatemojiCJK}}
$else$\newcommand{\wechatemoji}{}$endif$
\usepackage{graphicx}
\usepackage{xcolor}
\setlength{\parindent}{0pt}
\setlength{\parskip}{1.5pt}
\linespread{1}
\emergencystretch=3em
\pagestyle{$if(has-metadata)$plain$else$empty$endif$}
\begin{document}
\fontsize{9}{11}\selectfont
\raggedright
$body$
\end{document}
"""


def pdf_tools():
    local = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData/Local")))
    program_files = Path(os.environ.get("ProgramFiles", "C:/Program Files"))
    base = Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parents[1]
    bundled = base / "runtime/tex/miktex/bin/x64/xelatex.exe"
    locations = {
        "xelatex": [program_files / "MiKTeX/miktex/bin/x64/xelatex.exe",
                    local / "Programs/MiKTeX/miktex/bin/x64/xelatex.exe"],
    }
    found = {}
    for name, candidates in locations.items():
        executable = (str(bundled) if bundled.is_file() else None) or os.environ.get(f"WECHAT_{name.upper()}") or shutil.which(name) or next(
            (str(p) for p in candidates if p.is_file()), None)
        if not executable:
            raise RuntimeError("找不到 PDF 排版组件，请将便携包完整解压后再运行；源码运行需要 XeLaTeX。")
        found[name] = executable
    return found


def prepare_bundled_tex(executable):
    """Initialize only our shipped portable tree, including after a move."""
    executable = Path(executable).resolve()
    if len(executable.parents) < 4:
        return None
    root = executable.parents[3]
    identity = root / "runtime-info.json"
    if not identity.is_file() or json.loads(identity.read_text(encoding="utf-8")).get("schema") != "wechat-offline-tex-v1":
        return None  # An external source-mode TeX installation is left alone.
    environment = {key: value for key, value in os.environ.items()
                   if not key.upper().startswith(("MIKTEX", "TEX", "FONTCONFIG"))}
    environment["PATH"] = str(executable.parent) + os.pathsep + str(Path(os.environ.get("WINDIR", "C:/Windows")) / "System32")
    environment["FONTCONFIG_FILE"] = str(root / "fontconfig/config/fonts.conf")
    environment["XDG_CACHE_HOME"] = str(root / "cache")
    marker = root / ".wechat-tex-initialized"
    location = str(root)
    if not marker.is_file() or marker.read_text(encoding="utf-8") != location:
        completed = subprocess.run([str(executable.parent / "miktex.exe"), "--disable-installer", "fndb", "refresh"],
                                   cwd=root, env=environment, capture_output=True, encoding="utf-8", errors="replace",
                                   timeout=60, creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
        if completed.returncode:
            raise RuntimeError("便携 PDF 组件初始化失败：\n" + (completed.stderr or completed.stdout)[-1200:])
        # MiKTeX otherwise rebuilds an older copied format after maintenance.
        os.utime(root / "miktex/data/le/xetex/xelatex.fmt", None)
        marker.write_text(location, encoding="utf-8")
    return environment


def bundled_chinese_font():
    base = Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parents[1]
    font = base / "runtime/fonts/NotoSansCJKsc-Regular.otf"
    return font if font.is_file() else None


def chinese_font():
    bundled = bundled_chinese_font()
    if bundled:
        return bundled.name
    folder = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts"
    for file, name in (("msyh.ttc", "Microsoft YaHei"), ("simhei.ttf", "SimHei"), ("simsun.ttc", "SimSun")):
        if (folder / file).is_file():
            return name
    raise RuntimeError("没有找到 PDF 所需的中文字体，请安装微软雅黑或宋体。")


EMOJI_TEXT = r"([\U0001F000-\U0001FAFF\u21A9-\u21AA\u2600-\u27BF][\U0001F000-\U0001FAFF\u21A9-\u21AA\u2600-\u27BF\uFE0E\uFE0F\u200D]*)"


def text_inlines(text):
    # Str nodes are escaped by our renderer; only our own layout uses raw TeX.
    result = []
    for index, line in enumerate(text.replace("\r\n", "\n").replace("\r", "\n").split("\n")):
        if index:
            result.append({"t": "LineBreak"})
        if not line:
            result.append({"t": "RawInline", "c": ["latex", r"\mbox{}"]})
        for part in re.split(r"([!-~]{25,})", line):
            if not part:
                continue
            if re.fullmatch(r"[!-~]{25,}", part):
                for offset in range(len(part)):
                    if offset:
                        result.append({"t": "RawInline", "c": ["latex", r"\allowbreak{}"]})
                    result.append({"t": "Str", "c": part[offset]})
            else:
                for piece in re.split(EMOJI_TEXT, part):
                    if not piece:
                        continue
                    if re.fullmatch(EMOJI_TEXT, piece):
                        result.extend([{"t": "RawInline", "c": ["latex", r"\begingroup\wechatemoji "]},
                                       {"t": "Str", "c": piece},
                                       {"t": "RawInline", "c": ["latex", r"\endgroup{}"]}])
                    else:
                        result.append({"t": "Str", "c": piece})
    return result


def paragraph(text, style=""):
    inlines = text_inlines(text)
    if style:
        inlines = [{"t": "RawInline", "c": ["latex", r"\begingroup" + style]}] + inlines
        inlines.append({"t": "RawInline", "c": ["latex", r"\par\endgroup"]})
    return {"t": "Para", "c": inlines}


def _tex_text(value):
    replacements = {"\\": r"\textbackslash{}", "{": r"\{", "}": r"\}",
                    "$": r"\$", "&": r"\&", "#": r"\#", "%": r"\%",
                    "_": r"\_", "~": r"\textasciitilde{}", "^": r"\textasciicircum{}"}
    return "".join(replacements.get(char, char) for char in value)


def latex_document(blocks, font, emoji_font, has_metadata):
    """Render only our small internal layout vocabulary; chat text is always escaped."""
    def inline(node):
        kind, value = node["t"], node.get("c")
        if kind == "Str":
            return _tex_text(value)
        if kind == "LineBreak":
            return r"\mbox{}\\" + "\n"
        if kind == "RawInline" and value[0] == "latex":
            return value[1]
        if kind == "Image":
            attributes, _caption, target = value
            dimensions = dict(attributes[2])
            return (r"\includegraphics[width=" + dimensions["width"] + ",height=" + dimensions["height"]
                    + "]{" + target[0] + "}")
        raise ValueError("Unsupported internal PDF inline: " + kind)

    body = []
    for block in blocks:
        if block["t"] == "Para":
            body.append("".join(inline(node) for node in block["c"]) + "\n\\par\n")
        elif block["t"] == "RawBlock" and block["c"][0] == "latex":
            body.append(block["c"][1] + "\n")
        else:
            raise ValueError("Unsupported internal PDF block: " + block["t"])
    template = re.sub(r"\$if\(emoji-font\)\$(.*?)\$else\$(.*?)\$endif\$",
                      lambda match: match[1] if emoji_font else match[2], TEMPLATE, flags=re.S)
    template = template.replace("$if(has-metadata)$plain$else$empty$endif$", "plain" if has_metadata else "empty")
    return (template.replace("$chinese-font$", _tex_text(font)).replace("$emoji-font$", _tex_text(emoji_font))
            .replace("$body$", "\n".join(body)))


def write_pdf(path, records, engine, chat, header, *, include_time=True, include_sender=True,
              hourly_timestamps=False, log=lambda _: None):
    executables = pdf_tools()
    tex_environment = prepare_bundled_tex(executables["xelatex"])
    font = chinese_font()
    counts = {"images": 0, "covers": 0, "missing_images": 0, "missing_covers": 0,
              "emojis": 0, "videos": 0, "missing_emojis": 0, "missing_videos": 0}
    blocks = []
    hourly_timestamps = include_time and hourly_timestamps
    include_message_time = include_time and not hourly_timestamps
    media = LocalMedia(engine, chat)
    try:
        with tempfile.TemporaryDirectory(prefix="pdf-", dir=engine.data_dir) as temporary:
            folder = Path(temporary)
            bundled_font = bundled_chinese_font()
            if bundled_font:
                shutil.copyfile(bundled_font, folder / bundled_font.name)
            def picture(data, index, cover=False, emoji=False):
                with Image.open(io.BytesIO(data)) as image:
                    image = ImageOps.exif_transpose(image)
                    if image.mode not in ("RGB", "RGBA", "L"):
                        image = image.convert("RGBA")
                    max_width, max_height = (80, 80) if emoji else (160, 190) if cover else (260, 220)
                    scale = min(max_width / image.width, max_height / image.height, 1)
                    attrs = [["width", f"{image.width * scale:.2f}pt"],
                             ["height", f"{image.height * scale:.2f}pt"]]
                    filename = f"{'emoji' if emoji else 'cover' if cover else 'image'}-{index}.png"
                    image.save(folder / filename)
                # Empty captions prevent floating figures; each image stays in message order.
                return {"t": "Para", "c": [{"t": "Image", "c": [["", [], attrs], [], [filename, ""]]}]}

            if header:
                blocks.append(paragraph(header.rstrip(), r"\fontsize{11}{13}\selectfont\bfseries "))
                blocks.append({"t": "RawBlock", "c": ["latex", r"\par\addvspace{6pt}"]})
            for index, (marker, record) in enumerate(with_hour_markers(records, hourly_timestamps), 1):
                if marker:
                    blocks.append(paragraph(marker, r"\bfseries "))
                    blocks.append({"t": "RawBlock", "c": ["latex", r"\nopagebreak[4]"]})
                labels = ([record["time"]] if include_message_time and record.get("time") else [])
                if include_sender and record.get("sender_name"):
                    labels.append(record["sender_name"])
                if labels:
                    blocks.append(paragraph("  ".join(labels), r"\fontsize{7.5}{9}\selectfont\color{gray} "))
                    blocks.append({"t": "RawBlock", "c": ["latex", r"\nopagebreak[4]"]})
                if record["type"] == "3":
                    image = media.image(record)
                    if image:
                        blocks.append(picture(image, index))
                        counts["images"] += 1
                    else:
                        blocks.append(paragraph("[图片：本地文件未下载或无法读取]"))
                        counts["missing_images"] += 1
                elif record["type"] == "47" or record.get("app", {}).get("kind") == "emoji":
                    image = media.emoji(record)
                    if image:
                        blocks.append(picture(image, index, emoji=True))
                        counts["emojis"] += 1
                    else:
                        blocks.append(paragraph("[表情：本地缓存不存在或无法读取]", r"\fontsize{7.5}{9}\selectfont\color{gray} "))
                        counts["missing_emojis"] += 1
                elif record["type"] == "43" or record.get("app", {}).get("kind") in ("video_link", "finder", "finder_live"):
                    app = record.get("app", {})
                    if app:
                        from .backend import appmsg
                        blocks.append(paragraph(f"[{app['label']}] " + appmsg.format_app_message(app, include_url=False)))
                    image = media.video(record)
                    if image:
                        blocks.append(picture(image, index, cover=True))
                        counts["videos"] += 1
                    else:
                        blocks.append(paragraph("[视频：本地没有预览图]", r"\fontsize{7.5}{9}\selectfont\color{gray} "))
                        counts["missing_videos"] += 1
                else:
                    blocks.append(paragraph(record["content"]))
                    if record.get("app") and not record.get("forwarded"):
                        image = media.cover(record)
                        if image:
                            blocks.append({"t": "RawBlock", "c": ["latex", r"\nopagebreak[4]"]})
                            blocks.append(picture(image, index, cover=True))
                            counts["covers"] += 1
                        elif record["app"].get("kind") == "file":
                            blocks.append(paragraph("[本地文件或封面未下载，无法生成预览]", r"\fontsize{7.5}{9}\selectfont\color{gray} "))
                            counts["missing_covers"] += 1
                blocks.append({"t": "RawBlock", "c": ["latex", r"\par\addvspace{3pt}"]})
                if index % 100 == 0:
                    log(f"已整理 {index} 条消息")
            if not blocks:
                blocks.append(paragraph("所选范围内没有本地聊天记录。"))
            emoji_font = "Segoe UI Emoji" if (Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts/seguiemj.ttf").is_file() else ""
            document = latex_document(blocks, font, emoji_font, bool(header or include_time or include_sender))
            (folder / "transcript.tex").write_text(document, encoding="utf-8")
            log("正在使用 XeLaTeX 生成 PDF……")
            converter = Path(executables["xelatex"]).parent / "miktex-xdvipdfmx.exe"
            miktex_flags = ["--disable-installer", "--miktex-disable-maintenance", "--miktex-disable-diagnose", "-no-pdf"] if converter.is_file() else []
            commands = [[executables["xelatex"], *miktex_flags, "-no-shell-escape", "-interaction=nonstopmode", "-halt-on-error",
                         "-file-line-error", "-recorder", "transcript.tex"]]
            if converter.is_file():
                commands.append([str(converter), "--miktex-disable-installer", "--miktex-disable-maintenance",
                                 "--miktex-disable-diagnose", "-o", "transcript.pdf", "transcript.xdv"])
            try:
                for command in commands:
                    completed = subprocess.run(command, cwd=folder, capture_output=True, encoding="utf-8", errors="replace",
                                               timeout=600, env=tex_environment,
                                               creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
                    if completed.returncode:
                        error = (completed.stderr or completed.stdout).strip()
                        raise RuntimeError("XeLaTeX 生成 PDF 失败：\n" + error[-1600:])
            except subprocess.TimeoutExpired:
                raise RuntimeError("PDF 排版超过 10 分钟，请缩小聊天范围后重试。") from None
            if completed.returncode or not (folder / "transcript.pdf").is_file():
                error = (completed.stderr or completed.stdout).strip()
                raise RuntimeError("XeLaTeX 生成 PDF 失败：\n" + error[-1600:])
            shutil.copyfile(folder / "transcript.pdf", path)
    finally:
        media.close()
    return counts
