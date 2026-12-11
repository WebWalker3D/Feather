"""Pinned QLHttp transport, independent of GTK and optional QCS dependencies.

All public network methods belong off the GTK thread. Each configured origin
has a serialized, isolated subprocess; its QLS6 connection never changes
threads. The local registry selects executables and trust, never a webpage.
"""
from __future__ import annotations

import base64
import copy
from dataclasses import dataclass
import ipaddress
import json
import math
import os
from pathlib import Path
import re
import selectors
import stat
import subprocess
import sys
import threading
import time
from urllib.parse import unquote_to_bytes, urlsplit


MAX_BODY_BYTES = 16 * 1024 * 1024
MAX_MESSAGE_BYTES = ((MAX_BODY_BYTES + 2) // 3) * 4 + 262144
MAX_CONFIG_BYTES = 128 * 1024
MAX_WORKERS = 8
REQUEST_TIMEOUT_SECONDS = 30
_WORKER_PATH = Path(__file__).with_name('ql_worker.py').resolve()
_TOKEN = re.compile(r"^[a-z0-9!#$%&'*+.^_`|~-]{1,64}$")
_UNRESERVED = frozenset(b'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~')
_FORBIDDEN = frozenset({'host', 'connection', 'proxy-connection', 'keep-alive',
                        'upgrade', 'transfer-encoding', 'te', 'trailer', 'expect'})


class QLError(ValueError):
    """A user-readable configuration, transport or verified-response failure."""


class _QueueTimeout(QLError):
    """No bytes were submitted; another caller may still own the worker."""


@dataclass(frozen=True)
class QLResponse:
    status: int
    headers: tuple[tuple[str, str], ...]
    body: bytes


def _component(value: str, *, path: bool) -> str:
    result = []
    at = 0
    while at < len(value):
        char = value[at]
        if char == '%':
            escape = value[at + 1:at + 3]
            if len(escape) != 2 or not re.fullmatch(r'[0-9A-Fa-f]{2}', escape):
                raise QLError('Invalid percent escape in QL address')
            number = int(escape, 16)
            if path and (number < 32 or number in (127, 47, 92)):
                raise QLError('Encoded separators or controls are not allowed in QL paths')
            if not path and number in (0, 10, 13):
                raise QLError('Encoded controls are not allowed in QL queries')
            result.append(chr(number) if path and number in _UNRESERVED else f'%{number:02X}')
            at += 3
        else:
            result.append(char if ord(char) < 128 else ''.join(f'%{byte:02X}' for byte in char.encode('utf-8')))
            at += 1
    encoded = ''.join(result)
    if path:
        try:
            decoded = unquote_to_bytes(encoded).decode('utf-8', 'strict')
        except UnicodeError as error:
            raise QLError('QL paths must contain valid UTF-8') from error
        if any(part in ('.', '..') for part in decoded.split('/')):
            raise QLError('Dot segments are not allowed in QL paths')
    return encoded


def parse_ql_uri(uri: str) -> tuple[str, str]:
    """Return canonical authority and QLH1 target; fragments remain local."""
    if (not isinstance(uri, str) or len(uri) > 16384 or '\\' in uri
            or any(ord(char) < 33 or ord(char) == 127 or char.isspace() for char in uri)):
        raise QLError('Invalid QL address')
    try:
        parsed = urlsplit(uri)
    except ValueError as error:
        raise QLError('Invalid QL authority') from error
    authority = parsed.netloc
    if (parsed.scheme.lower() != 'ql' or not authority or '@' in authority
            or any(char in authority for char in '%[]')):
        raise QLError('QL addresses require a configured DNS name or IPv4 authority without credentials')
    if ':' in authority:
        host, port_text = authority.rsplit(':', 1)
        if not re.fullmatch(r'[1-9][0-9]{0,4}', port_text) or int(port_text) > 65535:
            raise QLError('Invalid QL port')
        port = int(port_text)
    else:
        host, port = authority, 443
    try:
        host = host.encode('idna').decode('ascii').lower()
    except UnicodeError as error:
        raise QLError('Invalid QL host name') from error
    if (len(host) > 253 or not host
            or any(not re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', label)
                   for label in host.split('.'))):
        raise QLError('Invalid QL host name')
    path = parsed.path or '/'
    if not path.startswith('/') or path.startswith('//'):
        raise QLError('QL requests require an origin-form path')
    target = _component(path, path=True)
    if '?' in uri.split('#', 1)[0]:
        target += '?' + _component(parsed.query, path=False)
    if len(target.encode('ascii')) > 8192:
        raise QLError('QL request target exceeds 8192 bytes')
    return f'{host}:{port}', target


def _field_pairs(fields) -> tuple[tuple[str, str], ...]:
    pairs = []
    size = 2
    try:
        for item in fields:
            if len(pairs) >= 64 or not isinstance(item, (tuple, list)) or len(item) != 2:
                raise QLError('QL headers exceed the field limit or have an invalid shape')
            name, value = item
            if not isinstance(name, str) or not isinstance(value, str):
                raise QLError('QL headers must contain text')
            name = name.lower()
            value = value.strip(' ')
            if not _TOKEN.fullmatch(name) or len(value) > 8192 or any(ord(char) < 32 or ord(char) > 126 for char in value):
                raise QLError('Invalid or oversized QL header')
            size += 3 + len(name) + len(value)
            if size > 16384:
                raise QLError('QL headers exceed 16384 bytes')
            pairs.append((name, value))
    except (TypeError, AttributeError) as error:
        raise QLError('Invalid QL headers') from error
    return tuple(pairs)


def _request_headers(headers) -> tuple[tuple[str, str], ...]:
    pairs = _field_pairs(headers)
    nominated = set()
    for name, value in pairs:
        if name == 'connection':
            nominated.update(token.strip().lower() for token in value.split(','))
    removed = _FORBIDDEN | nominated | {'content-length', 'accept-encoding'}
    collected = {}
    for name, value in pairs:
        if name in removed:
            continue
        if name == 'content-encoding' and value != 'identity':
            raise QLError('QLHttp accepts only identity content encoding')
        if name in collected:
            collected[name] += ('; ' if name == 'cookie' else ', ') + value
        else:
            collected[name] = value
    collected['accept-encoding'] = 'identity'
    return _field_pairs(tuple(sorted(collected.items())))


def _decode_response(message, request_id: int, method: str) -> QLResponse:
    if not isinstance(message, dict) or type(message.get('id')) is not int or message['id'] != request_id:
        raise QLError('QL worker returned an uncorrelated response')
    if 'error' in message:
        error = message['error']
        if not isinstance(error, str):
            raise QLError('QL worker returned an invalid error')
        raise QLError(''.join(char for char in error[:1024] if ord(char) >= 32 and ord(char) != 127))
    if set(message) != {'id', 'status', 'headers', 'body'} or type(message['status']) is not int or not 200 <= message['status'] <= 599:
        raise QLError('QL worker returned an invalid response status')
    fields = _field_pairs(message['headers'])
    previous = None
    for name, value in fields:
        if (name in _FORBIDDEN or previous is not None and
                (name < previous or name == previous and name != 'set-cookie')):
            raise QLError('QL worker returned invalid response headers')
        if name in ('content-encoding', 'accept-encoding') and value != 'identity':
            raise QLError('Unsupported QL response content encoding')
        previous = name
    encoded = message['body']
    if not isinstance(encoded, str) or len(encoded) > ((MAX_BODY_BYTES + 2) // 3) * 4:
        raise QLError('QL response exceeds the body limit')
    try:
        body = base64.b64decode(encoded, validate=True)
    except (ValueError, TypeError) as error:
        raise QLError('QL worker returned an invalid body') from error
    status = message['status']
    if len(body) > MAX_BODY_BYTES or (method == 'HEAD' or status in (204, 205, 304)) and body:
        raise QLError('QL response violates the body contract')
    length = dict(fields).get('content-length')
    if length is not None and (not re.fullmatch(r'0|[1-9][0-9]{0,19}', length)
            or status == 204 or method != 'HEAD' and status != 304 and int(length) != len(body)):
        raise QLError('QL response content length does not match verified bytes')
    return QLResponse(status, fields, body)


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise QLError('Duplicate key in QL configuration or worker message')
        result[key] = value
    return result


class _Worker:
    def __init__(self, python: str, config: Path | None, host: str | None, authority: str, *,
                 deadline=None, resolved_record=None, identity=None, valid_until=None):
        self.lock = threading.Lock()
        self.process = None
        self.buffer = bytearray()
        self.counter = 0
        self.timeout = 30.0
        self.max_body = MAX_BODY_BYTES
        self._closed = False
        self.valid_until = valid_until
        self._resolved_record = resolved_record
        self._arguments = [python, '-I', '-u', str(_WORKER_PATH), '--authority', authority]
        if resolved_record is None:
            self._arguments += ['--config', str(config), '--host', host]
        else:
            self._arguments += ['--resolved', '--identity', str(identity)]

    def _start(self, deadline):
        try:
            self.process = subprocess.Popen(
                self._arguments,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                bufsize=0, close_fds=True, start_new_session=True,
            )
            if self._closed:
                raise QLError('QL transport was closed during runtime startup')
            os.set_blocking(self.process.stdin.fileno(), False)
            os.set_blocking(self.process.stdout.fileno(), False)
            if self._resolved_record is not None:
                self._write({'record': self._resolved_record, 'valid_until': self.valid_until}, deadline)
            ready = self._read(min(deadline, time.monotonic() + 15))
            if not isinstance(ready, dict) or ready.get('ready') is not True:
                message = ready.get('error') if isinstance(ready, dict) else None
                raise QLError(message if isinstance(message, str) else 'QL worker did not initialize')
            timeout, limit = ready.get('timeout'), ready.get('max_body')
            if (type(timeout) not in (int, float) or not 0 < timeout <= 300
                    or type(limit) is not int or not 1 <= limit <= MAX_BODY_BYTES):
                raise QLError('QL worker returned invalid configured limits')
            self.timeout, self.max_body = float(timeout), limit
        except (OSError, ValueError) as error:
            self.close()
            raise QLError(f'Cannot start QL runtime: {error}. Check the python path and requirements-ql.txt.') from error

    @staticmethod
    def _wait(fd: int, event: int, deadline: float):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise QLError('QL request timed out; remote effects are unconfirmed')
        with selectors.DefaultSelector() as selector:
            selector.register(fd, event)
            if not selector.select(remaining):
                raise QLError('QL request timed out; remote effects are unconfirmed')

    def _read(self, deadline):
        while True:
            newline = self.buffer.find(b'\n')
            if newline >= 0:
                if newline > MAX_MESSAGE_BYTES:
                    raise QLError('QL worker message exceeds its size limit')
                line = bytes(self.buffer[:newline])
                del self.buffer[:newline + 1]
                try:
                    return json.loads(line, object_pairs_hook=_unique_object)
                except (ValueError, UnicodeError, RecursionError) as error:
                    raise QLError('QL worker returned invalid JSON') from error
            if len(self.buffer) > MAX_MESSAGE_BYTES:
                raise QLError('QL worker message exceeds its size limit')
            fd = self.process.stdout.fileno()
            self._wait(fd, selectors.EVENT_READ, deadline)
            try:
                chunk = os.read(fd, min(65536, MAX_MESSAGE_BYTES + 1 - len(self.buffer)))
            except BlockingIOError:
                continue
            if not chunk:
                raise QLError('QL runtime stopped before a verified response; remote effects are unconfirmed')
            self.buffer.extend(chunk)

    def _write(self, message, deadline):
        raw = json.dumps(message, separators=(',', ':'), ensure_ascii=True).encode('ascii') + b'\n'
        if len(raw) > MAX_MESSAGE_BYTES:
            raise QLError('QL worker request exceeds its size limit')
        remaining = memoryview(raw)
        fd = self.process.stdin.fileno()
        while remaining:
            self._wait(fd, selectors.EVENT_WRITE, deadline)
            try:
                written = os.write(fd, remaining)
            except BlockingIOError:
                continue
            if not written:
                raise QLError('QL runtime stopped while accepting the request; remote effects are unconfirmed')
            remaining = remaining[written:]

    def request(self, target, method, headers, body, *, deadline=None):
        deadline = deadline or time.monotonic() + REQUEST_TIMEOUT_SECONDS
        if not self.lock.acquire(timeout=max(0, deadline - time.monotonic())):
            raise _QueueTimeout('QL request expired before dispatch while another request was active')
        try:
            if time.monotonic() >= deadline:
                raise _QueueTimeout('QL request expired before dispatch')
            if self._closed:
                raise QLError('QL session was closed before this request was dispatched')
            if self.valid_until is not None and time.monotonic() >= self.valid_until:
                raise _QueueTimeout('QLdns route expired before dispatch; resolve again for a new request')
            if self.process is None:
                self._start(deadline)
            if self._closed:
                raise QLError('QL session was closed before this request was dispatched')
            if self.valid_until is not None and time.monotonic() >= self.valid_until:
                raise _QueueTimeout('QLdns route expired during runtime startup before dispatch')
            if len(body) > self.max_body:
                raise QLError('Request body exceeds this QL site\'s configured limit')
            self.counter += 1
            request_id = self.counter
            try:
                self._write({'id': request_id, 'target': target, 'method': method,
                             'headers': headers, 'body': base64.b64encode(body).decode('ascii'),
                             'deadline': deadline}, deadline)
                return _decode_response(self._read(deadline), request_id, method)
            except (OSError, ValueError) as error:
                self.close()
                if isinstance(error, QLError):
                    raise
                raise QLError('QL runtime failed; remote effects are unconfirmed') from error
        finally:
            self.lock.release()

    def close(self):
        self._closed = True
        process = self.process
        if process is None:
            return
        if process.poll() is None:
            try:
                process.terminate()
            except ProcessLookupError:
                pass
            try:
                process.wait(timeout=.5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=1)
        for stream in (process.stdin, process.stdout):
            if stream:
                try:
                    stream.close()
                except OSError:
                    pass


class QLTransport:
    def __init__(self, config_path: Path):
        self.config_path = Path(config_path).expanduser().absolute()
        self._lock = threading.Lock()
        self._workers = {}
        self._users = {}
        self._recent = {}
        self._registry = None
        self._resolver_records = {}
        self._resolver_expiry = {}
        self._closed = False

    def _load_registry(self):
        try:
            fd = os.open(self.config_path, os.O_RDONLY | os.O_NONBLOCK)
            with os.fdopen(fd, 'rb') as stream:
                info = os.fstat(stream.fileno())
                if (not stat.S_ISREG(info.st_mode) or info.st_size > MAX_CONFIG_BYTES
                        or info.st_mode & 0o022 or info.st_uid not in (os.geteuid(), 0)):
                    raise QLError('QL configuration must be a trusted regular file, not writable by other users')
                raw = stream.read(MAX_CONFIG_BYTES + 1)
            if len(raw) > MAX_CONFIG_BYTES:
                raise QLError('QL configuration exceeds its size limit')
            registry = json.loads(raw, object_pairs_hook=_unique_object)
        except (OSError, ValueError, UnicodeError, RecursionError) as error:
            raise QLError(f'Cannot read QL sites configuration {self.config_path}: {error}') from error
        if not isinstance(registry, dict) or set(registry) - {'python', 'sites', 'qldns'}:
            raise QLError('QL configuration requires sites and/or qldns and an optional python path')
        python = registry.get('python', sys.executable)
        if (not isinstance(python, str) or not Path(python).is_absolute()
                or not Path(python).is_file() or not os.access(python, os.X_OK)):
            raise QLError('QL python must be an absolute executable path to the optional runtime')
        sites = registry.get('sites', {} if 'qldns' in registry else None)
        if not isinstance(sites, dict) or len(sites) > 64:
            raise QLError('QL sites must be an object with at most 64 configured authorities')
        routes = {}
        for authority, value in sites.items():
            canonical, target = parse_ql_uri('ql://' + authority)
            if canonical != authority or target != '/' or not isinstance(value, dict) or set(value) != {'config', 'host'}:
                raise QLError('QL site keys must be canonical host:port names with config and host fields')
            host, config = value['host'], value['config']
            if not isinstance(host, str) or '%' in host:
                raise QLError('QL endpoints must be numeric IPv4 or IPv6 addresses')
            try:
                host = str(ipaddress.ip_address(host))
            except ValueError as error:
                raise QLError('QL endpoints must be numeric IP addresses; configure their address explicitly') from error
            if not isinstance(config, str) or not config or '\x00' in config:
                raise QLError('QL sites require a local client configuration path')
            path = Path(config).expanduser()
            if not path.is_absolute():
                path = self.config_path.parent / path
            routes[authority] = (python, path.absolute(), host, authority)
        resolver = None
        if 'qldns' in registry:
            settings = registry['qldns']
            if (not isinstance(settings, dict) or set(settings) not in
                    ({'socket', 'identity'}, {'client', 'config', 'identity'})):
                raise QLError('QLdns requires local socket+identity or client+config+identity paths')
            paths = []
            names = ('socket', 'identity') if 'socket' in settings else ('client', 'identity', 'config')
            for name in names:
                value = settings[name]
                if (not isinstance(value, str) or not value or '\x00' in value
                        or not Path(value).is_absolute()):
                    raise QLError(f'QLdns {name} must be an absolute local path')
                paths.append(Path(value))
            resolver = (paths[0], paths[1], python, paths[2] if len(paths) == 3 else None)
        return routes, resolver

    def request(self, uri: str, method='GET', headers=(), body=b'', *,
                deadline: float | None = None) -> QLResponse:
        """Fetch verified bytes within the caller's remaining monotonic budget."""
        now = time.monotonic()
        if deadline is not None and (type(deadline) not in (int, float) or not math.isfinite(deadline)):
            raise QLError('QL request deadline must be a finite monotonic timestamp')
        deadline = now + REQUEST_TIMEOUT_SECONDS if deadline is None else min(now + REQUEST_TIMEOUT_SECONDS, deadline)
        if deadline <= now:
            raise _QueueTimeout('QL request expired before dispatch')
        authority, target = parse_ql_uri(uri)
        if method not in ('GET', 'HEAD', 'POST', 'PUT', 'PATCH', 'DELETE', 'OPTIONS'):
            raise QLError('Unsupported QL request method')
        if type(body) is not bytes or len(body) > MAX_BODY_BYTES:
            raise QLError('QL request body exceeds 16 MiB or is not bytes')
        if body and method in ('GET', 'HEAD', 'DELETE', 'OPTIONS'):
            raise QLError('This QL request method does not accept a body')
        fields = _request_headers(headers)
        if not self._lock.acquire(timeout=max(0, deadline - time.monotonic())):
            raise _QueueTimeout('QL request expired before dispatch while configuration was loading')
        try:
            if self._closed:
                raise QLError('QL transport is closed')
            if time.monotonic() >= deadline:
                raise _QueueTimeout('QL request expired before dispatch')
            # Read on use so local trust changes invalidate a worker before
            # the next request. Ordinary browsing never reads this file.
            registry = self._load_registry()
            routes, resolver = registry
            if registry != self._registry:
                for worker in self._workers.values():
                    worker.close()
                self._workers.clear()
                self._users.clear()
                self._recent.clear()
                self._resolver_records.clear()
                self._resolver_expiry.clear()
                self._registry = registry
            resolved_record = None
            expires = None
            if authority not in routes and resolver is not None:
                from . import qldns
                started = time.monotonic()
                try:
                    result = qldns.resolve(resolver[0], authority, deadline, config=resolver[3])
                except (OSError, ValueError) as error:
                    raise QLError(f'Cannot resolve QL site: {error}') from error
                resolved_record = result['record']
                expires = started + result['ttl']
                previous = self._resolver_records.get(authority)
                expired = self._resolver_expiry.get(authority, 0) <= time.monotonic()
                worker = self._workers.get(authority)
                if worker is not None and (previous != resolved_record or expired):
                    if self._users.get(authority, 0):
                        raise _QueueTimeout('QLdns route changed or expired while a previous request was active; retry after it finishes')
                    self._workers.pop(authority).close()
                    self._users.pop(authority, None)
                    self._recent.pop(authority, None)
                elif worker is not None:
                    expires = min(expires, self._resolver_expiry[authority])
                    worker.valid_until = expires
            elif authority not in routes:
                raise QLError(f'No trusted QL site is configured for {authority}; add its client configuration to {self.config_path}')
            worker = self._workers.get(authority)
            if worker is None:
                if len(self._workers) >= MAX_WORKERS:
                    idle = [name for name in self._workers if self._users.get(name, 0) == 0]
                    if not idle:
                        raise QLError('All QL site workers are busy; try again when a request finishes')
                    oldest = min(idle, key=lambda name: self._recent[name])
                    self._workers.pop(oldest).close()
                    self._users.pop(oldest, None)
                    self._recent.pop(oldest, None)
                    self._resolver_records.pop(oldest, None)
                    self._resolver_expiry.pop(oldest, None)
                if resolved_record is None:
                    worker = _Worker(*routes[authority], deadline=deadline)
                else:
                    worker = _Worker(resolver[2], None, None, authority, deadline=deadline,
                                     resolved_record=resolved_record, identity=resolver[1],
                                     valid_until=expires)
                self._workers[authority] = worker
            if resolved_record is not None:
                self._resolver_records[authority] = copy.deepcopy(resolved_record)
                self._resolver_expiry[authority] = expires
            self._users[authority] = self._users.get(authority, 0) + 1
        finally:
            self._lock.release()
        try:
            return worker.request(target, method, fields, body, deadline=deadline)
        except _QueueTimeout:
            raise
        except QLError:
            # Remove a failed session for the NEXT user request. Never replay
            # the request whose dispatch or response may already have occurred.
            with self._lock:
                if self._workers.get(authority) is worker:
                    self._workers.pop(authority)
                    self._users.pop(authority, None)
                    self._recent.pop(authority, None)
                    self._resolver_records.pop(authority, None)
                    self._resolver_expiry.pop(authority, None)
            worker.close()
            raise
        finally:
            with self._lock:
                if self._workers.get(authority) is worker:
                    self._users[authority] -= 1
                    self._recent[authority] = time.monotonic()

    def close(self):
        with self._lock:
            self._closed = True
            workers = tuple(self._workers.values())
            self._workers.clear()
            self._users.clear()
            self._recent.clear()
            self._resolver_records.clear()
            self._resolver_expiry.clear()
        for worker in workers:
            worker.close()
