"""Isolated QCS worker. Invoked as an absolute script with Python -I.

Stdin/stdout carry bounded JSON lines; QLS6/QLH1 state remains on this main
thread. No HTTP listener, proxy, DNS lookup or command supplied by a page is
used. Keep the IPC limits aligned with ql_transport.py.
"""
from __future__ import annotations

import argparse
import base64
import ipaddress
import json
import math
import os
from pathlib import Path
import selectors
import signal
import socket
import stat
import sys
import time


MAX_BODY_BYTES = 16 * 1024 * 1024
MAX_MESSAGE_BYTES = ((MAX_BODY_BYTES + 2) // 3) * 4 + 262144


def _error(error):
    message = str(error)
    return ''.join(char for char in message[:768] if ord(char) >= 32 and ord(char) != 127)


def _emit(value):
    encoded = json.dumps(value, ensure_ascii=True, separators=(',', ':')).encode('ascii') + b'\n'
    if len(encoded) > MAX_MESSAGE_BYTES:
        raise ValueError('QL worker response exceeds its IPC limit')
    sys.stdout.buffer.write(encoded)
    sys.stdout.buffer.flush()


def _unique(pairs):
    result = {}
    for name, value in pairs:
        if name in result:
            raise ValueError('Duplicate QL worker message field')
        result[name] = value
    return result


class SiteSession:
    def __init__(self, config, host, authority):
        try:
            from cryptography.hazmat.primitives.asymmetric.mldsa import MLDSA65PrivateKey, MLDSA65PublicKey
            from quantum_leap import session
            from quantum_leap.files import read_regular, read_pin
            from qcs.config import load
            from qcs.client import Client
        except ImportError as error:
            raise RuntimeError('QL dependencies are unavailable; install requirements-ql.txt into the configured Python runtime') from error
        self.load, self.Client, self.session = load, Client, session
        self.PrivateKey, self.PublicKey = MLDSA65PrivateKey, MLDSA65PublicKey
        self.read_regular, self.read_pin = read_regular, read_pin
        self.path, self.authority = Path(config), authority
        self.host = ipaddress.ip_address(host)
        if '%' in str(host):
            raise ValueError('Scoped endpoint addresses are not supported')
        self.sock = self.connection = self.client = None
        self.fingerprint = None
        self.count = 0
        self.last_used = time.monotonic()
        self.refresh()

    def refresh(self):
        info = self.path.stat()
        if (not stat.S_ISREG(info.st_mode) or info.st_mode & 0o022
                or info.st_uid not in (os.geteuid(), 0)):
            raise ValueError('QL client configuration must be a trusted regular file')
        cfg = self.load(self.path)
        if cfg.profile.authority != self.authority:
            raise ValueError('QL client profile authority does not match the configured browser origin')
        if ipaddress.ip_address(cfg.bind).version != self.host.version:
            raise ValueError('QL endpoint and configured local bind must use the same IP family')
        seed = self.read_regular(str(cfg.identity), 32, secret=True)
        pin = self.read_pin(str(cfg.peer))
        identity = self.PrivateKey.from_seed_bytes(seed)
        peer = self.PublicKey.from_public_bytes(pin)
        if identity.public_key().public_bytes_raw() == peer.public_bytes_raw():
            raise ValueError('QL client and server must use distinct pinned identities')
        fingerprint = (cfg.profile, cfg.bind, cfg.port, cfg.timeout, cfg.crypto_suite, seed, pin)
        if self.fingerprint != fingerprint:
            self.close()
            self.cfg, self.identity, self.peer = cfg, identity, peer
            self.fingerprint = fingerprint
        self.idle_seconds = min(10.0, self.cfg.timeout / 2)

    def open(self, timeout):
        family = socket.AF_INET6 if self.host.version == 6 else socket.AF_INET
        sock = socket.socket(family, socket.SOCK_DGRAM)
        try:
            if family == socket.AF_INET6:
                sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
            sock.bind((self.cfg.bind, 0))
            connection = self.session.connect(sock, (str(self.host), self.cfg.port),
                self.identity, self.peer, timeout, suite=self.cfg.crypto_suite)
        except BaseException:
            sock.close()
            raise
        self.sock, self.connection = sock, connection
        self.client = self.Client(connection, self.cfg.profile)
        self.count = 0

    def request(self, message):
        if (not isinstance(message, dict) or set(message) != {'id', 'target', 'method', 'headers', 'body', 'deadline'}
                or type(message['id']) is not int or not 1 <= message['id'] < 2**53
                or not isinstance(message['target'], str) or len(message['target']) > 8192
                or message['method'] not in ('GET', 'HEAD', 'POST', 'PUT', 'PATCH', 'DELETE', 'OPTIONS')
                or not isinstance(message['headers'], list) or len(message['headers']) > 64
                or not isinstance(message['body'], str)
                or len(message['body']) > ((MAX_BODY_BYTES + 2) // 3) * 4
                or type(message['deadline']) not in (int, float) or not math.isfinite(message['deadline'])):
            raise ValueError('Invalid QL worker request')
        def remaining():
            value = message['deadline'] - time.monotonic()
            if value <= 0:
                raise ValueError('QL request expired before dispatch')
            return min(self.cfg.timeout, value)
        body = base64.b64decode(message['body'], validate=True)
        fields = tuple(tuple(pair) for pair in message['headers'])
        self.refresh()
        if len(body) > self.cfg.profile.max_body:
            raise ValueError('Request body exceeds the QL site limit')
        # Validate request framing before initiating a network association.
        from qcs import protocol
        encoded = protocol.request_head(message['method'], message['target'], body, fields,
                                        deadline_ms=self.cfg.profile.deadline_ms)
        protocol.parse_request(protocol.Framer().feed(encoded)[0], self.cfg.profile)
        if self.client is not None and (self.client.failed or self.client.draining
                or self.count >= 100 or time.monotonic() - self.last_used >= self.idle_seconds):
            self.close()
        if self.connection is None:
            self.open(remaining())
        try:
            status, headers, data = self.client.request(message['target'],
                method=message['method'], body=body, fields=fields, timeout=remaining())
            self.count += 1
            self.last_used = time.monotonic()
            result = {'id': message['id'], 'status': status, 'headers': headers,
                      'body': base64.b64encode(data).decode('ascii')}
            if self.client.failed or self.client.draining or self.count >= 100:
                self.close()
            return result
        except BaseException:
            # A new request can open a fresh session; this request is never
            # resubmitted, even if no verified response arrived.
            self.close()
            raise

    def close(self):
        connection, sock = self.connection, self.sock
        self.connection = self.sock = self.client = None
        if connection is not None:
            try:
                connection.close()
                end = time.monotonic() + .25
                while connection.pending and time.monotonic() < end:
                    connection.poll(min(end, time.monotonic() + .01))
            except (OSError, ValueError, RuntimeError):
                pass
            finally:
                connection.release()
        if sock is not None:
            sock.close()


def _messages(site):
    buffer = bytearray()
    with selectors.DefaultSelector() as selector:
        selector.register(sys.stdin.fileno(), selectors.EVENT_READ)
        while True:
            newline = buffer.find(b'\n')
            if newline >= 0:
                if newline > MAX_MESSAGE_BYTES:
                    raise ValueError('QL worker request exceeds its IPC limit')
                raw = bytes(buffer[:newline])
                del buffer[:newline + 1]
                yield json.loads(raw, object_pairs_hook=_unique)
                continue
            if len(buffer) > MAX_MESSAGE_BYTES:
                raise ValueError('QL worker request exceeds its IPC limit')
            timeout = None
            if site.connection is not None:
                timeout = max(0, site.last_used + site.idle_seconds - time.monotonic())
            if not selector.select(timeout):
                site.close()
                continue
            part = os.read(sys.stdin.fileno(), min(65536, MAX_MESSAGE_BYTES + 1 - len(buffer)))
            if not part:
                return
            buffer.extend(part)


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument('--config', required=True)
    parser.add_argument('--host', required=True)
    parser.add_argument('--authority', required=True)
    args = parser.parse_args(argv)
    site = None
    def stop(_signum, _frame):
        raise SystemExit(0)
    signal.signal(signal.SIGTERM, stop)
    try:
        site = SiteSession(args.config, args.host, args.authority)
        _emit({'ready': True, 'timeout': site.cfg.timeout, 'max_body': site.cfg.profile.max_body})
    except (OSError, ValueError, RuntimeError, ImportError) as error:
        _emit({'ready': False, 'error': _error(error)})
        return 2
    try:
        for message in _messages(site):
            try:
                _emit(site.request(message))
            except (OSError, ValueError, RuntimeError, TypeError) as error:
                request_id = message.get('id') if isinstance(message, dict) else None
                _emit({'id': request_id, 'error': 'QL request failed: ' + _error(error)
                       + '. Remote effects may be unconfirmed; the request was not retried.'})
                # Retire on any failure. Parent may create a worker for a later
                # explicit request, but never replays this one automatically.
                return 1
    except (OSError, ValueError, RuntimeError, RecursionError):
        return 2
    finally:
        site.close()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
