"""CLI and per-user paths. Importing this module never loads a GUI toolkit."""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import os
from dataclasses import dataclass, replace
from pathlib import Path
from . import __version__
from .core import Settings


@dataclass(frozen=True)
class ProfilePaths:
    data: Path
    settings: Path
    cache: Path


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description='Feather — native GTK/WebKit browser with sleeping tabs')
    parser.add_argument('--version', action='version', version=f'Feather {__version__}')
    parser.add_argument('--private', action='store_true', help='Ephemeral browsing; explicit downloads still write files')
    parser.add_argument('--minimal', action='store_true', help='Soft target of 1 live tab, 60-second idle sleep')
    parser.add_argument('--software-rendering', action='store_true', help='Disable WebKit hardware compositing (may increase CPU use)')
    parser.add_argument('--fresh', action='store_true', help='Skip saved tab restoration; does not delete cookies or bookmarks')
    parser.add_argument('--profile', metavar='DIRECTORY', help='Use a separate profile directory')
    parser.add_argument('--ql-config', metavar='FILE',
                        help='QL site registry; defaults to ql.json beside this profile\'s settings')
    checks = parser.add_mutually_exclusive_group()
    checks.add_argument('--check', action='store_true', help='Check native runtime dependencies without opening a window')
    checks.add_argument('--self-test', action='store_true', help='Run toolkit-independent unit and installer tests')
    checks.add_argument('--gui-test', action='store_true', help='Run real WebKit tests in an isolated ephemeral profile; requires a desktop')
    parser.add_argument('urls', nargs='*', help='Addresses, search strings, or absolute file paths')
    return parser.parse_args(argv)


def profile_paths(custom: str | None, env=None, home: Path | None = None) -> ProfilePaths:
    env = os.environ if env is None else env
    home = Path.home() if home is None else home
    if custom:
        root = Path(custom).expanduser().resolve()
        return ProfilePaths(root, root/'settings.json', root/'cache')
    def xdg(name, default):
        candidate = Path(env.get(name) or default)
        return candidate if candidate.is_absolute() else home/default
    return ProfilePaths(xdg('XDG_DATA_HOME', home/'.local/share')/'feather',
                        xdg('XDG_CONFIG_HOME', home/'.config')/'feather/settings.json',
                        xdg('XDG_CACHE_HOME', home/'.cache')/'feather')


def application_id(paths: ProfilePaths, private: bool) -> str:
    digest = hashlib.sha256(str(paths.data.resolve()).encode()).hexdigest()[:24]
    return f'org.feather.Browser.p{digest}' + ('.Private' if private else '')


def apply_modes(settings: Settings, options) -> Settings:
    return replace(settings, max_live_tabs=1, idle_seconds=60) if options.minimal else settings


class ProfileLock:
    """Kernel lock, not a stale PID file. Never disable WebKit's own locking."""
    def __init__(self, data: Path):
        self.data = data
        self.fd = None

    def acquire(self):
        self.data.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(self.data/'.profile.lock', os.O_CREAT | os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            os.close(fd)
            raise RuntimeError('This profile is already in use. Close the other instance or use --profile DIRECTORY.') from exc
        except Exception:
            os.close(fd)
            raise
        self.fd = fd

    def close(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None


def check_runtime() -> int:
    print(f'Feather {__version__}; system Python {os.sys.version.split()[0]}')
    try:
        import gi
        gi.require_version('Gtk', '4.0')
        gi.require_version('Adw', '1')
        gi.require_version('WebKit', '6.0')
        gi.require_version('Soup', '3.0')
        from gi.repository import Gtk, Adw, WebKit, Soup
        print(f'GTK {Gtk.get_major_version()}.{Gtk.get_minor_version()}.{Gtk.get_micro_version()}')
        print(f'libadwaita {Adw.get_major_version()}.{Adw.get_minor_version()}.{Adw.get_micro_version()}')
        print(f'WebKitGTK {WebKit.get_major_version()}.{WebKit.get_minor_version()}.{WebKit.get_micro_version()} (API 6.0)')
        if (Adw.get_major_version(), Adw.get_minor_version()) < (1, 2):
            raise RuntimeError('libadwaita >= 1.2 is required')
        for cls, methods in ((WebKit.NetworkSession, ('new', 'new_ephemeral', 'set_tls_errors_policy')),
                             (WebKit.WebView, ('get_network_session', 'get_session_state', 'get_display_capture_state')),
                             (WebKit.UserScript, ('new_for_world',)),
                             (WebKit.WebContext, ('register_uri_scheme', 'get_security_manager')),
                             (WebKit.URISchemeRequest, ('get_http_method', 'get_http_headers',
                                                       'get_http_body', 'finish_with_response', 'finish_error')),
                             (WebKit.URISchemeResponse, ('new', 'set_content_type', 'set_status', 'set_http_headers')),
                             (WebKit.SecurityManager, ('register_uri_scheme_as_secure',
                                                      'register_uri_scheme_as_cors_enabled',
                                                      'register_uri_scheme_as_display_isolated')),
                             (Soup.MessageHeaders, ('new', 'append')),
                             (Adw.TabView, ('close_page_finish',))):
            for method in methods:
                if not hasattr(cls, method):
                    raise RuntimeError(f'Missing native API: {cls.__name__}.{method}')
    except (ImportError, ValueError, RuntimeError) as exc:
        print(f'Runtime not ready: {exc}')
        print('On Fedora: sudo dnf install python3-gobject gtk4 libadwaita webkitgtk6.0')
        return 1
    print('Runtime imports and API checks passed. This is not a rendering, GPU, codec or website test.')
    return 0
