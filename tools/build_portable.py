"""Build the Windows desktop and stdio MCP from source and verified runtime inputs."""
from __future__ import annotations

import argparse
import hashlib
from importlib import metadata
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import stat
import subprocess
import sys
from zipfile import ZipFile


ROOT = Path(__file__).resolve().parents[1]
RUNTIME_ARCHIVE_SHA256 = "ac2b9d988b72d24baa774dc6bbf4e20b87c242cbdd34ab5ab43015abad5be4a8"
RUNTIME_ARCHIVE_PREFIX = "微信聊天导出/"
RUNTIME_PREFIXES = (
    "runtime/tex/", "runtime/fonts/", "licenses/tcl-tk/",
    "licenses/native/MuPDF-1.27.2/", "licenses/native/PyMuPDF-1.27.2.2/",
)
CONDA_RUNTIME_PACKAGES = (
    "bzip2", "libexpat", "libffi", "libmpdec", "libzlib", "openssl",
    "python", "sqlite", "tk", "vc14_runtime", "xz",
)
PYTHON_PACKAGES = (
    "pillow", "pycryptodome", "zstandard", "pymupdf", "pywin32",
    "pyinstaller", "pyinstaller-hooks-contrib", "cffi", "packaging",
    "defusedxml", "typing_extensions", "pyreadline3",
)
CORRESPONDING_SOURCES = {
    "PyMuPDF-1.27.2.2": {
        "url": "https://files.pythonhosted.org/packages/f1/32/f6b645c51d79a188a4844140c5dabca7b487ad56c4be69c4bc782d0d11a9/pymupdf-1.27.2.2.tar.gz",
        "published_sha256": "ea8fdc3ab6671ca98f629d5ec3032d662c8cf1796b146996b7ad306ac7ed3335",
    },
    "MuPDF-1.27.2": {
        "url": "https://mupdf.com/downloads/archive/mupdf-1.27.2-source.tar.gz",
        "tag": "https://github.com/ArtifexSoftware/mupdf/tree/1.27.2",
    },
    "MiKTeX-26.2": {
        "url": "https://github.com/MiKTeX/miktex/tree/add6066",
        "package_metadata": "runtime/tex/licenses/sources.json",
    },
}


def sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def copy_runtime(archive_path, bundle):
    """Copy only established TeX/font files and selected exact-version notices."""
    archive_digest = sha256(archive_path)
    if archive_digest != RUNTIME_ARCHIVE_SHA256:
        raise ValueError("Prior release runtime archive SHA-256 does not match")
    names = set()
    inventory = []
    with ZipFile(archive_path) as archive:
        for entry in archive.infolist():
            if not entry.filename.startswith(RUNTIME_ARCHIVE_PREFIX) or entry.is_dir():
                continue
            relative = entry.filename.removeprefix(RUNTIME_ARCHIVE_PREFIX)
            if not relative.startswith(RUNTIME_PREFIXES):
                continue
            path = PurePosixPath(relative)
            mode = stat.S_IFMT(entry.external_attr >> 16)
            if (path.is_absolute() or ".." in path.parts or "\\" in relative or
                    ":" in relative or path.as_posix() != relative or
                    mode not in (0, stat.S_IFREG) or relative.casefold() in names):
                raise ValueError(f"Invalid runtime archive member: {relative}")
            names.add(relative.casefold())
            target = bundle.joinpath(*path.parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(entry) as source, target.open("xb") as destination:
                shutil.copyfileobj(source, destination)
            inventory.append({"path": relative, "sha256": sha256(target)})
    for path in ("runtime/tex/miktex/bin/x64/xelatex.exe",
                 "runtime/tex/licenses/sources.json",
                 "runtime/fonts/NotoSansCJKsc-Regular.otf",
                 "licenses/native/MuPDF-1.27.2/COPYING"):
        if not (bundle / path).is_file():
            raise FileNotFoundError(path)
    return {"archive_sha256": archive_digest, "members": inventory}


def collect_licenses(bundle):
    target = bundle / "licenses"
    for file in ("LICENSE", "THIRD_PARTY_NOTICES.md"):
        shutil.copy2(ROOT / file, bundle / file)
    shutil.copy2(ROOT / "vendor/wechat-decrypt/LICENSE", target / "wechat-decrypt-MIT.txt")
    versions = {}
    for name in PYTHON_PACKAGES:
        try:
            dist = metadata.distribution(name)
        except metadata.PackageNotFoundError:
            continue
        versions[name] = dist.version
        for relative in dist.files or ():
            path = Path(relative)
            if (path.is_absolute() or ".." in path.parts or
                    not path.name.lower().startswith(("license", "copying", "notice", "authors"))):
                continue
            source = Path(dist.locate_file(relative))
            if source.is_file():
                destination = target / "python-packages" / f"{name}-{dist.version}" / path
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, destination)
    if versions.get("pymupdf") != "1.27.2.2":
        raise ValueError("Bundled MuPDF notices require the pinned PyMuPDF version")
    write_json(target / "CORRESPONDING-SOURCES.json", CORRESPONDING_SOURCES)
    return versions


