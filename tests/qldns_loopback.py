"""Real native QLdns -> Feather worker -> QLS6 suite 2/QCS integration.

Run with the QCS/PQ runtime and the two dedicated native builds:
  QLDNS_SERVER=/path/QLdns-server/target/debug/qldns-server \
  QLDNS_CLIENT=/path/QLdns-client/target/debug/qldns-client \
    python tests/qldns_loopback.py -v
QLDNS_BIN_DIR can instead name one directory containing both executables.
QLDNS_IPC=socket runs the same cases through the actual native client daemon.
The default is QLDNS_IPC=stdio. Both modes use real UDP QL associations and need
no desktop toolkit. Socket mode fails explicitly if AF_UNIX is unavailable.
"""
import base64
import json
import os
from pathlib import Path
import selectors
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from cryptography.hazmat.primitives.asymmetric.mldsa import MLDSA65PrivateKey
from quantum_leap import session
from qcs.cli import _initialize, _transport
from qcs.config import load
from qcs.handlers import Handlers
from qcs.server import serve_connection
from qcs.site import Site, Response
from feather.ql_transport import QLError, QLTransport


class DropResponse(BaseException):
    pass


class NativeResolverContentTests(unittest.TestCase):
    def setUp(self):
        self.ipc = os.environ.get('QLDNS_IPC', 'stdio')
        if self.ipc not in ('stdio', 'socket'):
            self.fail('QLDNS_IPC must be stdio or socket')
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.addCleanup(self.temp.cleanup)
        checkout_parent = Path(__file__).resolve().parents[2]
        shared = os.environ.get('QLDNS_BIN_DIR')
        server_default = (Path(shared) if shared else checkout_parent / 'QLdns-server/target/debug') / 'qldns-server'
        client_default = (Path(shared) if shared else checkout_parent / 'QLdns-client/target/debug') / 'qldns-client'
        self.server_binary = Path(os.environ.get('QLDNS_SERVER', str(server_default))).absolute()
        self.client_binary = Path(os.environ.get('QLDNS_CLIENT', str(client_default))).absolute()
        for executable in (self.server_binary, self.client_binary):
            if not executable.is_file():
                self.fail(f'Missing native QLdns binary: {executable}; set QLDNS_SERVER and QLDNS_CLIENT, or QLDNS_BIN_DIR')
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(('127.0.0.1', 0))
        self.addCleanup(self.sock.close)
        self.site = self.root / 'qcs'
        _initialize(self.site, 'demo.ql:443', self.sock.getsockname()[1])
        for role in ('server', 'client'):
            path = self.site / f'{role}.toml'
            text = path.read_text().replace('request_timeout_seconds = 30', 'request_timeout_seconds = 2')
            path.write_text(text.replace('\ntimeout_seconds = 30', '\ntimeout_seconds = 2'))
        (self.site / 'site/index.html').write_text('<!doctype html><title>QLdns resolved page</title><link rel="stylesheet" href="/style.css"><script src="/app.js"></script>')
        (self.site / 'site/style.css').write_text('body{color:green}')
        (self.site / 'site/app.js').write_text('window.qldnsResolved=true;')
        self.cfg = load(self.site / 'server.toml')
        profile = self.cfg.profile
        record = {'authority': profile.authority, 'ttl': 60, 'record_revision': 1,
                  'endpoints': [{'address': '127.0.0.1', 'port': self.cfg.port}],
                  'crypto_suite': 2,
                  'server_public_key': base64.b64encode((self.site / 'identities/server.pub').read_bytes()).decode(),
                  'profile': {'service': profile.service, 'scope_id': profile.scope_id.hex(),
                              'max_body': profile.max_body, 'max_active': profile.max_active,
                              'deadline_ms': profile.deadline_ms}}
        self.zone = {'version': 1, 'serial': 1, 'zones': ['ql'], 'negative_ttl': 30, 'records': [record]}
        self.zone_path = self.root / 'zones.json'
        self.write_zone()
        for role in ('resolver', 'reader'):
            subprocess.run([str(self.server_binary), 'keygen', '--secret', str(self.root / f'{role}.seed'),
                            '--public', str(self.root / f'{role}.pub')], check=True, capture_output=True, timeout=10)
        self.assertNotEqual((self.root / 'reader.seed').read_bytes(),
                            (self.site / 'identities/client.key').read_bytes())
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as spare:
            spare.bind(('127.0.0.1', 0))
            resolver_address = f'127.0.0.1:{spare.getsockname()[1]}'
        server_config = self.root / 'server.json'
        server_config.write_text(json.dumps({'version': 1, 'listen': resolver_address,
            'identity': str(self.root / 'resolver.seed'), 'zone': str(self.zone_path),
            'max_sessions': 16, 'per_ip_sessions': 8, 'timeout_ms': 5000}))
        self.client_config = self.root / 'client.json'
        self.client_config.write_text(json.dumps({'version': 1, 'identity': str(self.root / 'reader.seed'),
            'socket': str(self.root / 'client.sock'), 'timeout_ms': 3000, 'cache_entries': 64,
            'resolvers': [{'address': resolver_address, 'server_public_key': str(self.root / 'resolver.pub')}]}))
        self.client_config.chmod(0o600)
        subprocess.run([str(self.server_binary), 'check', '--config', str(server_config)],
                       check=True, capture_output=True, timeout=10)
        self.resolver = subprocess.Popen([str(self.server_binary), 'serve', '--config', str(server_config)],
                                         stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        self.addCleanup(self.stop_resolver)
        with selectors.DefaultSelector() as select:
            select.register(self.resolver.stderr, selectors.EVENT_READ)
            self.assertTrue(select.select(5), 'Native QLdns server never reported startup')
            line = os.read(self.resolver.stderr.fileno(), 4096)
            self.assertIn(b'listening', line, line.decode(errors='replace'))
        self.daemon = None
        if self.ipc == 'socket':
            self.addCleanup(self.stop_daemon)
            self.start_daemon()
            resolver_settings = {'socket': str(self.root / 'client.sock')}
        else:
            resolver_settings = {'client': str(self.client_binary), 'config': str(self.client_config)}
        resolver_settings['identity'] = str(self.site / 'identities/client.key')
        registry = self.root / 'feather.json'
        registry.write_text(json.dumps({'python': sys.executable, 'sites': {}, 'qldns': resolver_settings}))
        self.transport = QLTransport(registry)
        self.calls = []
        self.failures = []
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self.serve_qcs, daemon=True)
        self.thread.start()
        self.addCleanup(self.stop_qcs)

    def write_zone(self):
        stage = self.zone_path.with_suffix('.new')
        stage.write_text(json.dumps(self.zone))
        stage.replace(self.zone_path)

    def stop_resolver(self):
        if self.resolver.poll() is None:
            self.resolver.terminate()
            try:
                self.resolver.wait(2)
            except subprocess.TimeoutExpired:
                self.resolver.kill()
                self.resolver.wait(2)
        self.resolver.stderr.close()

    def start_daemon(self):
        self.daemon = subprocess.Popen([str(self.client_binary), 'daemon', '--config', str(self.client_config)],
                                       stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        with selectors.DefaultSelector() as select:
            select.register(self.daemon.stderr, selectors.EVENT_READ)
            self.assertTrue(select.select(5), 'Native QLdns client daemon never reported startup')
            line = os.read(self.daemon.stderr.fileno(), 4096)
            self.assertIn(b'listening', line, line.decode(errors='replace'))
        self.assertTrue((self.root / 'client.sock').is_socket(), 'Native daemon did not create its Unix socket')

    def stop_daemon(self):
        daemon, self.daemon = self.daemon, None
        if daemon is None:
            return
        if daemon.poll() is None:
            daemon.terminate()
            try:
                daemon.wait(2)
            except subprocess.TimeoutExpired:
                daemon.kill()
                daemon.wait(2)
        daemon.stderr.close()

    def stop_qcs(self):
        self.transport.close()
        self.stop.set()
        self.thread.join(4)
        self.assertFalse(self.thread.is_alive(), 'QCS did not stop')
        self.assertEqual(self.failures, [])

    def serve_qcs(self):
        _, key, peer = _transport(self.cfg)
        static = Handlers(Site(self.cfg.root))
        owner = self
        class Application:
            def dispatch(self, request, body):
                owner.calls.append((request.method, request.target, body))
                if request.path == '/drop':
                    raise DropResponse()
                if request.path == '/echo':
                    return Response(201, (('content-type', 'application/octet-stream'),), body)
                return static.dispatch(request, body)
        while not self.stop.is_set():
            try:
                with session.accept(self.sock, key, peer, 2, suite=2) as connection:
                    serve_connection(connection, self.cfg.profile, Application(), idle_seconds=2)
            except (TimeoutError, DropResponse):
                continue
            except Exception as error:
                if not self.stop.is_set():
                    self.failures.append(repr(error))
                break

    def test_native_resolution_then_real_qcs_document_assets_and_post(self):
        main = self.transport.request('ql://demo.ql/')
        self.assertEqual(main.status, 200)
        self.assertIn(b'QLdns resolved page', main.body)
        self.assertEqual(self.transport.request('ql://demo.ql/style.css').body, b'body{color:green}')
        self.assertEqual(self.transport.request('ql://demo.ql/app.js').body, b'window.qldnsResolved=true;')
        reply = self.transport.request('ql://demo.ql/echo?order=2&order=1#private', 'POST', body=b'once')
        self.assertEqual((reply.status, reply.body), (201, b'once'))
        self.assertEqual(self.calls[-1], ('POST', '/echo?order=2&order=1', b'once'))
        self.assertEqual(len(self.calls), 4)

    def test_authenticated_record_update_retires_content_worker(self):
        if self.ipc == 'socket':
            self.zone['records'][0]['ttl'] = 2
            self.zone['serial'] = 2
            self.write_zone()
        self.transport.request('ql://demo.ql/')
        first = self.transport._workers['demo.ql:443']
        self.zone['serial'] += 1
        self.zone['records'][0]['record_revision'] = 2
        self.write_zone()
        if self.ipc == 'socket':
            # The real daemon correctly keeps its authenticated old answer for
            # its TTL. Wait for expiration before expecting a new revision.
            time.sleep(2.1)
        self.assertEqual(self.transport.request('ql://demo.ql/style.css').status, 200)
        self.assertIsNot(self.transport._workers['demo.ql:443'], first)
        self.assertTrue(first._closed)

    def test_unknown_name_never_dispatches_content(self):
        with self.assertRaisesRegex(QLError, 'nxdomain'):
            self.transport.request('ql://missing.ql/')
        self.assertEqual(self.calls, [])

    def test_wrong_content_pin_never_dispatches(self):
        self.zone['serial'] = 2
        self.zone['records'][0]['server_public_key'] = base64.b64encode(
            MLDSA65PrivateKey.generate().public_key().public_bytes_raw()).decode()
        self.write_zone()
        with self.assertRaises(QLError):
            self.transport.request('ql://demo.ql/')
        self.assertEqual(self.calls, [])

    def test_wrong_resolver_pin_never_dispatches(self):
        (self.root / 'resolver.pub').write_bytes(MLDSA65PrivateKey.generate().public_key().public_bytes_raw())
        if self.ipc == 'socket':
            # Bootstrap pins are read at daemon startup; a running daemon is
            # not expected to replace its trust anchor after a file edit.
            self.stop_daemon()
            self.start_daemon()
        with self.assertRaisesRegex(QLError, 'servfail'):
            self.transport.request('ql://demo.ql/')
        self.assertEqual(self.calls, [])

    def test_lost_post_response_is_not_replayed(self):
        with self.assertRaises(QLError):
            self.transport.request('ql://demo.ql/drop', 'POST', body=b'one action')
        self.assertEqual(self.calls, [('POST', '/drop', b'one action')])


if __name__ == '__main__':
    unittest.main()
