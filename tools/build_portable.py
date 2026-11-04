"""Build the Windows onedir application, optional TeX runtime and source bundle.

Run with the intended build Python. This never reads account data or replaces
the live release directory. Licenses and inventories are generated build assets.
"""
from __future__ import annotations

import argparse
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
import hashlib
from importlib import metadata
import json
from pathlib import Path
import shutil
import subprocess
import sys
import urllib.request


ROOT = Path(__file__).resolve().parents[1]
PACKAGES = ('frida', 'pillow', 'pycryptodome', 'zstandard', 'pymupdf',
            'imageio-ffmpeg', 'pywin32', 'pyinstaller', 'cffi', 'packaging',
            'defusedxml', 'typing_extensions')


def sha256(path):
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()


def dump(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')


def package_inventory():
    result = []
    for name in PACKAGES:
        try:
            dist = metadata.distribution(name)
        except metadata.PackageNotFoundError:
            continue
        files = {Path(dist.locate_file(file)).resolve() for file in dist.files or ()}
        files = [path for path in files if path.is_file()]
        result.append({'name': name, 'version': dist.version,
                       'installed_bytes': sum(path.stat().st_size for path in files)})
    return result


def copy_tree(source, target):
    if not source.is_dir():
        raise FileNotFoundError(source)
    shutil.copytree(source, target, dirs_exist_ok=True)


def collect_licenses(bundle, cache, extra_dirs):
    target = bundle / 'licenses'
    target.mkdir(parents=True, exist_ok=True)
    for name in ('native', 'python', 'tcl-tk', 'upstream'):
        copy_tree(cache / name, target / name)
    shutil.copy2(ROOT / 'LICENSE', target / 'PROJECT-LICENSE.txt')
    # Copy the original license/notice files belonging to installed packages.
    for name in PACKAGES:
        try:
            dist = metadata.distribution(name)
        except metadata.PackageNotFoundError:
            continue
        for relative in dist.files or ():
            path = Path(relative)
            if (path.is_absolute() or '..' in path.parts
                    or not path.name.lower().startswith(('license', 'copying', 'notice', 'authors'))):
                continue
            source = Path(dist.locate_file(relative))
            if not source.is_file():
                continue
            destination = target / 'python-packages' / f'{name}-{dist.version}' / path
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, destination)
    for source in extra_dirs:
        copy_tree(source, target / 'additional' / source.name)

    frida_version = metadata.version('frida')
    ffmpeg = next((bundle / '_internal/imageio_ffmpeg/binaries').glob('ffmpeg*.exe'))
    version_text = subprocess.check_output([str(ffmpeg), '-version'], text=True,
                                         encoding='utf-8', stderr=subprocess.STDOUT)
    license_text = subprocess.check_output([str(ffmpeg), '-L'], text=True,
                                         encoding='utf-8', stderr=subprocess.STDOUT)
    ffmpeg_version = version_text.splitlines()[0].split()[2].split('-')[0]
    ffmpeg_target = target / f'FFmpeg-{ffmpeg_version}'
    ffmpeg_target.mkdir(exist_ok=True)
    (ffmpeg_target / 'BINARY-VERSION.txt').write_text(version_text, encoding='utf-8')
    (ffmpeg_target / 'BINARY-LICENSE.txt').write_text(license_text, encoding='utf-8')
    notices = {
        f'Frida-{frida_version}/CORE-COPYING':
            f'https://raw.githubusercontent.com/frida/frida-core/{frida_version}/COPYING',
        f'Frida-{frida_version}/GUM-COPYING':
            f'https://raw.githubusercontent.com/frida/frida-gum/{frida_version}/COPYING',
        f'Frida-{frida_version}/COPYING.LIB':
            'https://raw.githubusercontent.com/wxWidgets/wxWidgets/v3.2.8/docs/lgpl.txt',
    }
    for name in ('COPYING.GPLv2', 'COPYING.GPLv3', 'COPYING.LGPLv2.1', 'COPYING.LGPLv3', 'LICENSE.md'):
        notices[f'FFmpeg-{ffmpeg_version}/{name}'] = (
            f'https://raw.githubusercontent.com/FFmpeg/FFmpeg/n{ffmpeg_version}/{name}')

    def download(item):
        relative, url = item
        # requests honors this build machine's HTTPS proxy configuration. It is
        # build-only; a plain Python installation can use the stdlib fallback.
        try:
            import requests
        except ImportError:
            request = urllib.request.Request(url, headers={'User-Agent': 'WeChatExport-build/1.0'})
            with urllib.request.urlopen(request, timeout=30) as response:
                content = response.read()
        else:
            response = requests.get(url, timeout=30)
            response.raise_for_status()
            content = response.content
        path = target / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        return {'file': relative, 'url': url, 'sha256': sha256(path)}

    with ThreadPoolExecutor(max_workers=6) as pool:
        downloads = list(pool.map(download, notices.items()))
    vc = []
    for path in (Path(sys.prefix) / 'conda-meta').glob('vc14_runtime-*.json'):
        data = json.loads(path.read_text(encoding='utf-8'))
        vc.append({key: data.get(key) for key in ('name', 'version', 'build', 'url', 'sha256', 'license')})
    dump(target / 'BUILD-PROVENANCE.json', {
        'downloaded_notices': downloads,
        'frida': {'version': frida_version, 'source': f'https://github.com/frida/frida/tree/{frida_version}',
                  'python_source': f'https://github.com/frida/frida-python/tree/{frida_version}',
                  'binary_sha256': sha256(bundle / '_internal/frida/_frida.pyd')},
        'ffmpeg': {'version': ffmpeg_version, 'binary_sha256': sha256(ffmpeg),
                   'wheel_source': 'https://github.com/imageio/imageio-ffmpeg/tree/v' + metadata.version('imageio-ffmpeg'),
                   'binary_origin': 'https://www.gyan.dev/ffmpeg/builds/',
                   'ffmpeg_source': f'https://github.com/FFmpeg/FFmpeg/tree/n{ffmpeg_version}',
                   'complete_static_dependency_corresponding_source_verified': False},
        'msvc': {'installed_package': vc,
                 'redistribution_list': 'https://learn.microsoft.com/en-us/visualstudio/releases/2022/redistribution',
                 'dlls': [{'file': path.name, 'sha256': sha256(path)}
                          for path in sorted((bundle / '_internal').glob('*140*.dll'))]},
        'native_notices_cache': 'matching-version release-licenses input',
    })
    lines = [f'{sha256(path)}  {path.relative_to(target).as_posix()}'
             for path in sorted(target.rglob('*')) if path.is_file() and path.name != 'FILE_HASHES.sha256']
    (target / 'FILE_HASHES.sha256').write_text('\n'.join(lines) + '\n', encoding='utf-8')


