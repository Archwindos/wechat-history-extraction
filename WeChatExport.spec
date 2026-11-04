# -*- mode: python ; coding: utf-8 -*-
from pathlib import Path
import sys

from PyInstaller.utils.hooks import collect_data_files, collect_dynamic_libs

root = Path(SPECPATH)
datas = collect_data_files('imageio_ffmpeg', includes=['binaries/*.exe'])
binaries = collect_dynamic_libs('pymupdf')
# App-local MSVC runtime: loading Python/Frida/MuPDF must not require an installer.
for name in ('vcruntime140.dll', 'vcruntime140_1.dll', 'msvcp140.dll'):
    candidates = (Path(sys.prefix) / name, Path(sys.prefix) / 'Library/bin' / name)
    source = next((path for path in candidates if path.is_file()), None)
    if source is None:
        raise FileNotFoundError(f'Missing redistributable runtime: {name}')
    binaries.append((str(source), '.'))


a = Analysis(
    [str(root / 'app.py')],
    pathex=[str(root / path) for path in ('vendor/wechat-decrypt',
            'vendor/wechat-decrypt/scripts/common', 'vendor/wechat-decrypt/scripts/windows')],
    binaries=binaries,
    datas=datas,
    hiddenimports=['win32timezone', 'win32com.client', 'pythoncom', 'pywintypes',
                   'imageio_ffmpeg.binaries', 'frida', 'zstandard.backend_c'],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=['reportlab', 'pytest', 'numpy', 'scipy', 'matplotlib', 'pandas',
              'IPython', 'lxml', 'cryptography', 'fontTools', 'Crypto.SelfTest',
              'pip', 'setuptools', 'wheel', 'unittest', 'doctest', 'test',
              'zstandard.backend_cffi', 'zstandard._cffi',
              # The application uses Tk and dynamic COM, not PythonWin's MFC UI.
              'pywin', 'win32ui', 'win32com.client.combrowse', 'win32com.client.tlbrowse'],
    noarchive=False,
    optimize=0,
)
# Windows 10+ supplies UCRT/API sets. Keep the separately redistributable VC DLLs.
def operating_system_runtime(entry):
    name = entry[0].replace('\\', '/').rsplit('/', 1)[-1].lower()
    return name.startswith('api-ms-win-') or name == 'ucrtbase.dll'


for collection in (a.datas, a.binaries):
    collection[:] = [entry for entry in collection
                     if not operating_system_runtime(entry)]
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='WeChatExport',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    contents_directory='_internal',
)

coll = COLLECT(exe, a.binaries, a.datas, strip=False, upx=False, name='WeChatExport')

