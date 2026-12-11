"""Toolkit-independent address policy, settings, and resource decisions."""
from __future__ import annotations

import ipaddress
import json
import os
import re
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path
from urllib.parse import quote_plus, urlsplit

SEARCH = 'https://duckduckgo.com/?q='
EXTERNAL_SCHEMES = frozenset({'mailto', 'tel', 'magnet'})


def _validate_url(uri: str) -> str:
    try:
        parts = urlsplit(uri)
        if parts.scheme in ('http', 'https'):
            if not parts.hostname or any(c.isspace() for c in parts.netloc):
                raise ValueError('The address needs a valid host name.')
            if '\\' in parts.netloc:
                raise ValueError('Backslashes are not allowed in the host name.')
            if parts.username is not None or parts.password is not None:
                raise ValueError('Do not put a username or password in the address. Use the site login.')
            _ = parts.port  # Validate port range and syntax.
        elif parts.scheme == 'ql':
            # Reuse the transport's authority and target grammar without loading
            # QCS or its cryptographic dependencies into the browser process.
            from .ql_transport import parse_ql_uri
            authority, _target = parse_ql_uri(uri)
            if not parts.netloc.isascii():
                # WebKit percent-escapes a custom-scheme Unicode host instead of
                # applying IDNA. Normalize typed names before handing it a URI,
                # preserving whether the browser origin has an explicit port.
                host = authority.rsplit(':', 1)[0]
                netloc = host + (f':{parts.port}' if parts.port is not None else '')
                start = uri.index('://') + 3
                # Replacing only the authority also retains explicit empty ?/#.
                return uri[:start] + netloc + uri[start + len(parts.netloc):]
        elif parts.scheme == 'file':
            if parts.netloc not in ('', 'localhost') or not parts.path.startswith('/'):
                raise ValueError('Only local file addresses are supported.')
        elif uri != 'about:blank':
            raise ValueError('This address type is not allowed in the location bar.')
    except (ValueError, UnicodeError) as exc:
        raise ValueError(str(exc)) from exc
    return uri


def normalize_input(text: str) -> str:
    """Interpret typed input without ever executing javascript: or data: URLs."""
    if not isinstance(text, str) or len(text) > 16384:
        raise ValueError('The address is not valid or is too long.')
    if any(ord(c) < 32 or ord(c) == 127 for c in text):
        raise ValueError('The address contains control characters.')
    text = text.strip()
    if not text:
        return 'about:blank'
    if text.startswith('?'):
        return SEARCH + quote_plus(text[1:].strip())
    if text.startswith('//'):
        return _validate_url('https:' + text)
    if text.startswith(('/', '~/')):
        return Path(text).expanduser().absolute().as_uri()
    # host:port must be distinguished from a URI scheme before urlsplit.
    hostport = bool(re.match(r'^(?:[\w.-]+|\[[0-9a-fA-F:]+\]):\d+(?:[/?#]|$)', text))
    explicit = bool(re.match(r'^[A-Za-z][A-Za-z0-9+.-]*:', text)) and not hostport
    if explicit:
        return _validate_url(text)
    if any(c.isspace() for c in text):
        return SEARCH + quote_plus(text)
    try:
        parts = urlsplit('//' + text)
        host = parts.hostname or ''
        _ = parts.port
    except ValueError as exc:
        raise ValueError('Invalid host or port.') from exc
    looks_like_host = hostport or '.' in host or host == 'localhost' or ':' in host
    if not looks_like_host:
        return SEARCH + quote_plus(text)
    local = host == 'localhost' or host.endswith(('.localhost', '.local', '.lan'))
    try:
        ip = ipaddress.ip_address(host)
        local = ip.is_private or ip.is_loopback or ip.is_link_local
    except ValueError:
        pass
    return _validate_url(('http://' if local else 'https://') + text)


def navigation_kind(uri: str, from_web: bool = False) -> str:
    """Classify navigation, not subresources. External launches still need consent."""
    if not isinstance(uri, str) or len(uri) > 65536 or any(ord(c) < 32 or ord(c) == 127 for c in uri):
        return 'deny'
    try:
        scheme = urlsplit(uri).scheme.lower()
        if scheme in ('http', 'https', 'ql'):
            _validate_url(uri)
            return 'web'
        if uri == 'about:blank' or (scheme == 'blob' and from_web):
            return 'web'
        # WebKit uses this internal address for an iframe's inline HTML. It is
        # not an address users can open or a restorable session destination.
        if uri == 'about:srcdoc' and from_web:
            return 'web'
        if scheme == 'file' and not from_web:
            _validate_url(uri)
            return 'web'
        if scheme in EXTERNAL_SCHEMES:
            return 'external'
    except ValueError:
        pass
    return 'deny'


def session_uri(uri: str) -> str | None:
    """Only persist restorable addresses; never credentials or transient blob/data."""
    if not isinstance(uri, str) or len(uri) > 16384:
        return None
    try:
        if navigation_kind(uri) == 'web':
            return uri
    except ValueError:
        pass
    return None


def safe_filename(name: str) -> str:
    name = str(name or '').replace('\\', '/').split('/')[-1]
    name = ''.join(c for c in name if ord(c) >= 32 and ord(c) != 127)
    name = name.strip().lstrip('.')[:180]
    return name or 'download'