def category(path):
    parts = path.parts
    lower = path.as_posix().lower()
    if parts[0] in ('licenses', 'sources', 'runtime'):
        return parts[0]
    if 'frida/' in lower:
        return 'Frida'
    if 'imageio_ffmpeg/' in lower:
        return 'FFmpeg'
    if 'pymupdf/' in lower:
        return 'PyMuPDF'
    if 'pil/' in lower:
        return 'Pillow'
    if 'crypto/' in lower:
        return 'PyCryptodome'
    if 'zstandard/' in lower:
        return 'Zstandard'
    if any(value in lower for value in ('_tcl_data/', '_tk_data/', 'tcl8/', 'tcl86', 'tk86', '_tkinter')):
        return 'Tcl-Tk'
    if any(value in lower for value in ('win32', 'pythoncom', 'pywintypes')):
        return 'Win32'
    if path.name.lower().startswith(('msvcp140', 'vcruntime140', 'concrt140')):
        return 'MSVC'
    return 'Python-and-application'


def bundle_inventory(bundle):
    groups = defaultdict(lambda: {'bytes': 0, 'files': 0})
    files = []
    for path in sorted(bundle.rglob('*')):
        if not path.is_file():
            continue
        relative = path.relative_to(bundle)
        size = path.stat().st_size
        key = category(relative)
        groups[key]['bytes'] += size
        groups[key]['files'] += 1
        files.append({'file': relative.as_posix(), 'bytes': size, 'sha256': sha256(path), 'category': key})
    return {'total_bytes': sum(row['bytes'] for row in files), 'categories': dict(groups), 'files': files}


