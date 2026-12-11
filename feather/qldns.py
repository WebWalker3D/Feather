"""Bounded local QLDNS/1 IPC; no resolver network or cryptography in GTK Python.

The configured native daemon authenticates its QL authority. This adapter checks
local socket ownership, response correlation and every service field before a
record is allowed to choose a content endpoint or peer pin.
"""
from __future__ import annotations

import base64
import ipaddress
import json
import os
from pathlib import Path
import pwd
import re
import secrets
import selectors
import socket
import stat
import struct
import subprocess
import time


MAX_RESPONSE = 32768
_SERVICE = re.compile(r'^[a-z0-9][a-z0-9._/-]{0,63}$')


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('QLdns returned a duplicate field')
        result[key] = value
    return result


def _integer(value, low, high):
    return type(value) is int and low <= value <= high


def validate_response(value, request):
    fields = {'version', 'id', 'status', 'authority', 'ttl', 'serial'}
    if (not isinstance(value, dict) or set(value) not in (fields, fields | {'record'})
            or type(value.get('version')) is not int or value['version'] != 1
            or value.get('id') != request['id'] or value.get('authority') != request['authority']
            or not isinstance(value.get('status'), str)
            or value['status'] not in {'ok', 'nxdomain', 'refused', 'servfail', 'invalid_request'}
            or not _integer(value.get('ttl'), 0, 3600)
            or not _integer(value.get('serial'), 0, 2**64 - 1)):
        raise ValueError('QLdns returned an invalid or uncorrelated response')
    if value['status'] != 'ok':
        if ('record' in value or value['ttl'] > 300
                or value['status'] == 'nxdomain' and (value['serial'] == 0 or value['ttl'] == 0)
                or value['status'] != 'nxdomain' and value['ttl'] != 0):
            raise ValueError('QLdns returned an invalid negative response')
        return value
    record = value.get('record')
    record_fields = {'authority', 'ttl', 'record_revision', 'endpoints',
                     'crypto_suite', 'server_public_key', 'profile'}
    if (not isinstance(record, dict) or set(record) != record_fields
            or record['authority'] != request['authority']
            or not _integer(record['ttl'], 1, 3600)
            or not _integer(value['ttl'], 1, record['ttl'])
            or not _integer(record['record_revision'], 1, 2**64 - 1)
            or value['serial'] == 0
            or type(record['crypto_suite']) is not int or record['crypto_suite'] != 2):
        raise ValueError('QLdns returned an expired or invalid service record')
    endpoints = record['endpoints']
    if not isinstance(endpoints, list) or not 1 <= len(endpoints) <= 8:
        raise ValueError('QLdns returned an invalid endpoint list')
    seen = set()
    for endpoint in endpoints:
        if (not isinstance(endpoint, dict) or set(endpoint) != {'address', 'port'}
                or not isinstance(endpoint['address'], str) or '%' in endpoint['address']
                or not _integer(endpoint['port'], 1, 65535)):
            raise ValueError('QLdns endpoints require numeric addresses and valid ports')
        address = ipaddress.ip_address(endpoint['address'])
        if (address.is_unspecified or address.is_multicast
                or address.version == 4 and not 1 <= address.packed[0] < 224
                or address.version == 6 and (address.is_link_local or address.ipv4_mapped is not None)
                or (address, endpoint['port']) in seen):
            raise ValueError('QLdns returned an unusable or duplicate endpoint')
        seen.add((address, endpoint['port']))
    pin = record['server_public_key']
    if not isinstance(pin, str) or len(pin) != 2604:
        raise ValueError('QLdns returned an invalid server public key')
    raw_pin = base64.b64decode(pin, validate=True)
    if len(raw_pin) != 1952 or base64.b64encode(raw_pin).decode('ascii') != pin:
        raise ValueError('QLdns returned a noncanonical server public key')
    profile = record['profile']
    if (not isinstance(profile, dict)
            or set(profile) != {'service', 'scope_id', 'max_body', 'max_active', 'deadline_ms'}
            or not isinstance(profile['service'], str) or not _SERVICE.fullmatch(profile['service'])
            or not isinstance(profile['scope_id'], str) or not re.fullmatch(r'[0-9a-f]{64}', profile['scope_id'])
            or not _integer(profile['max_body'], 1, 16 * 1024 * 1024)
            or not _integer(profile['max_active'], 1, 16)
            or not _integer(profile['deadline_ms'], 1, 300000)):
        raise ValueError('QLdns returned an invalid QLH1 profile')
    return value


def _trusted_file(path, *, executable=False):
    info = path.stat()
    if (not path.is_absolute() or not stat.S_ISREG(info.st_mode)
            or info.st_uid not in (0, os.geteuid()) or info.st_mode & 0o022
            or executable and not os.access(path, os.X_OK)):
        raise ValueError('QLdns client and configuration must be trusted local files')


