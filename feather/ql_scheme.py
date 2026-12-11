"""WebKit's native ql:// boundary; no HTTP gateway or injected page bridge.

The transport returns complete authenticated QLH1 responses. Only this module
adapts those responses to WebKit, and all WebKit calls stay on the GTK thread.
The pure policy functions are importable without a native desktop runtime.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from http import HTTPStatus
from itertools import count
import re
import time
from urllib.parse import urljoin, urlsplit, urlunsplit
from weakref import WeakKeyDictionary, ref


# Each response adds this as a separate policy, intersecting any policy the site
# supplies. Pinned client credentials must not be usable by another web origin.
QL_CONTENT_POLICY = (
    "default-src 'self'; script-src 'self' 'unsafe-inline'; "
    "style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; "
    "media-src 'self' blob:; connect-src 'self'; form-action 'self'; "
    "frame-src 'self'; frame-ancestors 'self'; base-uri 'self'; object-src 'none'"
)
REDIRECT_STATUSES = frozenset((301, 302, 303, 307, 308))


def _browser_origin(uri):
    from .ql_transport import parse_ql_uri
    authority, _ = parse_ql_uri(uri)
    # QLH1 defaults to logical port 443, but WebKit has no registered default
    # port for a custom scheme. ql://host and ql://host:443 are distinct web
    # origins even when the transport registry maps them to the same profile.
    return authority.rsplit(':', 1)[0], urlsplit(uri).port


def check_request_origin(uri, headers):
    """Reject explicit cross-origin/opaque fetch and form requests before IO."""
    destination = _browser_origin(uri)
    origins = [value for name, value in headers if name.lower() == 'origin']
    if not origins:
        return  # Native navigation and same-origin assets need not send Origin.
    if len(origins) != 1:
        raise ValueError('QL requests must have a single same-origin Origin.')
    origin = origins[0]
    parts = urlsplit(origin)
    if parts.path or parts.query or parts.fragment:
        raise ValueError('The QL request Origin is not an origin address.')
    if _browser_origin(origin) != destination:
        raise ValueError('Cross-origin QL requests are blocked for pinned sites.')


def browser_response_headers(headers):
    """Preserve QLH1 fields while enforcing the browser's pinned-site policy."""
    result = []
    for name, value in headers:
        if (not isinstance(name, str) or not re.fullmatch(r"[!#$%&'*+.^_`|~0-9a-z-]+", name)
                or not isinstance(value, str) or not value.isascii()
                or any(ord(c) < 32 or ord(c) == 127 for c in value)):
            raise ValueError('QL response contains an invalid header.')
        if name.startswith('access-control-') or name in ('cache-control', 'referrer-policy'):
            continue
        result.append((name, value))
    result.extend((('content-security-policy', QL_CONTENT_POLICY),
                   ('cache-control', 'no-store'), ('referrer-policy', 'same-origin')))
    return tuple(result)


def ql_redirect_target(uri, location, status, method='GET'):
    """Resolve a verified main-document redirect without changing its trust scope.

    WebKit's custom-scheme response API does not implement HTTP redirect handling.
    The tab can perform a fresh GET navigation, but must never replay an upload.
    """
    if status not in REDIRECT_STATUSES:
        raise ValueError('Not a QL redirect response.')
    if method.upper() not in ('GET', 'HEAD') and status in (307, 308):
        raise ValueError('This QL redirect requires resubmitting a request body. '
                         'Feather did not resubmit it automatically.')
    if (not isinstance(location, str) or not location or len(location) > 16384
            or any(ord(c) <= 32 or ord(c) == 127 for c in location)):
        raise ValueError('The QL redirect address is invalid.')
    original = _browser_origin(uri)
    parts = urlsplit(location)
    if parts.scheme:
        target = location
    else:
        # urllib's relative-scheme list does not include ql. Use a temporary
        # hierarchical scheme solely for joining; nothing is sent over HTTPS.
        base = urlsplit(uri)._replace(scheme='https')
        joined = urlsplit(urljoin(urlunsplit(base), location))
        target = urlunsplit(joined._replace(scheme='ql'))
    resolved = urlsplit(target)
    has_query = bool(resolved.query)
    if '?' in location.split('#', 1)[0]:
        # urljoin treats an explicitly empty query as absent and can otherwise
        # resend the original query (including a one-time action or token).
        resolved = resolved._replace(query=parts.query)
        has_query = True
    elif not (parts.scheme or parts.netloc or parts.path):
        has_query = has_query or '?' in uri.split('#', 1)[0]
    has_fragment = '#' in location or '#' in uri
    fragment = parts.fragment if '#' in location else urlsplit(uri).fragment
    target = urlunsplit(resolved._replace(query='', fragment=''))
    if has_query:
        target += '?' + resolved.query
    if has_fragment:
        target += '#' + fragment
    destination = _browser_origin(target)
    if destination != original:
        raise ValueError('The QL redirect changes the browser origin. '
                         'Open the destination explicitly to choose another site.')
    return target


