"""Opt-in QL adapter boundary checks against real GLib/Gio/Soup/WebKit types.

Run with system Python after installing Feather's native dependencies:
    /usr/bin/python3 -m unittest discover -s tests -p ql_native.py -v

These tests do not start a renderer or claim website compatibility. The request
and transport boundaries are fixtures; asynchronous reads, main-context
delivery, response objects and header containers use the real native libraries.
WebKit's response properties are write-only, so recording wrappers observe the
arguments to the real native constructor/setters without replacing their work.
"""
from contextlib import ExitStack
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import gi
gi.require_version('Gtk', '4.0')
gi.require_version('Gdk', '4.0')
gi.require_version('Adw', '1')
gi.require_version('WebKit', '6.0')
gi.require_version('Soup', '3.0')
from gi.repository import Gio, GLib, Gdk, Soup, WebKit

from feather.ql_scheme import QLSchemeHandler, check_request_origin
from feather.ql_transport import QLError, QLResponse, parse_ql_uri
from feather.core import NavigationGuard, normalize_input
from feather.tab import BrowserTab


def spin_until(predicate, timeout=3):
    """Drive actual async Gio callbacks without creating a display or renderer."""
    context = GLib.MainContext.default()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        for _ in range(100):
            if not context.pending():
                break
            context.iteration(False)
        if predicate():
            return True
        time.sleep(0.001)
    return False


def drain_callbacks(duration=0.05):
    deadline = time.monotonic() + duration
    spin_until(lambda: time.monotonic() >= deadline, timeout=duration + 1)


class SecurityFixture:
    def __init__(self):
        self.flags = []

    def register_uri_scheme_as_secure(self, scheme):
        self.flags.append(('secure', scheme))

    def register_uri_scheme_as_cors_enabled(self, scheme):
        self.flags.append(('cors', scheme))

    def register_uri_scheme_as_display_isolated(self, scheme):
        self.flags.append(('display-isolated', scheme))


class ContextFixture:
    # A real WebContext may initialize the display/process pool even without a
    # view. Only scheme registration is replaced; tests exercise the real handler.
    def __init__(self):
        self.security = SecurityFixture()
        self.registered = {}

    def get_security_manager(self):
        return self.security

    def register_uri_scheme(self, scheme, callback, user_data=None):
        self.registered[scheme] = (callback, user_data)


class RequestFixture:
    def __init__(self, uri='ql://site.test/index.html', *, method='GET',
                 headers=(), body=None, view=None):
        self.uri, self.method = uri, method
        self.view = view
        self.headers = Soup.MessageHeaders.new(Soup.MessageHeadersType.REQUEST)
        for name, value in headers:
            self.headers.append(name, value)
        self.body = (None if body is None else Gio.MemoryInputStream.new_from_bytes(
            GLib.Bytes.new(body)))
        self.completions = []

    def get_uri(self):
        return self.uri

    def get_http_method(self):
        return self.method

    def get_http_headers(self):
        return self.headers

    def get_http_body(self):
        return self.body

    def get_web_view(self):
        return self.view

    def finish_with_response(self, response):
        self.completions.append(('response', response, threading.get_ident()))

    def finish_error(self, error):
        self.completions.append(('error', error, threading.get_ident()))


class TransportFixture:
    def __init__(self, response=None, *, error=None, hold=False, echo=False):
        self.response = response or QLResponse(
            200, (('content-type', 'application/octet-stream'),), b'\x00\xffQL\x80')
        self.error, self.echo = error, echo
        self.calls = []
        self.entered = threading.Event()
        self.released = threading.Event()
        self.finished = threading.Event()
        self.closed = False
        if not hold:
            self.released.set()

    def request(self, uri, method='GET', headers=(), body=b'', *, deadline=None):
        self.calls.append((uri, method, tuple(headers), body, threading.get_ident()))
        self.entered.set()
        try:
            if not self.released.wait(3):
                raise TimeoutError('Native test fixture was not released')
            if self.error:
                raise self.error
            if self.echo:
                return QLResponse(201, (('content-type', 'application/octet-stream'),), body)
            return self.response
        finally:
            self.finished.set()

    def close(self):
        self.closed = True
        self.released.set()


class ViewFixture:
    """Weak-referenceable view identity without launching a renderer."""
    def __init__(self, navigations=None):
        self.navigations = [] if navigations is None else navigations

    def load_uri(self, uri):
        self.navigations.append(uri)