def native_runtime_audit(bundle):
    """Audit app-local MSVC/MFC imports without trusting an installed VC runtime."""
    import pefile  # A PyInstaller build dependency; never shipped for this check.

    core = bundle / '_internal'
    core_names = {path.name.lower() for path in core.rglob('*') if path.is_file()}
    report = {'native_files': 0, 'runtime_imports': [], 'missing': []}
    prefixes = ('msvcp1', 'msvcr1', 'vcruntime', 'concrt', 'mfc1', 'vccorlib', 'vcamp')
    for path in sorted(bundle.rglob('*')):
        if not path.is_file() or path.suffix.lower() not in ('.exe', '.dll', '.pyd'):
            continue
        report['native_files'] += 1
        local_names = core_names if path.is_relative_to(core) else {
            sibling.name.lower() for sibling in path.parent.iterdir() if sibling.is_file()}
        pe = pefile.PE(str(path), fast_load=True)
        try:
            pe.parse_data_directories(directories=[pefile.DIRECTORY_ENTRY['IMAGE_DIRECTORY_ENTRY_IMPORT'],
                                                   pefile.DIRECTORY_ENTRY['IMAGE_DIRECTORY_ENTRY_DELAY_IMPORT']])
            for entry in (list(getattr(pe, 'DIRECTORY_ENTRY_IMPORT', []))
                          + list(getattr(pe, 'DIRECTORY_ENTRY_DELAY_IMPORT', []))):
                name = entry.dll.decode('ascii').lower()
                if not name.startswith(prefixes):
                    continue
                row = {'file': path.relative_to(bundle).as_posix(), 'import': name}
                report['runtime_imports'].append(row)
                if name not in local_names:
                    report['missing'].append(row)
        finally:
            pe.close()
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dist-dir', type=Path, default=ROOT / 'output/portable-build/core')
    parser.add_argument('--work-dir', type=Path, default=ROOT / 'output/portable-build/core/work')
    parser.add_argument('--licenses-dir', type=Path, default=ROOT.parent / '.wechat-publish/release-licenses')
    parser.add_argument('--extra-licenses-dir', type=Path, action='append', default=[])
    parser.add_argument('--tex-dir', type=Path)
    parser.add_argument('--fonts-dir', type=Path)
    parser.add_argument('--source-archive', type=Path, action='append', default=[])
    parser.add_argument('--skip-build', action='store_true', help='Assemble an existing onedir build.')
    args = parser.parse_args()
    dist = args.dist_dir.resolve()
    bundle = dist / 'WeChatExport'
    if bundle.is_relative_to(ROOT / 'release') or bundle.is_relative_to(ROOT / 'private-data'):
        parser.error('Build output must not replace live release or account data.')
    dist.mkdir(parents=True, exist_ok=True)
    dump(dist / 'installed-dependencies.json', {'python': sys.version, 'packages': package_inventory()})
    if not args.skip_build:
        print('Building standalone onedir application...', flush=True)
        subprocess.run([sys.executable, '-m', 'PyInstaller', '--noconfirm', '--clean',
                        '--distpath', str(dist), '--workpath', str(args.work_dir.resolve()),
                        str(ROOT / 'WeChatExport.spec')], cwd=ROOT, check=True)
    if not (bundle / 'WeChatExport.exe').is_file():
        raise FileNotFoundError(bundle / 'WeChatExport.exe')
    if args.tex_dir:
        copy_tree(args.tex_dir.resolve(), bundle / 'runtime/tex')
    if args.fonts_dir:
        copy_tree(args.fonts_dir.resolve(), bundle / 'runtime/fonts')
    for archive in args.source_archive:
        if not archive.is_file():
            raise FileNotFoundError(archive)
        (bundle / 'sources').mkdir(exist_ok=True)
        shutil.copy2(archive, bundle / 'sources' / archive.name)
    print('Collecting original licenses and runtime provenance...', flush=True)
    collect_licenses(bundle, args.licenses_dir.resolve(), args.extra_licenses_dir)
    native = native_runtime_audit(bundle)
    dump(dist / 'native-runtime-audit.json', native)
    if native['missing']:
        raise RuntimeError(f"App-local MSVC/MFC dependency closure incomplete: {native['missing']}")
    inventory = bundle_inventory(bundle)
    dump(dist / 'core-inventory.json', inventory)
    print(json.dumps({'bundle': str(bundle), 'total_MiB': round(inventory['total_bytes'] / 2**20, 2),
                      'categories_MiB': {key: round(row['bytes'] / 2**20, 2)
                                         for key, row in inventory['categories'].items()}}, ensure_ascii=False), flush=True)


if __name__ == '__main__':
    main()
