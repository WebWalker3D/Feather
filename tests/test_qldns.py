"""The local resolver is an authenticated-service boundary, not a URL proxy."""
import base64
import copy
import errno
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

from feather import qldns
from feather.ql_transport import QLError, QLResponse, QLTransport


def record():
    return {
        'authority': 'demo.ql:443', 'ttl': 60, 'record_revision': 1,
        'endpoints': [{'address': '127.0.0.1', 'port': 49444}],
        'crypto_suite': 2,
        'server_public_key': base64.b64encode(bytes(1952)).decode('ascii'),
        'profile': {'service': 'qcs/site/v1', 'scope_id': 'ab' * 32,
                    'max_body': 8388608, 'max_active': 4, 'deadline_ms': 30000},
    }


def answer(request, **changes):
    value = {'version': 1, 'id': request['id'], 'authority': request['authority'],
             'status': 'ok', 'ttl': 60, 'serial': 1, 'record': record()}
    value.update(changes)
    return value


class ResolverTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.path = self.root / 'resolver.sock'
        self.request = {'version': 1, 'id': 'a' * 32, 'authority': 'demo.ql:443'}

    def test_strict_record_rejects_remote_paths_keys_and_identity_confusion(self):
        valid = answer(self.request)
        qldns.validate_response(valid, self.request)
        mutations = [
            {'id': 'b' * 32}, {'authority': 'other.ql:443'}, {'version': True},
            {'ttl': 61}, {'ttl': True}, {'ttl': 0}, {'serial': -1}, {'serial': 0},
        ]
        for change in mutations:
            with self.subTest(change=change), self.assertRaises(ValueError):
                qldns.validate_response({**valid, **change}, self.request)
        records = [
            {'authority': 'other.ql:443'}, {'crypto_suite': 1},
            {'identity': '/remote/chosen/key'}, {'server_public_key': 'bad'},
            {'endpoints': [{'address': 'host.example', 'port': 49444}]},
            {'endpoints': [{'address': 'fe80::1%eth0', 'port': 49444}]},
            {'endpoints': [{'address': '127.0.0.1', 'port': True}]},
            {'endpoints': [{'address': '0.0.0.0', 'port': 443}]},
            {'endpoints': [{'address': '224.1.2.3', 'port': 443}]},
            {'endpoints': [{'address': 'fe80::1', 'port': 443}]},
            {'endpoints': [{'address': '::ffff:127.0.0.1', 'port': 443}]},
            {'endpoints': [{'address': '127.0.0.1', 'port': 443}] * 2},
            {'profile': {**valid['record']['profile'], 'max_body': 16777217}},
            {'profile': {**valid['record']['profile'], 'scope_id': 'ab'}},
            {'profile': {**valid['record']['profile'], 'service': '/bad'}},
        ]
        for change in records:
            with self.subTest(change=str(change)[:100]), self.assertRaises(ValueError):
                qldns.validate_response({**valid, 'record': {**record(), **change}}, self.request)

    def serve_once(self, respond):
        try:
            listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        except OSError as error:
            if error.errno in (errno.EPERM, errno.EACCES):
                self.skipTest('Execution environment denies AF_UNIX socket creation; native socket IPC is unverified here')
            raise
        listener.bind(str(self.path))
        listener.listen(1)
        self.addCleanup(listener.close)
        observed = []
        def serve():
            with listener.accept()[0] as conn:
                conn.settimeout(2)
                data = bytearray()
                while b'\n' not in data:
                    data.extend(conn.recv(4096))
                request = json.loads(data)
                observed.append(request)
                reply = respond(request)
                if reply is not None:
                    try:
                        conn.sendall(reply)
                    except BrokenPipeError:
                        pass
        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 3)
        return observed

    def test_real_socket_sends_only_canonical_authority_and_correlates(self):
        observed = self.serve_once(lambda request: json.dumps(answer(request)).encode() + b'\n')
        result = qldns.resolve(self.path, 'demo.ql:443', time.monotonic() + 2)
        self.assertEqual(result['record'], record())
        self.assertEqual(set(observed[0]), {'version', 'id', 'authority'})
        self.assertRegex(observed[0]['id'], r'^[0-9a-f]{32}$')

    def test_negative_response_has_no_endpoint_and_is_actionable(self):
        self.serve_once(lambda request: json.dumps({key: value for key, value in
            answer(request, status='nxdomain', ttl=30).items() if key != 'record'}).encode() + b'\n')
        with self.assertRaisesRegex(ValueError, 'nxdomain'):
            qldns.resolve(self.path, 'demo.ql:443', time.monotonic() + 2)

    def test_duplicate_fields_fail(self):
        self.serve_once(lambda request: b'{"version":1,"version":1}\n')
        with self.assertRaises(ValueError):
            qldns.resolve(self.path, 'demo.ql:443', time.monotonic() + 1)

    def test_socket_in_untrusted_directory_is_rejected_before_connect(self):
        self.root.chmod(0o777)
        with self.assertRaisesRegex(ValueError, 'directory|trusted'):
            qldns.resolve(self.path, 'demo.ql:443', time.monotonic() + 1)
        self.root.chmod(0o700)


class ResolverPipeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.client = self.root / 'qldns-client'
        self.config = self.root / 'client.json'
        self.config.write_text('{}')
        self.config.chmod(0o600)

    def script(self, body):
        self.client.write_text(f'#!{sys.executable}\nimport json, sys, time\n'
            f'assert sys.argv[1:] == ["rpc", "--config", {str(self.config)!r}]\n'
            'request = json.loads(sys.stdin.readline())\n'
            f'value = {answer({"id": "placeholder", "authority": "demo.ql:443"})!r}\n'
            'value["id"] = request["id"]\n' + body + '\n')
        self.client.chmod(0o700)

    def resolve(self, seconds=2):
        return qldns.resolve(self.client, 'demo.ql:443', time.monotonic() + seconds,
                             config=self.config)

    def test_real_native_client_stdio_contract(self):
        self.script('print(json.dumps(value), flush=True)')
        self.assertEqual(self.resolve()['record'], record())

    def test_negative_reply_and_wrong_correlation_fail_without_fallback(self):
        self.script('value["status"] = "nxdomain"; value["ttl"] = 30; del value["record"]; print(json.dumps(value))')
        with self.assertRaisesRegex(ValueError, 'nxdomain'):
            self.resolve()
        self.script('value["id"] = "f" * 32; print(json.dumps(value))')
        with self.assertRaisesRegex(ValueError, 'uncorrelated'):
            self.resolve()

    def test_oversize_duplicate_fields_and_multiple_responses_fail(self):
        for body in ('print("x" * 32769)', 'print(\'{"version":1,"version":1}\')',
                     'print(json.dumps(value) + "\\n" + json.dumps(value))'):
            self.script(body)
            with self.subTest(body=body), self.assertRaises(ValueError):
                self.resolve()

    def test_timeout_terminates_child_and_no_expired_process_is_started(self):
        self.script('time.sleep(5)')
        started = time.monotonic()
        with self.assertRaisesRegex(ValueError, 'deadline'):
            self.resolve(.08)
        self.assertLess(time.monotonic() - started, 1)
        with patch('feather.qldns.subprocess.Popen') as launch:
            with self.assertRaisesRegex(ValueError, 'expired'):
                self.resolve(-1)
            launch.assert_not_called()

    def test_untrusted_executable_or_config_is_not_executed(self):
        self.script('print(json.dumps(value))')
        for path in (self.client, self.config):
            mode = path.stat().st_mode & 0o777
            path.chmod(mode | 0o020)
            with self.subTest(path=path.name), self.assertRaisesRegex(ValueError, 'trusted'):
                self.resolve()
            path.chmod(mode)


class ResolverTransportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.registry = self.root / 'ql.json'
        self.registry.write_text(json.dumps({'python': sys.executable, 'sites': {}, 'qldns': {
            'socket': str(self.root / 'client.sock'), 'identity': str(self.root / 'browser.key'),
        }}))
        self.transport = QLTransport(self.registry)
        self.addCleanup(self.transport.close)
        self.response = answer({'id': 'a' * 32, 'authority': 'demo.ql:443'})

    def factory(self, *args, **kwargs):
        worker = Mock()
        worker.request.return_value = QLResponse(200, (), b'content')
        return worker

    def test_dynamic_route_is_local_identity_and_authenticated_record(self):
        with patch('feather.qldns.resolve', return_value=self.response) as resolve, \
                patch('feather.ql_transport._Worker', side_effect=self.factory) as worker:
            self.assertEqual(self.transport.request('ql://demo.ql/path?secret=yes#fragment').body, b'content')
            self.assertEqual(resolve.call_args.args[1], 'demo.ql:443')
            self.assertEqual(worker.call_args.kwargs['identity'], self.root / 'browser.key')
            self.assertEqual(worker.call_args.kwargs['resolved_record'], record())
            self.assertEqual(worker.call_args.args[0], sys.executable)

    def test_record_change_or_expiry_retires_old_worker(self):
        made = []
        def create(*args, **kwargs):
            made.append(self.factory(*args, **kwargs))
            return made[-1]
        with patch('feather.qldns.resolve', return_value=self.response), \
                patch('feather.ql_transport._Worker', side_effect=create):
            self.transport.request('ql://demo.ql/')
            self.transport.request('ql://demo.ql/style.css')
            self.assertEqual(len(made), 1)
            self.response['record']['record_revision'] = 2
            self.transport.request('ql://demo.ql/')
            self.assertEqual(len(made), 2)
            made[0].close.assert_called_once()
            self.transport._resolver_expiry['demo.ql:443'] = time.monotonic() - 1
            self.transport.request('ql://demo.ql/')
            self.assertEqual(len(made), 3)
            made[1].close.assert_called_once()

    def test_resolver_failure_never_uses_previous_route_or_replays_post(self):
        with patch('feather.qldns.resolve', side_effect=[self.response, ValueError('servfail')]), \
                patch('feather.ql_transport._Worker', side_effect=self.factory) as factory:
            self.transport.request('ql://demo.ql/')
            worker = self.transport._workers['demo.ql:443']
            with self.assertRaisesRegex(QLError, 'servfail'):
                self.transport.request('ql://demo.ql/submit', 'POST', body=b'once')
            self.assertEqual(worker.request.call_count, 1)
            self.assertEqual(factory.call_count, 1)

    def test_explicit_route_takes_precedence_without_resolving(self):
        doc = json.loads(self.registry.read_text())
        doc['sites']['demo.ql:443'] = {'config': 'client.toml', 'host': '127.0.0.1'}
        self.registry.write_text(json.dumps(doc))
        with patch('feather.qldns.resolve') as resolve, \
                patch('feather.ql_transport._Worker', side_effect=self.factory):
            self.transport.request('ql://demo.ql/')
            resolve.assert_not_called()


if __name__ == '__main__':
    unittest.main()