def collect_conda_licenses(bundle, package_cache):
    installed = {}
    for filename in (Path(sys.base_prefix) / "conda-meta").glob("*.json"):
        package = json.loads(filename.read_text(encoding="utf-8"))
        if package.get("name") in CONDA_RUNTIME_PACKAGES:
            installed[package["name"]] = package
    for name in CONDA_RUNTIME_PACKAGES:
        if name not in installed:
            raise ValueError(f"Native package {name} is required in the Windows build environment")
        package = installed[name]
        stem = "-".join((name, package["version"], package["build"]))
        origin = package_cache / stem / "info/licenses"
        if not origin.is_dir():
            raise FileNotFoundError(f"Extracted conda package license directory: {origin}")
        shutil.copytree(origin, bundle / "licenses/native" / stem)
    return [{key: package.get(key) for key in ("name", "version", "build", "license", "sha256")}
            for package in sorted(installed.values(), key=lambda package: package["name"])]


def native_runtime_audit(bundle):
    """Check app-local Visual C++ imports without depending on system copies."""
    import pefile

    core_names = {p.name.lower() for p in (bundle / "_internal").rglob("*") if p.is_file()}
    prefixes = ("msvcp1", "msvcr1", "vcruntime", "concrt", "mfc1", "vccorlib", "vcamp")
    entries = []
    for path in sorted(bundle.rglob("*")):
        if path.suffix.lower() not in (".exe", ".dll", ".pyd") or not path.is_file():
            continue
        runtime = path.is_relative_to(bundle / "runtime")
        local_names = ({p.name.lower() for p in path.parent.iterdir() if p.is_file()}
                       if runtime else core_names)
        pe = pefile.PE(str(path), fast_load=True)
        try:
            tables = ("IMAGE_DIRECTORY_ENTRY_IMPORT", "IMAGE_DIRECTORY_ENTRY_DELAY_IMPORT")
            pe.parse_data_directories(directories=[pefile.DIRECTORY_ENTRY[name] for name in tables])
            imports = list(getattr(pe, "DIRECTORY_ENTRY_IMPORT", []))
            imports.extend(getattr(pe, "DIRECTORY_ENTRY_DELAY_IMPORT", []))
            required = {entry.dll.decode("ascii").lower() for entry in imports}
            missing = sorted(name for name in required if name.startswith(prefixes) and name not in local_names)
            if missing:
                raise RuntimeError(f"Missing app-local Visual C++ runtime in {path.name}: {missing}")
            entries.append({"path": path.relative_to(bundle).as_posix(), "sha256": sha256(path)})
        finally:
            pe.close()
    return entries


def build_application(name, dist, work):
    env = os.environ.copy()
    conda_bin = Path(sys.base_prefix) / "Library/bin"
    if conda_bin.is_dir():
        env["PATH"] = os.pathsep.join((str(conda_bin), env.get("PATH", "")))
    subprocess.run([sys.executable, "-m", "PyInstaller", "--clean", "--noconfirm",
                    "--distpath", str(dist), "--workpath", str(work),
                    str(ROOT / f"{name}.spec")], cwd=ROOT, env=env, check=True)


def install_mcp(mcp, bundle):
    source_runtime, target_runtime = mcp / "_internal", bundle / "_internal"
    for source in sorted(source_runtime.rglob("*")):
        if not source.is_file():
            continue
        relative = source.relative_to(source_runtime)
        target = target_runtime / relative
        if not target.is_file():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
        elif relative.name == "base_library.zip":
            with ZipFile(source) as required, ZipFile(target) as available:
                available_names = set(available.namelist())
                if any(name not in available_names or required.read(name) != available.read(name)
                       for name in required.namelist()):
                    raise RuntimeError("Incompatible MCP base_library.zip")
        elif sha256(source) != sha256(target):
            raise RuntimeError(f"Incompatible MCP runtime file: {relative.as_posix()}")
    shutil.copy2(mcp / "WeChatMCP.exe", bundle / "WeChatMCP.exe")