class NativeResponseObserver:
    """Record write-only parameters while constructing real native responses."""
    def __init__(self):
        self.records = {}
        self.stack = ExitStack()

    def __enter__(self):
        native_new = WebKit.URISchemeResponse.new
        native_type = WebKit.URISchemeResponse.set_content_type
        native_status = WebKit.URISchemeResponse.set_status
        native_headers = WebKit.URISchemeResponse.set_http_headers

        def create(stream, length):
            response = native_new(stream, length)
            self.records[response] = {'stream': stream, 'length': length}
            return response

        def set_content_type(response, content_type):
            native_type(response, content_type)
            self.records[response]['content_type'] = content_type

        def set_status(response, status, reason=None):
            native_status(response, status, reason)
            self.records[response]['status'] = status

        def set_headers(response, headers):
            native_headers(response, headers)
            self.records[response]['headers'] = headers

        for name, replacement in (
            ('new', staticmethod(create)),
            ('set_content_type', set_content_type),
            ('set_status', set_status),
            ('set_http_headers', set_headers),
        ):
            self.stack.enter_context(patch.object(WebKit.URISchemeResponse, name, replacement))
        return self

    def __exit__(self, *exception):
        return self.stack.__exit__(*exception)

    def inspect(self, response):
        recorded = self.records[response]
        result = dict(recorded)
        stream = recorded['stream']
        result['body'] = stream.read_bytes(recorded['length'] + 1, None).get_data()
        fields = []
        recorded['headers'].foreach(lambda name, value, _data: fields.append((name.lower(), value)), None)
        result['headers'] = fields
        return result


class QLNativeBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.main_thread = threading.get_ident()
        self.observer = self.enterContext(NativeResponseObserver())
        self.context = ContextFixture()
        self.handlers = []

    def tearDown(self):
        for handler, transport in self.handlers:
            transport.released.set()
            handler.close()
        drain_callbacks()

    def handler(self, transport=None):
        transport = transport or TransportFixture()
        handler = QLSchemeHandler(self.context, transport)
        self.handlers.append((handler, transport))
        return handler, transport

    def completed(self, request):
        self.assertTrue(spin_until(lambda: request.completions), 'QL request never finished')
        self.assertEqual(len(request.completions), 1)
        self.assertEqual(request.completions[0][2], self.main_thread)
        return request.completions[0][:2]

    def test_binary_response_uses_native_stream_status_and_mime(self):
        handler, transport = self.handler(TransportFixture(QLResponse(
            206, (('content-type', 'application/octet-stream'),
                  ('content-range', 'bytes 0-4/10')), b'\x00\xffQL\x80')))
        request = RequestFixture()
        handler.handle(request)
        kind, response = self.completed(request)
        self.assertEqual(kind, 'response')
        self.assertIsInstance(response, WebKit.URISchemeResponse)
        observed = self.observer.inspect(response)
        self.assertEqual(observed['body'], b'\x00\xffQL\x80')
        self.assertEqual(observed['length'], 5)
        self.assertEqual(observed['status'], 206)
        self.assertEqual(observed['content_type'], 'application/octet-stream')
        self.assertIn(('content-range', 'bytes 0-4/10'), observed['headers'])
        self.assertNotEqual(transport.calls[0][4], self.main_thread)

    def test_post_body_is_read_asynchronously_without_text_conversion(self):
        handler, transport = self.handler(TransportFixture(echo=True))
        payload = b'\x00\xff\r\npost\x80' * 10000
        request = RequestFixture(method='POST', body=payload,
                                 headers=(('Content-Type', 'application/octet-stream'),
                                          ('Origin', 'ql://site.test')))
        handler.handle(request)
        kind, response = self.completed(request)
        self.assertEqual(kind, 'response')
        self.assertEqual(transport.calls[0][0:2], ('ql://site.test/index.html', 'POST'))
        self.assertEqual(transport.calls[0][3], payload)
        self.assertEqual(self.observer.inspect(response)['body'], payload)

    def test_mismatched_and_opaque_origins_never_dispatch_transport(self):
        handler, transport = self.handler()
        for origin in ('ql://other.test', 'https://site.test', 'null'):
            with self.subTest(origin=origin):
                request = RequestFixture(headers=(('Origin', origin),))
                handler.handle(request)
                kind, error = self.completed(request)
                self.assertEqual(kind, 'error')
                self.assertIsInstance(error, GLib.Error)
        self.assertEqual(transport.calls, [])

    def test_native_registration_keeps_ql_out_of_local_file_security(self):
        self.handler()
        self.assertEqual(set(self.context.registered), {'ql'})
        self.assertEqual(set(self.context.security.flags), {
            ('secure', 'ql'), ('cors', 'ql'), ('display-isolated', 'ql')})

    def test_origin_gate_matches_native_explicit_port_identity(self):
        # WebKit does not know a default port for application-defined schemes.
        # Both may map to one QLH1 profile but they remain browser origins with
        # separate script/storage authority.
        implicit = WebKit.SecurityOrigin.new_for_uri('ql://site.test/')
        explicit = WebKit.SecurityOrigin.new_for_uri('ql://site.test:443/')
        self.assertNotEqual(implicit.to_string(), explicit.to_string())
        with self.assertRaises(ValueError):
            check_request_origin('ql://site.test/page', (('origin', 'ql://site.test:443'),))
        with self.assertRaises(ValueError):
            check_request_origin('ql://site.test:443/page', (('origin', 'ql://site.test'),))

    def test_typed_unicode_host_reaches_webkit_as_idna(self):
        uri = normalize_input('ql://bücher.example/docs')
        native = WebKit.SecurityOrigin.new_for_uri(uri)
        authority, _ = parse_ql_uri(uri)
        self.assertEqual(uri, 'ql://xn--bcher-kva.example/docs')
        self.assertEqual(native.get_host(), authority.rsplit(':', 1)[0])

    def test_transport_error_finishes_exactly_once_on_main_context(self):
        handler, _ = self.handler(TransportFixture(error=QLError('Fixture authentication failed')))
        request = RequestFixture()
        handler.handle(request)
        kind, error = self.completed(request)
        self.assertEqual(kind, 'error')
        self.assertIsInstance(error, GLib.Error)
        self.assertIn('authentication failed', error.message)
        drain_callbacks()
        self.assertEqual(len(request.completions), 1)

    def test_native_uri_request_does_not_expose_ql_method(self):
        request = WebKit.URIRequest.new('ql://site.test/form')
        self.assertIsNone(request.get_http_method())

    def test_verified_response_metadata_is_exact_and_one_shot(self):
        handler, _ = self.handler(TransportFixture(QLResponse(
            308, (('location', '/next/'),), b'')))
        view = ViewFixture()
        handler.begin_navigation(view)
        request = RequestFixture('ql://site.test/docs?x=1#part', method='POST', view=view)
        handler.handle(request)
        self.assertEqual(self.completed(request)[0], 'response')
        with self.assertRaises(ValueError):
            handler.take_response_metadata(view, 'ql://site.test/docs?x=1', 308)
        method, headers = handler.take_response_metadata(view, request.uri, 308)
        self.assertEqual(method, 'POST')
        self.assertEqual(dict(headers)['location'], '/next/')
        with self.assertRaises(ValueError):
            handler.take_response_metadata(view, request.uri, 308)

    def test_old_request_cannot_repopulate_new_navigation_metadata(self):
        handler, transport = self.handler(TransportFixture(hold=True))
        view = ViewFixture()
        handler.begin_navigation(view)
        request = RequestFixture(view=view)
        handler.handle(request)
        self.assertTrue(spin_until(transport.entered.is_set))
        handler.begin_navigation(view)
        transport.released.set()
        self.assertEqual(self.completed(request)[0], 'response')
        with self.assertRaises(ValueError):
            handler.take_response_metadata(view, request.uri, 200)
        current = RequestFixture(view=view)
        handler.handle(current)
        self.assertEqual(self.completed(current)[0], 'response')
        self.assertEqual(handler.take_response_metadata(view, current.uri, 200)[0], 'GET')

    def test_duplicate_uri_is_ambiguous_before_second_response_finishes(self):
        handler, transport = self.handler()
        view = ViewFixture()
        handler.begin_navigation(view)
        first = RequestFixture(view=view)
        handler.handle(first)
        self.assertEqual(self.completed(first)[0], 'response')
        transport.released.clear()
        transport.response = QLResponse(308, (('location', '/elsewhere'),), b'')
        second = RequestFixture(view=view)
        handler.handle(second)
        with self.assertRaises(ValueError):
            handler.take_response_metadata(view, first.uri, 200)
        transport.released.set()
        self.assertEqual(self.completed(second)[0], 'response')
        with self.assertRaises(ValueError):
            handler.take_response_metadata(view, second.uri, 308)

    def test_metadata_overflow_never_evicts_collision_evidence(self):
        handler, _ = self.handler()
        handler.MAX_NAVIGATION_RESPONSES = 2
        view = ViewFixture()
        handler.begin_navigation(view)
        for uri in ('ql://site.test/a', 'ql://site.test/b', 'ql://site.test/c'):
            request = RequestFixture(uri, view=view)
            handler.handle(request)
            self.assertEqual(self.completed(request)[0], 'response')
        for uri in ('ql://site.test/a', 'ql://site.test/c'):
            with self.assertRaises(ValueError):
                handler.take_response_metadata(view, uri, 200)

    def test_forgetting_view_and_closing_handler_discard_metadata(self):
        handler, transport = self.handler(TransportFixture(hold=True))
        view = ViewFixture()
        handler.begin_navigation(view)
        request = RequestFixture(view=view)
        handler.handle(request)
        self.assertTrue(spin_until(transport.entered.is_set))
        handler.forget_view(view)
        transport.released.set()
        self.assertEqual(self.completed(request)[0], 'response')
        with self.assertRaises(ValueError):
            handler.take_response_metadata(view, request.uri, 200)
        handler.begin_navigation(view)
        current = RequestFixture(view=view)
        handler.handle(current)
        self.assertEqual(self.completed(current)[0], 'response')
        handler.close()
        with self.assertRaises(ValueError):
            handler.take_response_metadata(view, current.uri, 200)

    def test_existing_content_security_policy_is_preserved(self):
        handler, _ = self.handler(TransportFixture(QLResponse(200, (
            ('content-type', 'text/html; charset=utf-8'),
            ('content-security-policy', "script-src 'self'"),
        ), b'<p>QL page</p>')))
        request = RequestFixture()
        handler.handle(request)
        kind, response = self.completed(request)
        self.assertEqual(kind, 'response')
        observed = self.observer.inspect(response)
        policies = ', '.join(value for name, value in observed['headers']
                             if name == 'content-security-policy')
        self.assertIn("script-src 'self'", policies)
        self.assertIn("frame-ancestors 'self'", policies)

    def test_close_finishes_active_request_once_and_rejects_new_requests(self):
        handler, transport = self.handler(TransportFixture(hold=True))
        request = RequestFixture()
        handler.handle(request)
        self.assertTrue(spin_until(transport.entered.is_set))
        handler.close()
        kind, _ = self.completed(request)
        self.assertEqual(kind, 'error')
        transport.released.set()
        self.assertTrue(spin_until(transport.finished.is_set))
        drain_callbacks()
        self.assertEqual(len(request.completions), 1)
        late_request = RequestFixture()
        handler.handle(late_request)
        kind, _ = self.completed(late_request)
        self.assertEqual(kind, 'error')
        self.assertEqual(len(transport.calls), 1)

    def test_timed_out_queued_request_is_not_dispatched_later(self):
        handler, transport = self.handler(TransportFixture(hold=True))
        active = [RequestFixture() for _ in range(4)]
        for request in active:
            handler.handle(request)
        self.assertTrue(spin_until(lambda: len(transport.calls) == 4))

        # Exercise the real timer callback without waiting the production 35 s.
        # The first four requests retain their ordinary deadlines and occupy
        # the executor; this POST must be cancelled while still in its queue.
        real_timeout_add = GLib.timeout_add
        queued = RequestFixture(method='POST', body=b'queued action')
        with patch.object(GLib, 'timeout_add_seconds',
                          side_effect=lambda seconds, callback, *args:
                          real_timeout_add(10, callback, *args)):
            handler.handle(queued)
        kind, _ = self.completed(queued)
        self.assertEqual(kind, 'error')
        transport.released.set()
        self.assertTrue(spin_until(lambda: all(request.completions for request in active)))
        drain_callbacks()
        self.assertEqual(len(transport.calls), 4)
        self.assertEqual(len(queued.completions), 1)

    def test_late_response_cannot_complete_a_new_request_after_id_reuse(self):
        class TwoRequests(TransportFixture):
            def __init__(self):
                super().__init__(hold=True)
                self.second_entered = threading.Event()
                self.second_released = threading.Event()

            def request(self, uri, method='GET', headers=(), body=b'', *, deadline=None):
                if uri == 'ql://old.test/':
                    self.entered.set()
                    if not self.released.wait(3):
                        raise TimeoutError('Old fixture not released')
                    self.finished.set()
                    return QLResponse(200, (('content-type', 'text/plain'),), b'old site')
                self.second_entered.set()
                if not self.second_released.wait(3):
                    raise TimeoutError('New fixture not released')
                return QLResponse(200, (('content-type', 'text/plain'),), b'new site')

            def close(self):
                super().close()
                self.second_released.set()

        handler, transport = self.handler(TwoRequests())
        old = RequestFixture('ql://old.test/')
        new = RequestFixture('ql://new.test/')
        real_timeout_add = GLib.timeout_add
        # Python can reuse object identities after an errored request is freed.
        # Force that otherwise nondeterministic condition while leaving actual
        # futures, native timers and GLib completion dispatch intact.
        with patch('feather.ql_scheme.id', return_value=7, create=True):
            with patch.object(GLib, 'timeout_add_seconds',
                              side_effect=lambda seconds, callback, *args:
                              real_timeout_add(10, callback, *args)):
                handler.handle(old)
            self.assertTrue(spin_until(transport.entered.is_set))
            self.assertEqual(self.completed(old)[0], 'error')
            handler.handle(new)
        self.assertTrue(spin_until(transport.second_entered.is_set))
        transport.released.set()
        self.assertTrue(spin_until(transport.finished.is_set))
        drain_callbacks()
        self.assertEqual(new.completions, [], 'Late response A completed unrelated request B')
        transport.second_released.set()
        kind, response = self.completed(new)
        self.assertEqual(kind, 'response')
        self.assertEqual(self.observer.inspect(response)['body'], b'new site')


