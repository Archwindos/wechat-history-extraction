# -*- mode: python ; coding: utf-8 -*-
from pathlib import Path
import sys


root = Path(SPECPATH)
# Ship the relevant app-local VC libraries for the standalone MCP executable.
binaries = []
for name in ('vcruntime140.dll', 'vcruntime140_1.dll', 'msvcp140.dll'):
    candidates = (Path(sys.prefix) / name, Path(sys.prefix) / 'Library/bin' / name)
    source = next((path for path in candidates if path.is_file()), None)
    if source is None:
        raise FileNotFoundError(f'Missing redistributable runtime: {name}')
    binaries.append((str(source), '.'))

a = Analysis(
    [str(root / 'mcp_server.py')],
    pathex=[str(root / path) for path in ('vendor/wechat-decrypt',
            'vendor/wechat-decrypt/scripts/common', 'vendor/wechat-decrypt/scripts/windows')],
    hiddenimports=['zstandard.backend_c'],
    binaries=binaries,
    excludes=[
        'extract_raw_key', 'cache_keys', 'wechat_exporter.cache_keys',
        'wechat_exporter.desktop', 'wechat_exporter.forwarded_export',
        'wechat_exporter.media', 'wechat_exporter.pdf_export',
        'Crypto.SelfTest', 'cryptography', 'frida', '_frida', 'fitz', 'pymupdf', 'PIL', 'tkinter',
        'imageio_ffmpeg', 'zstd', 'pyzstd', 'zstandard.backend_cffi',
        'zstandard._cffi', 'pyreadline3', 'logging.handlers', 'urllib.request',
        # PyCryptodome can use the standard library's ctypes on Windows.
        'cffi', '_cffi_backend',
    ],
)

# Windows 10+ supplies the UCRT, as in the desktop bundle.
for collection in (a.datas, a.binaries):
    collection[:] = [
        entry for entry in collection
        if not Path(entry[0]).name.lower().startswith('api-ms-win-')
        and Path(entry[0]).name.lower() != 'ucrtbase.dll'
    ]

exe = EXE(
    PYZ(a.pure),
    a.scripts,
    [],
    exclude_binaries=True,
    name='WeChatMCP',
    upx=False,
    console=True,
    contents_directory='_internal',
)
coll = COLLECT(exe, a.binaries, a.datas, upx=False, name='WeChatMCP')