class QLSchemeHandler:
    """Bounded asynchronous adapter registered once for each browser context."""
    MAX_PENDING = 64
    MAX_BUFFERED_UPLOADS = 32 * 1024 * 1024
    MAX_NAVIGATION_RESPONSES = 64
    READ_SIZE = 64 * 1024

    def __init__(self, context, transport):
        import gi
        gi.require_version('WebKit', '6.0')
        gi.require_version('Soup', '3.0')
        from gi.repository import Gio, GLib, Soup, WebKit
        self.Gio, self.GLib, self.Soup, self.WebKit = Gio, GLib, Soup, WebKit
        self.transport = transport
        self.executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix='feather-ql')
        self.pending = {}
        self.request_tokens = count(1)
        self.navigation_epochs = WeakKeyDictionary()
        self.buffered_uploads = 0
        self.closed = False
        security = context.get_security_manager()
        security.register_uri_scheme_as_secure('ql')
        security.register_uri_scheme_as_cors_enabled('ql')
        security.register_uri_scheme_as_display_isolated('ql')
        context.register_uri_scheme('ql', self.handle, None)

    def begin_navigation(self, view):
        """Fence response metadata from the previous provisional document."""
        if not self.closed:
            self.navigation_epochs[view] = dict(arrivals={}, responses={}, overflow=False)

    def forget_view(self, view):
        self.navigation_epochs.pop(view, None)

    def _capture_navigation(self, view, uri):
        if view is None:
            return None
        if view not in self.navigation_epochs:
            self.begin_navigation(view)
        epoch = self.navigation_epochs[view]
        if epoch['overflow']:
            return epoch
        arrivals = epoch['arrivals']
        if uri in arrivals:
            # A same-URL subresource and document cannot be distinguished by
            # URIResponse. Keep the ambiguity even after either one completes.
            arrivals[uri] = 2
            for key in tuple(epoch['responses']):
                if key[0] == uri:
                    del epoch['responses'][key]
        elif len(arrivals) >= self.MAX_NAVIGATION_RESPONSES:
            # Evicting an entry could turn two candidates into a false singleton.
            # Drop data but retain a fail-closed overflow marker for this epoch.
            epoch['overflow'] = True
            arrivals.clear()
            epoch['responses'].clear()
        else:
            arrivals[uri] = 1
        return epoch

    def _record_response_metadata(self, state, status, headers):
        view = state['view']() if state['view'] is not None else None
        epoch = state['navigation_epoch']
        if (self.closed or view is None or epoch is None
                or self.navigation_epochs.get(view) is not epoch or epoch['overflow']
                or epoch['arrivals'].get(state['uri']) != 1):
            return
        key = (state['uri'], status)
        epoch['responses'].setdefault(key, []).append((state['method'], headers))

    def take_response_metadata(self, view, uri, status):
        """Return one verified main-response record; never guess a QL method.

        WebKit's URIResponse hides HTTP headers and URIRequest hides the method
        for custom schemes. URISchemeRequest exposes the real method, so capture
        it with the verified response before finishing that native request.
        """
        epoch = self.navigation_epochs.get(view)
        if (self.closed or epoch is None or epoch['overflow']
                or epoch['arrivals'].get(uri) != 1):
            raise ValueError('QL navigation response metadata is missing or ambiguous. Reload the page.')
        candidates = epoch['responses'].pop((uri, status), ())
        if len(candidates) != 1:
            raise ValueError('QL navigation response metadata is missing or ambiguous. Reload the page.')
        return candidates[0]

    def _error(self, request, message):
        error = self.GLib.Error.new_literal(self.Gio.io_error_quark(),
                                           str(message)[:600], self.Gio.IOErrorEnum.FAILED)
        request.finish_error(error)

    def handle(self, request, *_user_data):
        """Capture WebKit-owned data on GTK before dispatching transport work."""
        from .ql_transport import MAX_BODY_BYTES
        if self.closed:
            self._error(request, 'QL browsing has shut down.')
            return
        if len(self.pending) >= self.MAX_PENDING:
            self._error(request, 'Too many pending QL requests. Try reloading the page.')
            return
        key = None
        deadline = time.monotonic() + 30.0
        try:
            uri = request.get_uri()
            method = request.get_http_method()
            if not isinstance(method, str) or not method:
                raise ValueError('The native QL request method is unavailable; nothing was submitted.')
            headers = []
            native_headers = request.get_http_headers()
            if native_headers is not None:
                native_headers.foreach(lambda name, value, *_: headers.append((name, value)), None)
            check_request_origin(uri, headers)
            stream = request.get_http_body()
            view = request.get_web_view()
            epoch = self._capture_navigation(view, uri)
            state = dict(request=request, uri=uri, method=method, headers=tuple(headers),
                         stream=stream, body=bytearray(), cancellable=self.Gio.Cancellable(),
                         limit=MAX_BODY_BYTES, future=None, timer=0, deadline=deadline,
                         view=ref(view) if view is not None else None, navigation_epoch=epoch)
            # A timed-out request can be freed while its transport future still
            # runs. Object ids can then be reused, but these callback tokens
            # cannot route a stale response to a later document.
            key = next(self.request_tokens)
            self.pending[key] = state
            # Bounds stalled WebKit upload streams as well as transport waits.
            state['timer'] = self.GLib.timeout_add_seconds(35, self._timed_out, key)
            if stream is None:
                self._submit(key)
            else:
                self._read_body(key)
        except Exception as exc:
            if key is not None and key in self.pending:
                self._finish(key, error=exc)
            else:
                self._error(request, exc)

    def _read_body(self, key):
        state = self.pending.get(key)
        if state is None:
            return
        state['stream'].read_bytes_async(self.READ_SIZE, self.GLib.PRIORITY_DEFAULT,
                                         state['cancellable'], self._body_read, key)

    def _body_read(self, stream, result, key):
        state = self.pending.get(key)
        if state is None:
            return
        try:
            data = bytes(stream.read_bytes_finish(result).get_data())
            if not data:
                self._submit(key)
                return
            if len(state['body']) + len(data) > state['limit']:
                raise ValueError('QL request body exceeds the 16 MiB browser limit.')
            if self.buffered_uploads + len(data) > self.MAX_BUFFERED_UPLOADS:
                raise ValueError('QL upload memory limit reached. Wait for other uploads to finish.')
            state['body'].extend(data)
            self.buffered_uploads += len(data)
            self._read_body(key)
        except Exception as exc:
            self._finish(key, error=exc)

    def _submit(self, key):
        state = self.pending.get(key)
        if state is None or self.closed:
            return
        body = bytes(state['body'])
        future = self.executor.submit(self.transport.request, state['uri'],
                                      state['method'], state['headers'], body,
                                      deadline=state['deadline'])
        state['future'] = future
        future.add_done_callback(lambda finished: self.GLib.idle_add(self._completed, key, finished))

    def _completed(self, key, future):
        if key not in self.pending:
            return False
        try:
            self._finish(key, response=future.result())
        except Exception as exc:
            self._finish(key, error=exc)
        return False

    def _timed_out(self, key):
        state = self.pending.get(key)
        if state is not None:
            state['timer'] = 0
            if state['future'] is not None:
                state['future'].cancel()
            self._finish(key, error=TimeoutError('QL request timed out. A submitted action may have '
                                                'completed; it was not retried.'))
        return False

    def _finish(self, key, response=None, error=None):
        state = self.pending.pop(key, None)
        if state is None:
            return
        if state['timer']:
            self.GLib.source_remove(state['timer'])
        state['cancellable'].cancel()
        self.buffered_uploads -= len(state['body'])
        state['body'].clear()
        request = state['request']
        if error is not None:
            if state['future'] is not None:
                state['future'].cancel()
            self._error(request, error)
            return
        try:
            headers = browser_response_headers(response.headers)
            # The QCS client has already verified every body byte. No partial
            # plaintext reaches WebKit before its response digest and FIN pass.
            stream = self.Gio.MemoryInputStream.new_from_bytes(self.GLib.Bytes.new(response.body))
            native = self.WebKit.URISchemeResponse.new(stream, len(response.body))
            try:
                reason = HTTPStatus(response.status).phrase
            except ValueError:
                reason = 'QL response'
            native.set_status(response.status, reason)
            native.set_content_type(dict(headers).get('content-type', 'application/octet-stream'))
            fields = self.Soup.MessageHeaders.new(self.Soup.MessageHeadersType.RESPONSE)
            for name, value in headers:
                fields.append(name, value)
            native.set_http_headers(fields)
            self._record_response_metadata(state, response.status, headers)
            request.finish_with_response(native)
        except Exception as exc:
            self._error(request, exc)

    def close(self):
        if self.closed:
            return
        self.closed = True
        self.navigation_epochs.clear()
        for key in tuple(self.pending):
            state = self.pending[key]
            if state['future'] is not None:
                state['future'].cancel()
            self._finish(key, error=RuntimeError('QL browsing has shut down.'))
        self.transport.close()
        self.executor.shutdown(wait=False, cancel_futures=True)