def _cli_exchange(path, config, data, deadline):
    """Bounded stdio IPC to the locally selected native client, with no shell."""
    _trusted_file(path, executable=True)
    _trusted_file(config)
    if time.monotonic() >= deadline:
        raise ValueError('QLdns resolution deadline expired before content dispatch')
    process = subprocess.Popen([str(path), 'rpc', '--config', str(config)],
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                               stderr=subprocess.DEVNULL, close_fds=True, start_new_session=True)
    def wait(fd, event):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ValueError('QLdns resolution deadline expired before content dispatch')
        with selectors.DefaultSelector() as selector:
            selector.register(fd, event)
            if not selector.select(remaining):
                raise ValueError('QLdns resolution deadline expired before content dispatch')
    try:
        os.set_blocking(process.stdin.fileno(), False)
        os.set_blocking(process.stdout.fileno(), False)
        left = memoryview(data)
        while left:
            wait(process.stdin.fileno(), selectors.EVENT_WRITE)
            try:
                written = os.write(process.stdin.fileno(), left)
            except BlockingIOError:
                continue
            if not written:
                raise ValueError('QLdns client closed while accepting a query')
            left = left[written:]
        process.stdin.close()
        result = bytearray()
        while b'\n' not in result:
            wait(process.stdout.fileno(), selectors.EVENT_READ)
            try:
                part = os.read(process.stdout.fileno(), min(4096, MAX_RESPONSE + 1 - len(result)))
            except BlockingIOError:
                continue
            if not part:
                raise ValueError('QLdns client exited before a complete response')
            result.extend(part)
            if len(result) > MAX_RESPONSE:
                raise ValueError('QLdns response exceeds the local IPC limit')
        if process.wait(timeout=max(.001, deadline - time.monotonic())) != 0:
            raise ValueError('QLdns client exited unsuccessfully')
        return result
    except subprocess.TimeoutExpired as error:
        raise ValueError('QLdns client exceeded the resolution deadline') from error
    finally:
        if process.poll() is None:
            try:
                process.terminate()
            except ProcessLookupError:
                pass
            try:
                process.wait(timeout=.2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=1)
        process.stdin.close()
        process.stdout.close()


def _socket_exchange(path, data, deadline):
    owners = {0, os.geteuid()}
    try:
        owners.add(pwd.getpwnam('qldns').pw_uid)
    except KeyError:
        pass
    parent = path.parent.lstat()
    if (not path.is_absolute() or not stat.S_ISDIR(parent.st_mode)
            or parent.st_uid not in owners or parent.st_mode & 0o022):
        raise ValueError('QLdns socket directory must be trusted and not writable by other users')
    info = path.lstat()
    if not stat.S_ISSOCK(info.st_mode) or info.st_uid not in owners:
        raise ValueError('QLdns path must name a local Unix socket')

    def timeout(sock):
        left = deadline - time.monotonic()
        if left <= 0:
            raise ValueError('QLdns resolution deadline expired before content dispatch')
        sock.settimeout(left)

    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        timeout(sock)
        sock.connect(str(path))
        credentials = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize('3i'))
        _pid, uid, _gid = struct.unpack('3i', credentials)
        if uid != info.st_uid:
            raise ValueError('QLdns socket peer changed during connection')
        timeout(sock)
        sock.sendall(data)
        result = bytearray()
        while b'\n' not in result:
            timeout(sock)
            chunk = sock.recv(min(4096, MAX_RESPONSE + 1 - len(result)))
            if not chunk:
                raise ValueError('QLdns closed before a complete response')
            result.extend(chunk)
            if len(result) > MAX_RESPONSE:
                raise ValueError('QLdns response exceeds the local IPC limit')
    return result


def resolve(path: Path, authority: str, deadline: float, *, config: Path | None = None):
    """Resolve one authority over a local socket or the native client's stdio."""
    path = Path(path)
    request = {'version': 1, 'id': secrets.token_hex(16), 'authority': authority}
    data = json.dumps(request, separators=(',', ':')).encode('ascii') + b'\n'
    if len(data) > 4096:
        raise ValueError('QLdns request exceeds the local IPC limit')
    try:
        result = (_socket_exchange(path, data, deadline) if config is None else
                  _cli_exchange(path, Path(config), data, deadline))
        if result.find(b'\n') != len(result) - 1:
            raise ValueError('QLdns returned more than one response')
        reply = validate_response(json.loads(result, object_pairs_hook=_unique), request)
    except (OSError, UnicodeError, RecursionError) as error:
        raise ValueError(f'QLdns local resolver failed: {error}') from error
    if reply['status'] != 'ok':
        raise ValueError(f"QLdns {reply['status']} for {authority}")
    return reply
