"""Opt-in real QCS/QLS6 suite-2 integration, including the isolated worker.

Run with the optional runtime: .ql-venv/bin/python tests/ql_loopback.py -v
This creates ephemeral local keys and binds UDP loopback only.
"""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import socket
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from cryptography.hazmat.primitives.asymmetric.mldsa import MLDSA65PrivateKey
from quantum_leap import session
from quantum_leap import transport as ql_network, wire
from qcs.cli import _initialize, _transport
from qcs.config import load
from qcs.handlers import Handlers
from qcs.server import serve_connection
from qcs.site import Site, Response, response

from feather.ql_transport import QLError, QLTransport


class _DropResponse(BaseException):
    """Test-only loss after an application has observed a write."""


class LoopbackTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(('127.0.0.1', 0))
        self.port = self.sock.getsockname()[1]
        self.site = self.root / 'qcs-site'
        _initialize(self.site, 'demo.ql:443', self.port)
        for role in ('server', 'client'):
            path = self.site / f'{role}.toml'
            path.write_text(path.read_text().replace('timeout_seconds = 30', 'timeout_seconds = 2'))
        (self.site / 'site/index.html').write_text('<!doctype html><title>QL live</title><link rel="stylesheet" href="/style.css"><script src="/app.js"></script>')
        (self.site / 'site/style.css').write_text('body{color:green}')
        (self.site / 'site/app.js').write_text('window.qlLoaded=true;')
        (self.site / 'site/binary.bin').write_bytes(bytes(range(256)) * 1024)
        self.registry = self.root / 'sites.json'
        self.registry.write_text(json.dumps({'python': sys.executable, 'sites': {
            'demo.ql:443': {'config': str(self.site / 'client.toml'), 'host': '127.0.0.1'}}}))
        self.transport = QLTransport(self.registry)
        self.stop = threading.Event()
        self.calls = []
        self.failures = []
        self.sessions = 0
        self.thread = None

    def tearDown(self):
        self.transport.close()
        self.stop.set()
        if self.thread:
            self.thread.join(4)
            self.assertFalse(self.thread.is_alive(), 'QCS loopback worker did not stop')
        self.sock.close()
        self.directory.cleanup()
        self.assertEqual(self.failures, [])

    def serve(self, *, max_requests=100):
        cfg = load(self.site / 'server.toml')
        _, key, peer = _transport(cfg)
        static = Handlers(Site(cfg.root))
        owner = self
        class Application:
            def dispatch(self, req, body):
                owner.calls.append((req.method, req.target, body, req.fields))
                if req.path == '/drop':
                    raise _DropResponse()
                if req.path == '/echo':
                    return Response(201, (('content-type', 'application/octet-stream'),
                                          ('set-cookie', 'b=2'), ('set-cookie', 'a=1')), body)
                if req.path == '/redirect':
                    return response(302, b'', extra={'location': '/index.html'})
                return static.dispatch(req, body)
        def run():
            while not self.stop.is_set():
                try:
                    # Match qcs.cli._serve: the admission state must live for
                    # the configured handshake budget. Recreating it every
                    # .5s can discard a valid retransmitted flight because
                    # QLS6's first handshake retransmission waits 1s.
                    with session.accept(self.sock, key, peer, cfg.timeout, suite=2) as conn:
                        self.sessions += 1
                        serve_connection(conn, cfg.profile, Application(), idle_seconds=2,
                                         max_requests=max_requests)
                except TimeoutError:
                    continue
                except _DropResponse:
                    continue
                except Exception as error:
                    if not self.stop.is_set():
                        self.failures.append(repr(error))
                    return
        self.thread = threading.Thread(target=run, daemon=True)
        self.thread.start()

    def test_document_assets_binary_head_upload_and_redirect_share_session(self):
        self.serve()
        main = self.transport.request('ql://demo.ql/')
        self.assertEqual(main.status, 200)
        self.assertIn(b'QL live', main.body)
        self.assertTrue(dict(main.headers)['content-type'].startswith('text/html'))
        with ThreadPoolExecutor(max_workers=3) as pool:
            futures = [pool.submit(self.transport.request, 'ql://demo.ql/' + name)
                       for name in ('style.css', 'app.js', 'binary.bin')]
            assets = [future.result() for future in futures]
        self.assertEqual(assets[0].body, b'body{color:green}')
        self.assertEqual(assets[1].body, b'window.qlLoaded=true;')
        self.assertEqual(assets[2].body, bytes(range(256)) * 1024)
        head = self.transport.request('ql://demo.ql/binary.bin', 'HEAD')
        self.assertEqual(head.body, b'')
        self.assertEqual(dict(head.headers)['content-length'], str(256 * 1024))
        upload = bytes(range(256)) * 512
        reply = self.transport.request('ql://demo.ql/echo?z=2&z=1#local', 'POST',
                    (('Content-Type', 'application/octet-stream'), ('Accept-Encoding', 'gzip')), upload)
        self.assertEqual(reply.status, 201)
        self.assertEqual(reply.body, upload)
        self.assertEqual([value for name, value in reply.headers if name == 'set-cookie'], ['b=2', 'a=1'])
        self.assertEqual(self.calls[-1][1], '/echo?z=2&z=1')
        self.assertEqual(dict(self.calls[-1][3])['accept-encoding'], 'identity')
        redirect = self.transport.request('ql://demo.ql/redirect')
        self.assertEqual(redirect.status, 302)
        self.assertEqual(dict(redirect.headers)['location'], '/index.html')
        self.assertEqual(self.sessions, 1)
        self.assertEqual(len(self.calls), 7)

    def test_server_drain_reconnects_for_next_request_without_replay(self):
        self.serve(max_requests=1)
        for _ in range(3):
            self.assertEqual(self.transport.request('ql://demo.ql/').status, 200)
        self.assertEqual(self.sessions, 3)
        self.assertEqual(len(self.calls), 3)

    def test_drain_handover_recovers_a_lost_first_handshake_probe(self):
        # An old QCS association can consume a new association's first UDP
        # PROBE before its final poll returns. QLS6 owns the handshake retry;
        # no application request should be sent twice to recover that loss.
        original = ql_network.read_packet
        dropped = []
        def read_packet(sock, *args, **kwargs):
            while True:
                packet = original(sock, *args, **kwargs)
                if sock is self.sock and self.sessions == 1 and packet[1] == wire.PROBE and not dropped:
                    dropped.append(packet[2])
                    continue
                return packet
        with patch.object(ql_network, 'read_packet', side_effect=read_packet):
            self.serve(max_requests=1)
            for _ in range(2):
                self.assertEqual(self.transport.request('ql://demo.ql/').status, 200)
        self.assertEqual(len(dropped), 1)
        self.assertEqual(self.sessions, 2)
        self.assertEqual(len(self.calls), 2)

    def test_idle_worker_releases_session_then_reconnects(self):
        self.serve()
        self.transport.request('ql://demo.ql/')
        time.sleep(1.2)
        self.transport.request('ql://demo.ql/style.css')
        self.assertEqual(self.sessions, 2)

    def test_wrong_server_pin_never_dispatches(self):
        wrong = MLDSA65PrivateKey.generate()
        (self.site / 'identities/server.pub').write_bytes(wrong.public_key().public_bytes_raw())
        self.serve()
        with self.assertRaises(QLError):
            self.transport.request('ql://demo.ql/')
        self.assertEqual(self.calls, [])

    def test_profile_authority_mismatch_fails_before_network(self):
        path = self.site / 'client.toml'
        path.write_text(path.read_text().replace('demo.ql:443', 'another.ql:443'))
        self.serve()
        with self.assertRaisesRegex(QLError, 'authority'):
            self.transport.request('ql://demo.ql/')
        self.assertEqual(self.sessions, 0)

    def test_post_with_lost_response_is_not_replayed(self):
        self.serve()
        with self.assertRaises(QLError):
            self.transport.request('ql://demo.ql/drop', 'POST', body=b'one side effect')
        self.assertEqual([(method, target) for method, target, _, _ in self.calls], [('POST', '/drop')])
        self.assertEqual(self.sessions, 1)


if __name__ == '__main__':
    unittest.main()