def inspect_application(executable):
    from PyInstaller.archive.readers import CArchiveReader

    archive = CArchiveReader(executable)
    members = set(archive.toc)
    for name, entry in archive.toc.items():
        if entry[-1] == "z":
            members.update(archive.open_embedded_archive(name).toc)
    for name in members:
        check_public_path(name)
    if not any(name.startswith("wechat_exporter.") for name in members):
        raise RuntimeError(f"Could not verify application module inventory for {executable.name}")
    return sorted(members)


def check_public_path(relative):
    path = PurePosixPath(relative.replace("\\", "/"))
    forbidden = ("frida", "extract_raw_key", "cache_keys", "imageio_ffmpeg")
    if any(word in relative.casefold() for word in forbidden) or (
            any(part.casefold().startswith("private-data") or
                part.casefold() in ("exports", "output", "__pycache__", ".git")
                for part in path.parts)
            or path.name.casefold() in ("config.json", "settings.json", "keys.json", ".env")
            or path.suffix.casefold() in (".db", ".sqlite", ".sqlite3", ".wal", ".shm")):
        raise ValueError(f"Unexpected package member: {relative}")


def verify_pin_versions():
    if sys.platform != "win32" or sys.maxsize <= 2**32:
        raise RuntimeError("Use 64-bit Python on Windows to build this release")
    for filename in ("requirements.txt", "requirements-dev.txt"):
        for requirement in (ROOT / filename).read_text(encoding="utf-8").splitlines():
            lock = requirement.split(";", 1)[0].strip()
            if "==" in lock:
                name, version = lock.split("==", 1)
                if metadata.version(name) != version:
                    raise ValueError(f"Install {lock} before building")


def build_inputs():
    files = [ROOT / name for name in ("app.py", "mcp_server.py", "WeChatExport.spec", "WeChatMCP.spec",
                                      "requirements.txt", "requirements-dev.txt", "tools/build_portable.py")]
    for name in ("wechat_exporter", "vendor"):
        files.extend(sorted((ROOT / name).rglob("*.py")))
    result = {}
    for path in files:
        relative = path.relative_to(ROOT).as_posix()
        check_public_path(relative)
        result[relative] = sha256(path)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path, help="New build output directory")
    parser.add_argument("--runtime-archive", required=True, type=Path,
                        help="Original v4.2.0 offline ZIP, verified before any runtime files are copied")
    parser.add_argument("--conda-package-cache", required=True, type=Path,
                        help="Conda's extracted package cache (usually <conda root>/pkgs)")
    args = parser.parse_args()
    verify_pin_versions()
    inputs = build_inputs()
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    dist, work = output / "dist", output / "work"
    for name in ("WeChatExport", "WeChatMCP"):
        build_application(name, dist, work)
    if inputs != build_inputs():
        raise RuntimeError("Source files changed during the build")
    bundle, mcp = dist / "WeChatExport", dist / "WeChatMCP"
    install_mcp(mcp, bundle)
    shutil.copy2(ROOT / "README.md", bundle / "README.md")
    for path in ("docs/images/main.png", "docs/images/import.png", "skills/wechat-chat-history/SKILL.md",
                 "skills/wechat-chat-history/agents/openai.yaml"):
        target = bundle / path
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / path, target)
    runtime = copy_runtime(args.runtime_archive.resolve(), bundle)
    packages = collect_licenses(bundle)
    conda = collect_conda_licenses(bundle, args.conda_package_cache.resolve())
    app_members = {name: inspect_application(bundle / name)
                   for name in ("WeChatExport.exe", "WeChatMCP.exe")}
    native_files = native_runtime_audit(bundle)
    inventory = []
    for path in sorted(bundle.rglob("*")):
        if path.is_file():
            relative = path.relative_to(bundle).as_posix()
            check_public_path(relative)
            inventory.append({"path": relative, "bytes": path.stat().st_size, "sha256": sha256(path)})
    write_json(output / "build-evidence.json",
               {"python": sys.version, "packages": packages, "conda": conda,
                "build_inputs": inputs, "runtime": runtime,
                "application_archives": app_members, "native_files": native_files, "bundle": inventory})
    print(bundle)


if __name__ == "__main__":
    main()