class QLNativeTabPolicyTests(unittest.TestCase):
    """Exercise tab redirect decisions with native enums and main-context work."""
    def setUp(self):
        self.navigations = []
        self.errors = []
        self.view = ViewFixture(self.navigations)
        self.transport = TransportFixture()
        self.handler = QLSchemeHandler(ContextFixture(), self.transport)
        self.handler.begin_navigation(self.view)
        self.tab = SimpleNamespace(
            view=self.view, uri='ql://site.test/docs', failed=False,
            window=SimpleNamespace(engine=SimpleNamespace(ql_handler=self.handler),
                                   schedule_save=lambda: None),
            dirty=False, post_guard=False,
            navigation_generation=0,
            ql_redirect_count=0, ql_pending_redirect=None,
            navigation=NavigationGuard(), update=lambda: None,
            show_error=lambda *args: self.errors.append(args))

    def tearDown(self):
        self.handler.close()
        drain_callbacks()

    def redirect(self, status=308, location='/docs/', method='GET', capture=True, ignore=None):
        if capture:
            headers = () if location is None else (('location', location),)
            self.transport.response = QLResponse(status, headers, b'')
            request = RequestFixture('ql://site.test/docs', method=method, view=self.view)
            self.handler.handle(request)
            self.assertTrue(spin_until(lambda: request.completions))
            self.assertEqual(request.completions[0][0], 'response')
        response = SimpleNamespace(
            get_uri=lambda: 'ql://site.test/docs',
            get_status_code=lambda: status,
            get_http_headers=lambda: None)
        decision = SimpleNamespace(
            get_response=lambda: response,
            is_main_frame_main_resource=lambda: True,
            is_mime_type_supported=lambda: True,
            get_request=lambda: SimpleNamespace(get_http_method=lambda: None),
            ignore=(lambda: None) if ignore is None else ignore)
        return BrowserTab._policy(self.tab, self.view, decision, WebKit.PolicyDecisionType.RESPONSE)

    def test_directory_redirect_navigates_with_the_final_ql_address(self):
        self.assertTrue(self.redirect())
        self.assertTrue(spin_until(lambda: self.navigations))
        self.assertEqual(self.navigations, ['ql://site.test/docs/'])
        self.assertEqual(self.tab.uri, 'ql://site.test/docs/')
        self.assertEqual(self.errors, [])

    def test_directory_redirect_survives_cancelled_uri_rollback(self):
        self.assertTrue(self.redirect())
        # Ignoring a provisional response can restore the previous committed
        # page's URI before GLib dispatches our deferred redirect. This is a
        # notification about cancellation, not a new navigation generation.
        self.view.get_uri = lambda: 'ql://site.test/'
        self.view.is_loading = lambda: False
        BrowserTab._uri_changed(self.tab, self.view, None)
        self.assertTrue(spin_until(lambda: self.navigations))
        self.assertEqual(self.navigations, ['ql://site.test/docs/'])
        self.assertEqual(self.tab.uri, 'ql://site.test/docs/')
        self.assertIsNone(self.tab.ql_pending_redirect)
        self.assertEqual(self.errors, [])

    def test_directory_redirect_survives_synchronous_cancelled_uri_rollback(self):
        self.view.get_uri = lambda: 'ql://site.test/'
        self.view.is_loading = lambda: False
        self.assertTrue(self.redirect(
            ignore=lambda: BrowserTab._uri_changed(self.tab, self.view, None)))
        self.assertTrue(spin_until(lambda: self.navigations))
        self.assertEqual(self.navigations, ['ql://site.test/docs/'])
        self.assertEqual(self.tab.uri, 'ql://site.test/docs/')
        self.assertIsNone(self.tab.ql_pending_redirect)
        self.assertEqual(self.errors, [])

    def test_cross_origin_redirect_never_navigates(self):
        self.assertTrue(self.redirect(location='ql://other.test/docs/'))
        drain_callbacks()
        self.assertEqual(self.navigations, [])
        self.assertEqual(len(self.errors), 1)

    def test_redirect_does_not_resubmit_a_post_body(self):
        self.assertTrue(self.redirect(status=307, method='POST'))
        drain_callbacks()
        self.assertEqual(self.navigations, [])
        self.assertEqual(len(self.errors), 1)

    def test_redirect_loop_is_stopped(self):
        self.tab.ql_redirect_count = 10
        self.assertTrue(self.redirect())
        drain_callbacks()
        self.assertEqual(self.navigations, [])
        self.assertEqual(len(self.errors), 1)

    def test_deferred_redirect_does_not_replace_later_user_navigation(self):
        self.assertTrue(self.redirect())
        self.tab.uri = 'https://example.com/'
        drain_callbacks()
        self.assertEqual(self.navigations, [])
        self.assertEqual(self.tab.uri, 'https://example.com/')
        self.assertIsNone(self.tab.ql_pending_redirect)

    def test_deferred_redirect_does_not_replace_explicit_navigation(self):
        self.tab.window.closing = False
        self.tab.ensure_view = lambda: None
        self.tab.container = object()
        self.view.set_visible = lambda visible: None
        self.view.get_parent = lambda: self.tab.container
        self.assertTrue(self.redirect())
        BrowserTab.navigate(self.tab, 'https://example.com/')
        drain_callbacks()
        self.assertEqual(self.navigations, ['https://example.com/'])
        self.assertEqual(self.tab.uri, 'https://example.com/')
        self.assertIsNone(self.tab.ql_pending_redirect)

    def test_deferred_redirect_does_not_replace_new_provisional_navigation(self):
        self.assertTrue(self.redirect())
        BrowserTab._load_changed(self.tab, self.view, WebKit.LoadEvent.STARTED)
        drain_callbacks()
        self.assertEqual(self.navigations, [])
        self.assertIsNone(self.tab.ql_pending_redirect)

    def test_missing_verified_metadata_cannot_follow_redirect(self):
        self.assertTrue(self.redirect(capture=False))
        drain_callbacks()
        self.assertEqual(self.navigations, [])
        self.assertEqual(len(self.errors), 1)

    def test_nonredirect_post_response_retains_edit_protection(self):
        self.assertFalse(self.redirect(status=200, location=None, method='POST'))
        self.assertTrue(self.tab.post_guard)
        self.assertTrue(self.tab.dirty)
        self.assertEqual(self.errors, [])

    def test_unknown_method_ql_form_with_control_never_becomes_get_tab(self):
        self.tab.window.new_tab = lambda *args, **kwargs: self.navigations.append(args[0])
        ignored = []
        action = SimpleNamespace(
            get_request=lambda: SimpleNamespace(get_uri=lambda: 'ql://site.test/form',
                                                get_http_method=lambda: None),
            is_user_gesture=lambda: True,
            get_navigation_type=lambda: WebKit.NavigationType.FORM_SUBMITTED,
            get_modifiers=lambda: Gdk.ModifierType.CONTROL_MASK,
            get_mouse_button=lambda: 1)
        decision = SimpleNamespace(get_navigation_action=lambda: action,
                                   ignore=lambda: ignored.append(True))
        self.assertFalse(BrowserTab._policy(self.tab, self.view, decision,
                                           WebKit.PolicyDecisionType.NAVIGATION_ACTION))
        self.assertTrue(self.tab.post_guard)
        self.assertTrue(self.tab.dirty)
        self.assertEqual(self.navigations, [])
        self.assertEqual(ignored, [])


if __name__ == '__main__':
    unittest.main(verbosity=2)
