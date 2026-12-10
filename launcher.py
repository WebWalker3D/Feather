#!/usr/bin/python3
"""Entry point; run with system Python -I, not a project virtual environment."""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
# -I excludes CWD/PYTHONPATH; only this application's absolute directory is added.
sys.path.insert(0, str(ROOT))
sys.dont_write_bytecode = True

from feather.cli import parse_args, profile_paths, check_runtime
from feather.core import normalize_input


def main(argv=None):
    options = parse_args(argv)
    if options.check:
        return check_runtime()
    if options.self_test:
        import unittest
        suite = unittest.defaultTestLoader.discover(str(ROOT/'tests'), pattern='test_*.py')
        return 0 if unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful() else 1
    if os.geteuid() == 0:
        print('Do not browse as root. Run Feather as your normal desktop user. '
              'No sandbox-bypass option is provided.', file=sys.stderr)
        return 1
    if os.environ.get('WEBKIT_DISABLE_SANDBOX_THIS_IS_DANGEROUS', '').lower() not in ('', '0', 'false'):
        print('Remove WEBKIT_DISABLE_SANDBOX_THIS_IS_DANGEROUS from your environment. '
              'Feather requires normal sandbox settings.', file=sys.stderr)
        return 1
    if not (os.environ.get('DISPLAY') or os.environ.get('WAYLAND_DISPLAY')):
        print('No desktop display found. Start Feather inside your Fedora desktop session.', file=sys.stderr)
        return 1
    os.umask(0o077)  # Browser-created profile and download files are user-private.
    if options.gui_test:
        if check_runtime():
            return 1
        import unittest
        suite = unittest.defaultTestLoader.discover(str(ROOT/'tests'), pattern='gui_smoke.py')
        return 0 if unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful() else 1
    try:
        uris = [normalize_input(value) for value in options.urls]
    except ValueError as exc:
        print(f'Invalid address: {exc}', file=sys.stderr)
        return 2
    try:
        from feather.application import BrowserApplication
    except (ImportError, ValueError) as exc:
        print(f'Native runtime unavailable: {exc}\nRun feather --check or reinstall the Fedora dependencies.', file=sys.stderr)
        return 1
    app = BrowserApplication(options, profile_paths(options.profile))
    result = app.run(['feather', *uris])
    return app.exit_code or result


if __name__ == '__main__':
    raise SystemExit(main())
