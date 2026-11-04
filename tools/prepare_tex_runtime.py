"""Build and verify a relocatable, offline MiKTeX subset from a local install.

Only the destination is modified. The original MiKTeX tree is always read-only.
Build dependencies: pefile, Pillow, PyMuPDF (already used by project packaging).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[1]
WORK = ROOT / "output/portable-build/tex"
TEMPLATE = r"""\documentclass[10pt,a4paper]{article}
\usepackage[margin=15mm]{geometry}
\usepackage{fontspec}
\usepackage{xeCJK}
\setmainfont{NotoSansCJKsc-Regular.otf}
\setCJKmainfont{NotoSansCJKsc-Regular.otf}
\newfontfamily\wechatemojiLatin{Segoe UI Symbol}
\setCJKfamilyfont{wechatemojiCJK}{Segoe UI Symbol}
\newcommand{\wechatemoji}{\wechatemojiLatin\CJKfamily{wechatemojiCJK}}
\usepackage{graphicx}
\usepackage{xcolor}
\setlength{\parindent}{0pt}
\begin{document}
\fontsize{9}{11}\selectfont
中文离线测试 English 123 \textbf{加粗} \textit{italic}
\textcolor{gray}{浅灰文本}\par
{\wechatemoji ☺ ★}\par
\includegraphics[width=80pt]{test.png}
\end{document}
"""


def copy_file(source, destination):
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, destination)


def binary_closure(source, destination):
    import pefile

    binaries = source / "miktex/bin/x64"
    available = {p.name.lower(): p for p in binaries.iterdir() if p.is_file()}
    pending = ["xelatex.exe", "xdvipdfmx.exe", "miktex-xdvipdfmx.exe", "initexmf.exe", "miktex.exe", "miktex-fc-cache.exe", "miktex-maketfm.exe"]
    copied = set()
    while pending:
        name = pending.pop().lower()
        if name in copied or name not in available:
            continue
        copied.add(name)
        path = available[name]
        copy_file(path, destination / "miktex/bin/x64" / path.name)
        pe = pefile.PE(str(path), fast_load=True)
        pe.parse_data_directories(directories=[1, 13])
        for section in ("DIRECTORY_ENTRY_IMPORT", "DIRECTORY_ENTRY_DELAY_IMPORT"):
            pending.extend(entry.dll.decode("ascii").lower() for entry in getattr(pe, section, []))
        pe.close()
    return sorted(copied)


def write_configuration(destination):
    # Official portable startup mode resolves roots from the moved install tree.
    config = destination / "miktex/config"
    config.mkdir(parents=True, exist_ok=True)
    (config / "miktexstartup.ini").write_text(
        "[Auto]\nConfig=Portable\n", encoding="utf-8")
    for folder in (destination,):
        path = folder / "miktex/config/miktex.ini"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("[MPM]\nAutoInstall=0\nAutoAdmin=0\n\n[Core]\nSharedSetup=0\n", encoding="utf-8")
    fontconfig = destination / "fontconfig/config/fonts.conf"
    fontconfig.parent.mkdir(parents=True, exist_ok=True)
    if fontconfig.exists():
        fontconfig.chmod(stat.S_IREAD | stat.S_IWRITE)
    fontconfig.write_text('<?xml version="1.0"?><fontconfig><dir>WINDOWSFONTDIR</dir>'
                          '<cachedir prefix="xdg">fontconfig</cachedir></fontconfig>', encoding="utf-8")


def environment(destination, profile):
    profile.mkdir(parents=True, exist_ok=True)
    env = {key: value for key, value in os.environ.items()
           if not key.upper().startswith(("MIKTEX", "TEX", "FONTCONFIG"))}
    env.update({"PATH": str(destination / "miktex/bin/x64") + os.pathsep + os.environ["WINDIR"] + "/System32",
                "APPDATA": str(profile / "roaming"), "LOCALAPPDATA": str(profile / "local"),
                "USERPROFILE": str(profile), "HOME": str(profile),
                "HTTP_PROXY": "http://127.0.0.1:9", "HTTPS_PROXY": "http://127.0.0.1:9",
                "ALL_PROXY": "http://127.0.0.1:9", "NO_PROXY": ""})
    return env


def run(destination, args, cwd, env):
    completed = subprocess.run([str(destination / "miktex/bin/x64" / args[0]), *args[1:]],
                               cwd=cwd, env=env, capture_output=True, text=True, errors="replace", timeout=60,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    (cwd / (args[0] + ".stdout.txt")).write_text(completed.stdout + completed.stderr, encoding="utf-8")
    if completed.returncode:
        raise RuntimeError(f"{args[0]} failed ({completed.returncode}):\n{completed.stdout[-3000:]}\n{completed.stderr[-1000:]}")
    return completed.stdout + completed.stderr


def verify(destination, label):
    from PIL import Image
    import pymupdf

    test = WORK / label
    test.mkdir(parents=True, exist_ok=True)
    env = environment(destination, test / "empty-profile")
    report = run(destination, ["initexmf.exe", "--disable-installer", "--report"], test, env)
    print("\n".join(line for line in report.splitlines() if line.startswith(("Configuration:", "User", "Root"))), flush=True)
    run(destination, ["miktex.exe", "--disable-installer", "fndb", "refresh"], test, env)
    write_configuration(destination)
    (destination / "runtime-info.json").write_text(json.dumps({"schema": "wechat-offline-tex-v1",
        "distribution": "MiKTeX 26.2", "xetex": "0.999998", "git": "add6066"}, indent=2), encoding="utf-8")
    os.utime(destination / "miktex/data/le/xetex/xelatex.fmt", None)
    env["FONTCONFIG_FILE"] = str(destination / "fontconfig/config/fonts.conf")
    copy_file(ROOT / "output/portable-build/fonts/NotoSansCJKsc-Regular.otf", test / "NotoSansCJKsc-Regular.otf")
    (test / "test.tex").write_text(TEMPLATE, encoding="utf-8")
    Image.new("RGB", (80, 50), "#448c6f").save(test / "test.png")
    run(destination, ["xelatex.exe", "--disable-installer", "--miktex-disable-maintenance", "--miktex-disable-diagnose", "-no-pdf", "-no-shell-escape", "-interaction=nonstopmode",
                      "-halt-on-error", "-file-line-error", "-recorder", "test.tex"], test, env)
    run(destination, ["miktex-xdvipdfmx.exe", "--miktex-disable-installer", "--miktex-disable-maintenance",
                      "--miktex-disable-diagnose", "-o", "test.pdf", "test.xdv"], test, env)
    with pymupdf.open(test / "test.pdf") as pdf:
        text = "".join(page.get_text() for page in pdf)
        assert "中文离线测试" in text, repr(text)
        assert sum(len(page.get_images()) for page in pdf) == 1
    return test


def compact(source, seed, destination, recorder):
    binary_closure(source, destination)
    packages = set()
    old_root = WORK / "runtime/tex"
    for line in recorder.read_text(encoding="utf-8").splitlines():
        if not line.startswith("INPUT "):
            continue
        path = Path(line[6:])
        for root in (old_root, seed):
            if path.is_absolute() and path.is_relative_to(root):
                relative = path.relative_to(root)
                if relative.parts[0] in ("tex", "fonts"):
                    packages.add(relative.parent)
                break
    for folder in sorted(packages):
        shutil.copytree(seed / folder, destination / folder, dirs_exist_ok=True)
    for folder in ("dvipdfmx", "fonts/map", "fonts/opentype/public/lm", "fonts/misc/xetex"):
        shutil.copytree(seed / folder, destination / folder, dirs_exist_ok=True)
    for name in ("formats.ini", "texmfapp.ini", "texapp.ini", "xetex.ini", "xelatex.ini", "xdvipdfmx.ini"):
        copy_file(source / "miktex/config" / name, destination / "miktex/config" / name)
    copy_file(seed / "miktex/data/le/xetex/xelatex.fmt", destination / "miktex/data/le/xetex/xelatex.fmt")
    write_configuration(destination)
    copied = {p.relative_to(destination).as_posix().lower() for p in destination.rglob("*") if p.is_file()}
    metadata = []
    ns = {"t": "http://texlive.dante.de/"}
    for package in (source / "tpm/packages").glob("*.tpm"):
        tree = ET.parse(package)
        runfiles = tree.find(".//t:RunFiles", ns)
        files = {s.replace("\\", "/").removeprefix("texmf/").lower() for s in (runfiles.text or "").split()} if runfiles is not None else set()
        if not copied.intersection(files):
            continue
        license_ = tree.find(".//t:License", ns)
        version = tree.findtext(".//t:Version", "", ns)
        ctan = tree.find(".//t:CTAN", ns)
        metadata.append({"package": package.stem, "version": version,
                         "license": license_.get("type", "") if license_ is not None else "see source headers",
                         "source": "https://mirrors.ctan.org" + ctan.get("path") if ctan is not None else "https://github.com/MiKTeX/miktex"})
        copy_file(package, destination / "licenses/packages" / package.name)
    licenses = destination / "licenses"
    licenses.mkdir(exist_ok=True)
    copy_file(source / "tex/latex/base/lppl.tex", licenses / "LPPL.tex")
    for name in ("COPYING_GPLv2", "COPYING_GPLv3", "COPYING_LGPL_v2.1.txt"):
        copy_file(source / "doc/dicts/german" / name, licenses / name)
    copy_font_notices(source, destination)
    (licenses / "sources.json").write_text(json.dumps({"distribution": "MiKTeX 26.2",
        "source": "https://github.com/MiKTeX/miktex", "portable_documentation": "https://miktex.org/howto/portable-edition",
        "selection": "Unmodified PE import closure and recorder-selected complete TeX package directories; original license headers retained.",
        "packages": metadata}, ensure_ascii=False, indent=2), encoding="utf-8")
    return metadata


def copy_font_notices(source, destination):
    for name in ("GUST-FONT-LICENSE.TXT", "README-Latin-Modern.TXT", "MANIFEST-Latin-Modern.TXT"):
        copy_file(source / "doc/fonts/lm" / name, destination / "licenses/latin-modern" / name)
    (destination / "licenses/NOTICE.txt").write_text(
        "This is an unmodified subset of MiKTeX 26.2 (Git add6066), XeTeX 0.999998, "
        "and independently licensed TeX packages. MiKTeX is a collection, not a single-license work.\n"
        "Original license headers are retained in the copied TeX files; package versions, copyright "
        "owners and license identifiers are retained in packages/*.tpm and sources.json.\n"
        "MiKTeX redistribution information: https://miktex.org/kb/copying\n"
        "MiKTeX source: https://github.com/MiKTeX/miktex/tree/add6066\n"
        "Source packages: the CTAN locations listed in sources.json.\n"
        "Latin Modern fonts retain the GUST Font License, README and full original manifest.\n"
        "Microsoft Windows fonts are discovered on the user's Windows system and are not distributed.\n",
        encoding="utf-8")


def clean_runtime(destination):
    """Do not distribute generated logs, font caches, host paths, or FNDBs."""
    for relative in ("config", "data", "cache", "miktex/log", "fontconfig/cache"):
        path = destination / relative
        if path.exists():
            assert path.resolve().is_relative_to(WORK.resolve())
            shutil.rmtree(path)
    for path in (destination / "miktex/data").rglob("*"):
        if path.is_file() and path.name != "xelatex.fmt":
            path.unlink()
    (destination / ".wechat-tex-initialized").unlink(missing_ok=True)
    write_configuration(destination)
    (destination / "runtime-info.json").write_text(json.dumps({"schema": "wechat-offline-tex-v1",
        "distribution": "MiKTeX 26.2", "xetex": "0.999998", "git": "add6066",
        "initialization": "The application refreshes the FNDB and touches the copied format once per install path."}, indent=2), encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=Path("E:/software/MiKTeX"))
    parser.add_argument("--format", type=Path, default=Path(os.environ["LOCALAPPDATA"]) / "MiKTeX/miktex/data/le/xetex/xelatex.fmt")
    parser.add_argument("--destination", type=Path, default=WORK / "runtime/tex")
    parser.add_argument("--verify-only", action="store_true")
    parser.add_argument("--compact-seed", type=Path)
    args = parser.parse_args()
    destination = args.destination.resolve()
    if not destination.is_relative_to(WORK.resolve()):
        raise ValueError("Build destination must stay under output/portable-build/tex")
    if args.verify_only:
        verify(destination, "verification")
        return
    if destination.exists():
        raise FileExistsError(destination)
    seed = args.compact_seed.resolve() if args.compact_seed else WORK / "seed/tex"
    if not seed.resolve().is_relative_to(WORK.resolve()):
        raise ValueError("Seed must stay under output/portable-build/tex")
    if not args.compact_seed:
        if seed.exists():
            raise FileExistsError(f"{seed}; use --compact-seed to reuse this seed")
        binary_closure(args.source, seed)
        for folder in ("tex", "fonts", "dvipdfmx", "fontconfig"):
            shutil.copytree(args.source / folder, seed / folder)
        for name in ("formats.ini", "texmfapp.ini", "texapp.ini", "xetex.ini", "xelatex.ini", "xdvipdfmx.ini"):
            copy_file(args.source / "miktex/config" / name, seed / "miktex/config" / name)
        copy_file(args.format, seed / "miktex/data/le/xetex/xelatex.fmt")
    write_configuration(seed)
    seed_test = verify(seed, "seed-verification")
    compact(args.source, seed, destination, seed_test / "test.fls")
    verify(destination, "minimal-verification")
    moved = destination.with_name(destination.name + "-relocated")
    assert moved.resolve().is_relative_to(WORK.resolve())
    if moved.exists():
        raise FileExistsError(moved)
    destination.rename(moved)
    verify(moved, "relocation-verification")
    moved.rename(destination)
    clean_runtime(destination)
    files = [p for p in destination.rglob("*") if p.is_file()]
    report = {"files": len(files), "bytes": sum(p.stat().st_size for p in files),
              "isolated_compile": True, "relocated_compile": True}
    (WORK / "component-build.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps(report), flush=True)


if __name__ == "__main__":
    main()