@dataclass(frozen=True)
class Settings:
    max_live_tabs: int = 3
    idle_seconds: int = 300
    restore_session: bool = True
    tracking_prevention: bool = True
    block_autoplay: bool = True
    save_history: bool = True

    def __post_init__(self):
        if type(self.max_live_tabs) is not int or not 1 <= self.max_live_tabs <= 32:
            raise ValueError('max_live_tabs must be an integer from 1 to 32.')
        if type(self.idle_seconds) is not int or not (self.idle_seconds == 0 or 60 <= self.idle_seconds <= 86400):
            raise ValueError('idle_seconds must be 0 (off), or 60–86400.')
        for key in ('restore_session', 'tracking_prevention', 'block_autoplay', 'save_history'):
            if type(getattr(self, key)) is not bool:
                raise ValueError(f'{key} must be true or false.')

    @classmethod
    def from_dict(cls, data: dict) -> 'Settings':
        if not isinstance(data, dict):
            raise ValueError('Settings must be a JSON object.')
        try:
            return cls(**data)
        except TypeError as exc:
            raise ValueError('Unknown settings key: ' + str(exc)) from exc

    @classmethod
    def load(cls, path: Path) -> 'Settings':
        if not path.exists():
            return cls()
        try:
            if path.stat().st_size > 65536:
                raise ValueError('Settings file is too large.')
            return cls.from_dict(json.loads(path.read_text(encoding='utf-8')))
        except (json.JSONDecodeError, UnicodeError) as exc:
            raise ValueError(f'Cannot parse {path}; the original file was not changed.') from exc

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd, temporary = tempfile.mkstemp(prefix='.settings-', dir=path.parent)
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as stream:
                json.dump(asdict(self), stream, indent=2)
                stream.write('\n')
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)


@dataclass(frozen=True)
class TabSnapshot:
    key: str
    live: bool
    last_used: float
    active: bool = False
    keep_awake: bool = False
    dirty: bool = False
    audio: bool = False
    capturing: bool = False
    loading: bool = False
    inspecting: bool = False

    @property
    def protected(self) -> bool:
        return any((self.active, self.keep_awake, self.dirty, self.audio,
                    self.capturing, self.loading, self.inspecting))


def eviction_candidates(tabs: list[TabSnapshot], max_live: int, idle: int,
                        now: float, downloads: bool = False) -> list[str]:
    """Pure soft-target policy. Protection takes precedence over memory savings."""
    if downloads:
        return []
    live_count = sum(t.live for t in tabs)
    chosen: list[str] = []
    for tab in sorted(tabs, key=lambda t: t.last_used):
        if not tab.live or tab.protected:
            continue
        if live_count > max_live or (idle > 0 and now - tab.last_used >= idle):
            chosen.append(tab.key)
            live_count -= 1
    return chosen


def process_tree_usage(root_pid: int) -> dict:
    """On-demand Linux process-tree snapshot. RSS may double-count shared pages."""
    parents = {}
    for entry in Path('/proc').iterdir():
        if not entry.name.isdigit():
            continue
        try:
            stat = (entry / 'stat').read_text()
            parents[int(entry.name)] = int(stat[stat.rfind(')') + 2:].split()[1])
        except (OSError, ValueError, IndexError):
            continue
    pids = {root_pid}
    while True:
        expanded = pids | {pid for pid, parent in parents.items() if parent in pids}
        if expanded == pids:
            break
        pids = expanded
    rss = pss = 0
    pss_complete = True
    for pid in pids:
        try:
            for line in Path(f'/proc/{pid}/status').read_text().splitlines():
                if line.startswith('VmRSS:'):
                    rss += int(line.split()[1]) * 1024
            lines = Path(f'/proc/{pid}/smaps_rollup').read_text().splitlines()
            pss += sum(int(line.split()[1]) * 1024 for line in lines if line.startswith('Pss:'))
        except (OSError, ValueError):
            pss_complete = False
    return {'processes': len(pids), 'rss_bytes': rss,
            'pss_bytes': pss if pss_complete else None}


class NavigationGuard:
    """Do not turn a provisional WebView URI into permission to read local files."""
    def __init__(self):
        self.local_document = False
        self.pending_native_file = None

    def authorize_native(self, uri: str) -> None:
        self.pending_native_file = uri if uri.startswith('file:') else None

    def committed(self, uri: str) -> None:
        self.local_document = uri.startswith('file:')
        self.pending_native_file = None

    def decide(self, uri: str, user_gesture: bool = False) -> str:
        native_file = uri == self.pending_native_file
        # A different navigation revokes the one-shot grant, including redirects.
        self.pending_native_file = None
        local = native_file or (self.local_document and user_gesture)
        return navigation_kind(uri, from_web=not local)


def observed_uri(current: str, candidate: str | None, loading: bool) -> str:
    """Only same-origin completed SPA changes may update a URI notification.

    New/cross-origin destinations become authoritative on load COMMITTED, or
    explicit native navigation, never through a provisional notification. This
    also prevents rejected file: navigations becoming trusted on session restore.
    """
    if loading or not candidate or session_uri(candidate) is None:
        return current
    try:
        old, new = urlsplit(current), urlsplit(candidate)
        if (old.scheme, old.hostname, old.port) == (new.scheme, new.hostname, new.port):
            return candidate
    except ValueError:
        pass
    return current
