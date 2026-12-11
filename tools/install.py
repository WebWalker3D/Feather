#!/usr/bin/python3
"""Per-user installer. Engine dependencies stay in Fedora's package manager."""
from __future__ import annotations
import argparse
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

MARKER = 'Feather browser managed installation v1'
SOURCE = Path(__file__).resolve().parents[1]


@dataclass(frozen=True)
class InstallPaths:
    app: Path
    launcher: Path
    desktop: Path


def paths_for(home: Path, env) -> InstallPaths:
    data = Path(env.get('XDG_DATA_HOME') or home/'.local/share')
    if not data.is_absolute():
        data = home/'.local/share'
    return InstallPaths(data/'feather-app', home/'.local/bin/feather',
                        data/'applications/org.feather.Browser.desktop')


def desktop_quote(value: str) -> str:
    if any(ord(c) < 32 for c in value) or '=' in value:
        raise ValueError('The install path contains a character not supported by desktop launchers.')
    value = value.replace('%', '%%')
    value = ''.join('\\' + c if c in '\\"`$' else c for c in value)
    return '"' + value.replace('\\', '\\\\') + '"'


def owned(path: Path, directory=False) -> bool:
    if path.is_symlink():
        return False
    marker = path/'.feather-install' if directory else path
    try:
        return marker.is_file() and MARKER in marker.read_text(encoding='utf-8')[:8192]
    except (OSError, UnicodeError):
        return False


def refuse_foreign(path: Path, directory=False):
    if (path.exists() or path.is_symlink()) and not owned(path, directory):
        raise RuntimeError(f'Refusing to replace or delete an unrecognized path: {path}')


def atomic_text(path: Path, text: str, mode: int):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix='.feather-', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(name, mode)
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def install(source: Path, home: Path, env) -> InstallPaths:
    paths = paths_for(home, env)
    backup = paths.app.with_name('feather-app.previous')
    for target, directory in ((paths.app, True), (backup, True), (paths.launcher, False), (paths.desktop, False)):
        refuse_foreign(target, directory)
    executable = desktop_quote(str(paths.launcher))
    if not (source/'launcher.py').is_file():
        raise RuntimeError('The source bundle is incomplete: launcher.py is missing.')
    paths.app.parent.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix='.feather-stage-', dir=paths.app.parent))
    try:
        shutil.copytree(source, stage, dirs_exist_ok=True,
                        ignore=shutil.ignore_patterns('.git', '__pycache__', '*.pyc', '.test-profile', '.feather-install'))
        (stage/'.feather-install').write_text(MARKER + '\n')
        if backup.exists():
            shutil.rmtree(backup)
        if paths.app.exists():
            paths.app.rename(backup)
        try:
            stage.rename(paths.app)
        except Exception:
            if backup.exists() and not paths.app.exists():
                backup.rename(paths.app)
            raise
    finally:
        if stage.exists():
            shutil.rmtree(stage)
    launcher = '#!/bin/sh\n# ' + MARKER + '\nexec /usr/bin/python3 -I ' + shlex.quote(str(paths.app/'launcher.py')) + ' "$@"\n'
    atomic_text(paths.launcher, launcher, 0o755)
    desktop = f'''[Desktop Entry]
# {MARKER}
Type=Application
Name=Feather Browser
GenericName=Web Browser
Comment=Native web browser with sleeping tabs
Exec={executable} %U
Icon=web-browser-symbolic
Terminal=false
StartupNotify=true
Categories=Network;WebBrowser;
MimeType=text/html;x-scheme-handler/http;x-scheme-handler/https;x-scheme-handler/ql;
Actions=Private;Minimal;

[Desktop Action Private]
Name=Private browsing
Exec={executable} --private

[Desktop Action Minimal]
Name=Minimal mode
Exec={executable} --minimal
'''
    atomic_text(paths.desktop, desktop, 0o644)
    return paths


def uninstall(home: Path, env) -> None:
    paths = paths_for(home, env)
    backup = paths.app.with_name('feather-app.previous')
    targets = ((paths.launcher, False), (paths.desktop, False), (backup, True), (paths.app, True))
    for target, directory in targets:
        refuse_foreign(target, directory)
    for target, directory in targets:
        if target.exists():
            shutil.rmtree(target) if directory else target.unlink()
    # Deliberately never touch ~/.local/share/feather, ~/.config/feather,
    # ~/.cache/feather, custom profiles, Firefox files or downloaded files.


def main(argv=None):
    parser = argparse.ArgumentParser(description='Install or uninstall Feather for the current user')
    parser.add_argument('action', choices=['install', 'uninstall'])
    parser.add_argument('--no-deps', action='store_true', help='Do not run DNF; native dependencies must already be installed')
    args = parser.parse_args(argv)
    if os.geteuid() == 0:
        parser.error('Run as your normal user, without sudo. Only the DNF step uses sudo.')
    home, env = Path.home(), os.environ
    try:
        if args.action == 'uninstall':
            uninstall(home, env)
            print('Feather application removed. Profiles, bookmarks, cookies, history and downloads were preserved.')
        else:
            if not args.no_deps:
                if Path('/run/ostree-booted').exists():
                    raise RuntimeError('This installer targets regular DNF Fedora. On an immutable Fedora system, '
                                       'provision the GTK/WebKit dependencies separately, then use --no-deps.')
                if not shutil.which('dnf'):
                    raise RuntimeError('DNF was not found. This installer targets Fedora. Use --no-deps only '
                                       'when the documented native dependencies are already available.')
                subprocess.run(['sudo', 'dnf', 'install', 'python3-gobject', 'gtk4', 'libadwaita', 'webkitgtk6.0'], check=True)
            subprocess.run(['/usr/bin/python3', '-I', str(SOURCE/'launcher.py'), '--check'], check=True)
            paths = install(SOURCE, home, env)
            print(f'Installed Feather. Start it from the application menu or run:\n  {paths.launcher}')
            print('Firefox and your default-browser preference were not changed.')
        updater = shutil.which('update-desktop-database')
        if updater:
            subprocess.run([updater, str(paths_for(home, env).desktop.parent)], check=False)
        return 0
    except (OSError, RuntimeError, ValueError, subprocess.CalledProcessError) as exc:
        print(f'Feather installer: {exc}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
