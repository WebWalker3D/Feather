"""Protocol boundary tests; the real UDP fixture is in ql_loopback.py."""
import base64
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import ANY, Mock, patch

from feather.ql_transport import (
    MAX_BODY_BYTES, QLError, QLResponse, QLTransport, parse_ql_uri,
    _request_headers, _decode_response,
    _Worker,
)


class QLURLTests(unittest.TestCase):
    def test_authority_default_port_query_order_and_fragment(self):
        self.assertEqual(parse_ql_uri('QL://Demo.QL/a?z=2&z=1#section'),
                         ('demo.ql:443', '/a?z=2&z=1'))
        self.assertEqual(parse_ql_uri('ql://localhost:49444'), ('localhost:49444', '/'))

    def test_path_unicode_and_percent_normalization(self):
        self.assertEqual(parse_ql_uri('ql://demo.ql/%7e/caf%c3%a9?q=%7e&n=é'),
                         ('demo.ql:443', '/~/caf%C3%A9?q=%7E&n=%C3%A9'))
        self.assertEqual(parse_ql_uri('ql://demo.ql/café'), ('demo.ql:443', '/caf%C3%A9'))

    def test_rejects_ambiguous_authorities_and_unsafe_targets(self):
        for uri in ('https://demo.ql/', 'ql:///x', 'ql://user:pw@demo.ql/',
                    'ql://demo.ql:/', 'ql://demo.ql:0/', 'ql://demo.ql:65536/',
                    'ql://demo%2Eql/', 'ql://-demo.ql/', 'ql://demo..ql/',
                    'ql://[::1]/', 'ql://demo.ql/a\\b', 'ql://demo.ql/../x',
                    'ql://demo.ql/%2E%2e/x', 'ql://demo.ql/a%2fb',
                    'ql://demo.ql/a%5Cb', 'ql://demo.ql/%00', 'ql://demo.ql/%FF',
                    'ql://demo.ql/x?q=%0A', 'ql://demo.ql/x?q=%xy',
                    'ql://demo.ql/with space', 'ql://demo.ql/\x7f', ' ql://demo.ql/'):
            with self.subTest(uri=uri), self.assertRaises(ValueError):
                parse_ql_uri(uri)

    def test_target_bound(self):
        with self.assertRaises(QLError):
            parse_ql_uri('ql://demo.ql/' + 'a' * 8192)


class QLHeadersTests(unittest.TestCase):
    def test_hop_fields_and_connection_nominations_are_removed(self):
        fields = _request_headers((('Connection', 'keep-alive, X-Secret'),
                                   ('X-Secret', 'token'), ('Host', 'wrong'),
                                   ('Accept-Encoding', 'gzip, br'),
                                   ('Content-Length', '999'), ('Accept', 'text/html')))
        self.assertEqual(fields, (('accept', 'text/html'), ('accept-encoding', 'identity')))

    def test_cookie_and_repeatable_fields_preserve_value_order(self):
        fields = dict(_request_headers((('Cookie', 'a=1'), ('cookie', 'b=2'),
                                        ('Accept', 'text/html'), ('accept', '*/*'))))
        self.assertEqual(fields['cookie'], 'a=1; b=2')
        self.assertEqual(fields['accept'], 'text/html, */*')

    def test_malformed_or_oversized_headers_fail_before_network(self):
        for fields in ((('x', 'bad\r\nInjected: yes'),), (('bad name', 'value'),),
                       (('x', 'z' * 8193),), (('content-encoding', 'gzip'),),
                       tuple((f'x-{i}', 'a') for i in range(65))):
            with self.subTest(fields=repr(fields)[:70]), self.assertRaises(QLError):
                _request_headers(fields)

    def test_verified_response_preserves_status_bytes_and_cookies(self):
        result = _decode_response({'id': 2, 'status': 201,
                                   'headers': [['content-type', 'application/octet-stream'],
                                               ['set-cookie', 'b=2'], ['set-cookie', 'a=1']],
                                   'body': base64.b64encode(b'\x00\xff').decode()}, 2, 'POST')
        self.assertEqual(result, QLResponse(201, (('content-type', 'application/octet-stream'),
                                                ('set-cookie', 'b=2'), ('set-cookie', 'a=1')), b'\x00\xff'))

    def test_worker_contract_rejects_correlation_framing_and_bodies(self):
        original = {'id': 1, 'status': 200, 'headers': [], 'body': ''}
        for changes, method in (({'id': 2}, 'GET'), ({'status': 100}, 'GET'),
                                ({'body': '!!!!'}, 'GET'),
                                ({'headers': [['content-length', '4']]}, 'GET'),
                                ({'body': 'YQ=='}, 'HEAD'),
                                ({'status': 204, 'body': 'YQ=='}, 'GET'),
                                ({'headers': [['x', 'one'], ['x', 'two']]}, 'GET')):
            with self.subTest(changes=changes), self.assertRaises(QLError):
                _decode_response({**original, **changes}, 1, method)


class QLTransportTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.config = self.root / 'sites.json'

    def registry(self, **changes):
        value = {'python': sys.executable,
                 'sites': {'demo.ql:443': {'config': 'client.toml', 'host': '127.0.0.1'}}}
        value.update(changes)
        self.config.write_text(json.dumps(value))

    def test_missing_registry_is_lazy_and_actionable(self):
        transport = QLTransport(self.config)
        self.addCleanup(transport.close)
        with self.assertRaisesRegex(QLError, 'QL.*config|QL.*sites|Quantum Leap.*config'):
            transport.request('ql://demo.ql/')

    def test_unknown_site_never_spawns_a_worker(self):
        self.registry()
        with patch('feather.ql_transport._Worker') as worker:
            transport = QLTransport(self.config)
            self.addCleanup(transport.close)
            with self.assertRaisesRegex(QLError, 'configured|registered|trusted'):
                transport.request('ql://unknown.ql/')
            worker.assert_not_called()

    def test_route_is_pinned_and_relative_config_is_local(self):
        self.registry()
        with patch('feather.ql_transport._Worker') as factory:
            factory.return_value.request.return_value = QLResponse(200, (), b'ok')
            transport = QLTransport(self.config)
            self.addCleanup(transport.close)
            self.assertEqual(transport.request('ql://Demo.QL/a#b').body, b'ok')
            self.assertEqual(factory.call_args.args[1:4],
                             (self.root / 'client.toml', '127.0.0.1', 'demo.ql:443'))
            factory.return_value.request.assert_called_once_with('/a', 'GET',
                                                (('accept-encoding', 'identity'),), b'', deadline=ANY)

    def test_failed_post_is_not_replayed(self):
        self.registry()
        with patch('feather.ql_transport._Worker') as factory:
            factory.return_value.request.side_effect = QLError('remote effects unconfirmed')
            transport = QLTransport(self.config)
            self.addCleanup(transport.close)
            with self.assertRaisesRegex(QLError, 'unconfirmed'):
                transport.request('ql://demo.ql/submit', 'POST', body=b'one operation')
            factory.return_value.request.assert_called_once()

    def test_body_limit_and_disallowed_methods_fail_before_spawn(self):
        self.registry()
        with patch('feather.ql_transport._Worker') as factory:
            transport = QLTransport(self.config)
            self.addCleanup(transport.close)
            for method, body in (('CONNECT', b''), ('POST', b'a' * (MAX_BODY_BYTES + 1)),
                                 ('GET', b'not allowed')):
                with self.subTest(method=method), self.assertRaises(QLError):
                    transport.request('ql://demo.ql/', method, body=body)
            factory.assert_not_called()

    def test_registry_rejects_endpoint_dns_and_unsafe_runtime(self):
        for changes in ({'python': 'python'},
                        {'sites': {'demo.ql:443': {'config': 'client.toml', 'host': 'example.com'}}},
                        {'sites': {'demo.ql:443/other': {'config': 'client.toml', 'host': '127.0.0.1'}}}):
            self.registry(**changes)
            transport = QLTransport(self.config)
            try:
                with self.assertRaises(QLError):
                    transport.request('ql://demo.ql/')
            finally:
                transport.close()

    def test_closed_transport_refuses_requests(self):
        transport = QLTransport(self.config)
        transport.close()
        with self.assertRaisesRegex(QLError, 'closed'):
            transport.request('ql://demo.ql/')

    def test_external_expired_deadline_prevents_configuration_and_worker_start(self):
        transport = QLTransport(self.config)
        self.addCleanup(transport.close)
        with patch('feather.ql_transport._Worker') as worker:
            with self.assertRaisesRegex(QLError, 'expired before dispatch'):
                transport.request('ql://demo.ql/', deadline=time.monotonic() - 1)
            worker.assert_not_called()

    def test_external_deadline_must_be_finite_and_does_not_extend_local_cap(self):
        self.registry()
        transport = QLTransport(self.config)
        self.addCleanup(transport.close)
        with patch('feather.ql_transport._Worker') as worker:
            for deadline in (True, 'soon', float('nan'), float('inf'), float('-inf')):
                with self.subTest(deadline=deadline), self.assertRaises(QLError):
                    transport.request('ql://demo.ql/', deadline=deadline)
            worker.assert_not_called()
            worker.return_value.request.return_value = QLResponse(200, (), b'ok')
            with patch('feather.ql_transport.time.monotonic', return_value=100.0):
                transport.request('ql://demo.ql/', deadline=200.0)
            self.assertEqual(worker.return_value.request.call_args.kwargs['deadline'], 130.0)

    def test_ninth_site_evicts_the_oldest_idle_worker(self):
        self.registry(sites={f'site{i}.ql:443': {'config': f'client{i}.toml', 'host': '127.0.0.1'}
                             for i in range(9)})
        made = []
        def create(*_args, **_kwargs):
            worker = Mock()
            worker.request.return_value = QLResponse(200, (), b'ok')
            made.append(worker)
            return worker
        with patch('feather.ql_transport._Worker', side_effect=create):
            transport = QLTransport(self.config)
            self.addCleanup(transport.close)
            for i in range(9):
                self.assertEqual(transport.request(f'ql://site{i}.ql/').body, b'ok')
            self.assertEqual(len(made), 9)
            made[0].close.assert_called_once()
            self.assertEqual(sum(worker.close.called for worker in made), 1)

    def test_worker_cap_does_not_interrupt_an_active_request(self):
        self.registry(sites={name + ':443': {'config': 'client.toml', 'host': '127.0.0.1'}
                             for name in ('one.ql', 'two.ql')})
        entered, release = threading.Event(), threading.Event()
        failures = []
        worker = Mock()
        def hold(*_args, **_kwargs):
            entered.set()
            release.wait(2)
            return QLResponse(200, (), b'ok')
        worker.request.side_effect = hold
        with patch('feather.ql_transport.MAX_WORKERS', 1), patch('feather.ql_transport._Worker', return_value=worker):
            transport = QLTransport(self.config)
            self.addCleanup(transport.close)
            def request():
                try:
                    transport.request('ql://one.ql/')
                except Exception as error:
                    failures.append(error)
            thread = threading.Thread(target=request)
            thread.start()
            self.assertTrue(entered.wait(1))
            try:
                with self.assertRaisesRegex(QLError, 'busy'):
                    transport.request('ql://two.ql/')
                worker.close.assert_not_called()
            finally:
                release.set()
                thread.join(2)
            self.assertEqual(failures, [])


class QLIPCTests(unittest.TestCase):
    """Exercise actual child pipes, including input/output larger than a pipe."""
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        script = Path(directory.name) / 'fixture.py'
        script.write_text('''import base64, json, sys
print(json.dumps({'ready': True, 'timeout': 1, 'max_body': 16777216}), flush=True)
for line in sys.stdin:
    request = json.loads(line)
    body = (base64.b64encode(str(sys.flags.isolated).encode()).decode()
            if request['target'] == '/isolation' else request['body'])
    number = request['id'] + (1 if request['target'] == '/wrong-id' else 0)
    print(json.dumps({'id': number, 'status': 200, 'headers': [], 'body': body}), flush=True)
''')
        with patch('feather.ql_transport._WORKER_PATH', script):
            self.worker = _Worker(sys.executable, Path(directory.name) / 'unused.toml',
                                   '127.0.0.1', 'demo.ql:443')
        self.addCleanup(self.worker.close)
        self.assertEqual(self.worker.request('/isolation', 'GET', (), b'').body, b'1')

    def test_binary_upload_roundtrip_over_actual_bounded_pipes(self):
        body = bytes(range(256)) * 4096
        self.assertEqual(self.worker.request('/echo', 'POST', (), body).body, body)
        self.assertEqual(self.worker.request('/isolation', 'GET', (), b'').body, b'1')

    def test_mismatched_response_id_retires_worker_without_replay(self):
        with self.assertRaisesRegex(QLError, 'uncorrelated'):
            self.worker.request('/wrong-id', 'POST', (), b'one operation')
        self.assertEqual(self.worker.counter, 2)
        self.assertIsNotNone(self.worker.process.poll())

    def test_expired_queued_request_never_dispatches_or_kills_active_worker(self):
        errors = []
        self.worker.lock.acquire()
        def request():
            try:
                self.worker.request('/echo', 'POST', (), b'never send', deadline=time.monotonic() + .05)
            except QLError as error:
                errors.append(error)
        thread = threading.Thread(target=request)
        thread.start()
        thread.join(1)
        self.worker.lock.release()
        self.assertFalse(thread.is_alive())
        self.assertEqual(len(errors), 1)
        self.assertIn('before dispatch', str(errors[0]))
        self.assertEqual(self.worker.counter, 1)
        self.assertIsNone(self.worker.process.poll())
        self.assertEqual(self.worker.request('/echo', 'POST', (), b'ok').body, b'ok')

    def test_close_prevents_an_already_queued_request_from_starting(self):
        errors = []
        self.worker.lock.acquire()
        def request():
            try:
                self.worker.request('/echo', 'POST', (), b'never send')
            except QLError as error:
                errors.append(error)
        thread = threading.Thread(target=request)
        thread.start()
        self.worker.close()
        self.worker.lock.release()
        thread.join(1)
        self.assertFalse(thread.is_alive())
        self.assertEqual(len(errors), 1)
        self.assertEqual(self.worker.counter, 1)

    def test_resolved_route_expiring_in_queue_prevents_content_dispatch(self):
        errors = []
        self.worker.valid_until = time.monotonic() + .03
        self.worker.lock.acquire()
        def request():
            try:
                self.worker.request('/echo', 'POST', (), b'never send')
            except QLError as error:
                errors.append(error)
        thread = threading.Thread(target=request)
        thread.start()
        time.sleep(.05)
        self.worker.lock.release()
        thread.join(1)
        self.assertEqual(len(errors), 1)
        self.assertIn('route expired', str(errors[0]))
        self.assertEqual(self.worker.counter, 1)
        self.assertIsNone(self.worker.process.poll())

    def test_external_deadline_expires_while_public_request_waits_for_origin(self):
        registry = self.root / 'sites.json'
        registry.write_text(json.dumps({'python': sys.executable, 'sites': {
            'demo.ql:443': {'config': 'unused.toml', 'host': '127.0.0.1'}}}))
        transport = QLTransport(registry)
        self.addCleanup(transport.close)
        errors = []
        external_deadline = time.monotonic() + .05
        self.worker.lock.acquire()
        def request():
            try:
                transport.request('ql://demo.ql/echo', 'POST', body=b'never send',
                                  deadline=external_deadline)
            except Exception as error:
                errors.append(error)
        with patch('feather.ql_transport._Worker', return_value=self.worker):
            thread = threading.Thread(target=request)
            thread.start()
            try:
                thread.join(.5)
                self.assertFalse(thread.is_alive(), 'The external deadline was replaced with a new budget')
            finally:
                self.worker.lock.release()
                thread.join(1)
            self.assertEqual(len(errors), 1)
            self.assertIsInstance(errors[0], QLError)
            self.assertIn('before dispatch', str(errors[0]))
            self.assertEqual(self.worker.counter, 1, 'An expired queued write reached the subprocess')
            self.assertIsNone(self.worker.process.poll())
            self.assertEqual(transport.request('ql://demo.ql/echo', 'POST', body=b'ok').body, b'ok')


if __name__ == '__main__':
    unittest.main()
