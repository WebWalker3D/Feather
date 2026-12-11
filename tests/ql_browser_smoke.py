"""Opt-in real WebKit + pinned QCS browser test, outside the unit-test count.

From the repository, as a normal Fedora desktop user with QCS installed in an
isolated runtime using requirements-ql.txt:

    FEATHER_QL_PYTHON=/absolute/ql-runtime/bin/python \
      /usr/bin/python3 -m unittest discover -s tests -p ql_browser_smoke.py -v

This starts its own loopback QCS site, creates disposable pinned identities and
uses a private browser window. It never changes the normal Feather profile or
disables WebKit sandboxing. A desktop or an independently configured Xvfb session
is required. The native renderer must actually run for this test to pass.
"""
from __future__ import annotations

import gc
import json
import os
from pathlib import Path
import selectors
import socket
import subprocess
import tempfile
import time
import unittest
from urllib.parse import parse_qs


HTML = '''<!doctype html><meta charset="utf-8"><title>QL assets starting</title>
<link rel="stylesheet" href="style.css">
<p id="probe">Quantum Leap browser fixture</p>
<img id="pixel" src="pixel.svg" alt="test pixel">
<script src="app.js" defer></script>
'''
SCRIPT = '''window.qlSmoke = {script: true, done: false};
(async () => {
    const response = await fetch('api.json', {cache: 'no-store'});
    if (!response.ok) throw new Error('API status ' + response.status);
    window.qlSmoke.payload = (await response.json()).message;
    window.qlSmoke.done = true;
    document.title = 'QL assets ready';
})().catch(error => {
    window.qlSmoke.error = String(error);
    document.title = 'QL assets failed';
});
'''


class QLBrowserSmoke(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if os.geteuid() == 0:
            raise RuntimeError('Run the QL browser smoke test as a normal desktop user, not root.')
        if os.environ.get('WEBKIT_DISABLE_SANDBOX_THIS_IS_DANGEROUS', '').lower() not in ('', '0', 'false'):
            raise RuntimeError('Remove the WebKit sandbox-disable environment setting before running this test.')
        runtime = os.environ.get('FEATHER_QL_PYTHON')
        if not runtime:
            raise unittest.SkipTest('Set FEATHER_QL_PYTHON to an absolute Python executable with QCS installed.')
        cls.runtime = Path(runtime)
        if not cls.runtime.is_absolute() or not cls.runtime.is_file() or not os.access(cls.runtime, os.X_OK):
            raise RuntimeError('FEATHER_QL_PYTHON must name an absolute executable Python path.')
        if not (os.environ.get('DISPLAY') or os.environ.get('WAYLAND_DISPLAY')):
            raise unittest.SkipTest('The native QL browser test requires a desktop display or an Xvfb session.')
        import gi
        gi.require_version('Gtk', '4.0')
        gi.require_version('Adw', '1')
        gi.require_version('WebKit', '6.0')
        from gi.repository import Adw, Gio, GLib
        cls.GLib = GLib
        Adw.init()
        cls.app = Adw.Application(application_id='org.feather.Browser.QLSmoke',
                                  flags=Gio.ApplicationFlags.NON_UNIQUE)
        cls.app.register(None)

    def setUp(self):
        # Register cleanup immediately: failed setup must not leave a server,
        # worker, GUI window or private identity behind.
        self.tmp = tempfile.TemporaryDirectory(prefix='feather-ql-browser-')
        self.root = Path(self.tmp.name)
        self.server = self.engine = self.win = self.store = self.server_log = None
        self.addCleanup(self.cleanup)
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as reservation:
            reservation.bind(('127.0.0.1', 0))
            port = reservation.getsockname()[1]
        self.site_root = self.root/'qcs-site'
        initialized = subprocess.run(
            [str(self.runtime), '-I', '-m', 'qcs', 'init', '--directory', str(self.site_root),
             '--authority', 'demo.ql:443', '--port', str(port)],
            capture_output=True, text=True, timeout=30, check=False)
        self.assertEqual(initialized.returncode, 0, initialized.stderr)
        self.write_fixture()
        self.registry = self.root/'ql.json'
        self.registry.write_text(json.dumps({
            'python': str(self.runtime),
            'sites': {'demo.ql:443': {'config': str(self.site_root/'client.toml'),
                                      'host': '127.0.0.1'}},
        }), encoding='utf-8')
        self.registry.chmod(0o600)
        self.server_log = (self.root/'qcs-server.log').open('w+b')
        self.server = subprocess.Popen(
            [str(self.runtime), '-I', '-u', '-m', 'qcs', 'serve',
             '--config', str(self.site_root/'server.toml')],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=self.server_log)
        with selectors.DefaultSelector() as ready:
            ready.register(self.server.stdout, selectors.EVENT_READ)
            self.assertTrue(ready.select(15), 'QCS did not report listener readiness within 15 seconds.')
            line = self.server.stdout.readline(65537)
        self.assertLessEqual(len(line), 65536, 'QCS returned an oversized startup record.')
        self.assertTrue(line, 'QCS exited before opening its UDP listener; inspect startup dependencies.')
        started = json.loads(line)
        self.assertEqual(started['listening'][:2], ['127.0.0.1', port])
        self.assertEqual(started['crypto_suite'], 2)

        from feather.core import Settings
        from feather.engine import Engine
        from feather.store import Store
        from feather.window import BrowserWindow
        self.settings = Settings(max_live_tabs=1)
        self.store = Store(None)
        self.engine = Engine(self.root/'profile', self.root/'cache', self.settings,
                             private=True, ql_config=self.registry)
        self.win = BrowserWindow(self.app, self.engine, self.store, self.settings,
                                 self.root/'settings.json', private=True)
        self.win.present()

    def write_fixture(self):
        site = self.site_root/'site'
        for directory in (site, site/'docs'):
            directory.mkdir(exist_ok=True)
            (directory/'index.html').write_text(HTML, encoding='utf-8')
            (directory/'app.js').write_text(SCRIPT, encoding='utf-8')
            (directory/'style.css').write_text('#probe { color: rgb(12, 34, 56); }\n', encoding='utf-8')
            (directory/'api.json').write_text('{"message":"verified QL payload"}\n', encoding='utf-8')
            (directory/'pixel.svg').write_text(
                '<svg xmlns="http://www.w3.org/2000/svg" width="3" height="2">'
                '<rect width="3" height="2" fill="#123456"/></svg>\n', encoding='utf-8')
        (site/'form.html').write_text(
            '<!doctype html><meta charset="utf-8"><title>QL form</title>'
            '<form id="submit" action="/cgi/echo.cgi" method="post">'
            '<input name="message" value="Feather &amp; Quantum">'
            '<button type="submit">Send</button></form>\n', encoding='utf-8')
        (site/'redirect-form.html').write_text(
            '<!doctype html><meta charset="utf-8"><title>QL redirect form</title>'
            '<form id="submit" action="/cgi/redirect.cgi" method="post">'
            '<input name="message" value="Submit once">'
            '<button type="submit">Send</button></form>\n', encoding='utf-8')
        (site/'cgi').mkdir()
        self.post_log = self.root/'received-posts.jsonl'
        cgi = site/'cgi/echo.cgi'
        cgi.write_text(
            '#!/usr/bin/python3\n'
            'import html, json, os, sys\n'
            'body = sys.stdin.buffer.read(int(os.environ["CONTENT_LENGTH"])).decode("ascii")\n'
            f'with open({str(self.post_log)!r}, "a", encoding="utf-8") as log:\n'
            '    log.write(json.dumps({"method": os.environ["REQUEST_METHOD"], "body": body}) + "\\n")\n'
            'print("Content-Type: text/html; charset=utf-8\\r\\n\\r\\n", end="")\n'
            'print("<!doctype html><title>QL POST received</title><pre id=received>" + html.escape(body) + "</pre>")\n',
            encoding='utf-8')
        cgi.chmod(0o700)
        self.redirect_log = self.root/'received-redirect-posts.jsonl'
        redirect = site/'cgi/redirect.cgi'
        redirect.write_text(
            '#!/usr/bin/python3\n'
            'import json, os, sys\n'
            'body = sys.stdin.buffer.read(int(os.environ["CONTENT_LENGTH"])).decode("ascii")\n'
            f'with open({str(self.redirect_log)!r}, "a", encoding="utf-8") as log:\n'
            '    log.write(json.dumps({"method": os.environ["REQUEST_METHOD"], "body": body}) + "\\n")\n'
            'print("Status: 307 Temporary Redirect\\r\\nLocation: /cgi/echo.cgi\\r\\n'
            'Content-Type: text/plain\\r\\n\\r\\nSubmit once", end="")\n', encoding='utf-8')
        redirect.chmod(0o700)
        server_config = self.site_root/'server.toml'
        existing = server_config.read_text(encoding='utf-8')
        with server_config.open('a', encoding='utf-8') as configuration:
            if '[handlers]' not in existing:
                configuration.write('\n[handlers]\n')
            configuration.write('cgi_dir = "/cgi"\n')

    def cleanup(self):
        try:
            if self.win is not None:
                self.win.shutdown()
                self.win.destroy()
        finally:
            try:
                if self.engine is not None:
                    self.engine.close()
            finally:
                if self.store is not None:
                    self.store.close()
                if self.server is not None:
                    if self.server.poll() is None:
                        self.server.terminate()
                        try:
                            self.server.wait(timeout=5)
                        except subprocess.TimeoutExpired:
                            self.server.kill()
                            self.server.wait(timeout=5)
                    if self.server.stdout:
                        self.server.stdout.close()
                if self.server_log is not None:
                    self.server_log.close()
                self.win = self.engine = self.store = None
                gc.collect()
                self.tmp.cleanup()

    def spin_until(self, predicate, timeout=45):
        deadline = time.monotonic() + timeout
        context = self.GLib.MainContext.default()
        while time.monotonic() < deadline:
            for _ in range(100):
                if not context.pending():
                    break
                context.iteration(False)
            if predicate():
                return
            if self.server.poll() is not None:
                self.fail('The QCS fixture exited while the browser was loading.')
            time.sleep(.01)
        self.fail('Native WebKit/QL browser condition timed out; rendering has not been verified.')

    def js(self, tab, script):
        results, errors = [], []
        def done(view, task):
            try:
                results.append(view.evaluate_javascript_finish(task).to_string())
            except Exception as exc:
                errors.append(exc)
        self.assertIsNotNone(tab.view, 'The page has no live WebKit view.')
        tab.view.evaluate_javascript(script, -1, None, None, None, done)
        self.spin_until(lambda: results or errors, timeout=10)
        if errors:
            raise errors[0]
        return results[0]

    def loaded(self, tab, title, uri=None):
        def snapshot():
            view = tab.view
            return {
                'tab_uri': tab.uri, 'failed': tab.failed,
                'view_uri': view.get_uri() if view else None,
                'view_title': view.get_title() if view else None,
                'view_loading': view.is_loading() if view else None,
                'generation': tab.navigation_generation,
                'redirect_count': tab.ql_redirect_count,
                'pending_redirect': tab.ql_pending_redirect,
                'ql_verified': tab.ql_verified,
            }
        events = []
        def record(name):
            def observed(_view, *args):
                events.append({'event': name, **snapshot()})
                del events[:-24]
            return observed
        view = tab.view
        signals = ([view.connect(name, record(name)) for name in
                    ('load-changed', 'notify::uri', 'notify::title', 'notify::is-loading')]
                   if view else [])
        try:
            self.spin_until(lambda: tab.failed or (tab.view is not None
                             and not tab.view.is_loading() and tab.view.get_title() in
                             (title, 'QL assets failed') and (uri is None or tab.view.get_uri() == uri)))
        except self.failureException as exc:
            self.fail(f'{exc}\nQL navigation diagnostics: ' + json.dumps({
                'expected_uri': uri, 'expected_title': title,
                'actual': snapshot(), 'recent_events': events,
            }, sort_keys=True))
        finally:
            for signal in signals:
                view.disconnect(signal)
        status = tab.container.get_first_child()
        detail = status.get_description() if hasattr(status, 'get_description') else ''
        self.assertFalse(tab.failed,
                         f'The QL navigation failed at {tab.uri!r}: {detail}')
        self.assertEqual(tab.view.get_title(), title)
        self.assertTrue(tab.ql_verified)
        self.assertFalse(tab.tls_verified, 'A QL page must not be labelled as TLS.')

    def assert_assets(self, tab):
        data = json.loads(self.js(tab, '''JSON.stringify({
            script: window.qlSmoke.script,
            done: window.qlSmoke.done,
            payload: window.qlSmoke.payload,
            color: getComputedStyle(document.querySelector('#probe')).color,
            image: document.querySelector('#pixel').complete,
            width: document.querySelector('#pixel').naturalWidth,
            height: document.querySelector('#pixel').naturalHeight,
            protocol: location.protocol
        })'''))
        self.assertEqual(data, {'script': True, 'done': True, 'payload': 'verified QL payload',
                               'color': 'rgb(12, 34, 56)', 'image': True, 'width': 3,
                               'height': 2, 'protocol': 'ql:'})

    def test_real_ql_assets_redirect_and_form_submission(self):
        tab = self.win.new_tab('ql://demo.ql/')
        self.loaded(tab, 'QL assets ready', 'ql://demo.ql/')
        self.assert_assets(tab)
        self.assertEqual(tab.uri, 'ql://demo.ql/')
        self.assertEqual(tab.view.get_uri(), 'ql://demo.ql/')
        self.assertIn('ql://demo.ql/', {row['uri'] for row in self.store.history()})

        # QCS sends a real 308. BrowserTab must follow it and use the destination
        # directory as the base for every relative asset and fetch request.
        tab.navigate('ql://demo.ql/docs?from=browser')
        self.loaded(tab, 'QL assets ready', 'ql://demo.ql/docs/?from=browser')
        self.assertEqual(tab.uri, 'ql://demo.ql/docs/?from=browser')
        self.assertEqual(tab.view.get_uri(), 'ql://demo.ql/docs/?from=browser')
        self.assert_assets(tab)
        self.assertIn('ql://demo.ql/docs/?from=browser',
                      {row['uri'] for row in self.store.history()})

        tab.navigate('ql://demo.ql/form.html')
        self.loaded(tab, 'QL form')
        self.js(tab, "setTimeout(() => document.querySelector('#submit').requestSubmit(), 0); 'queued'")
        self.loaded(tab, 'QL POST received')
        self.assertEqual(tab.uri, 'ql://demo.ql/cgi/echo.cgi')
        delivered = self.js(tab, "document.querySelector('#received').textContent")
        self.assertEqual(parse_qs(delivered), {'message': ['Feather & Quantum']})
        posts = [json.loads(line) for line in self.post_log.read_text(encoding='utf-8').splitlines()]
        self.assertEqual(posts, [{'method': 'POST', 'body': delivered}])
        self.assertTrue(tab.dirty, 'A submitted QL form must retain the edited-tab protection.')

        # URIRequest.get_http_method() is None for custom schemes. A real POST
        # followed by 307 must use the scheme callback's method and stop before
        # any second action, rather than accidentally becoming a fresh GET.
        tab.navigate('ql://demo.ql/redirect-form.html')
        self.loaded(tab, 'QL redirect form')
        self.js(tab, "setTimeout(() => document.querySelector('#submit').requestSubmit(), 0); 'queued'")
        self.spin_until(lambda: tab.failed)
        status = tab.container.get_first_child()
        self.assertIn('resubmitting a request body', status.get_description())
        redirect_posts = [json.loads(line) for line in
                          self.redirect_log.read_text(encoding='utf-8').splitlines()]
        self.assertEqual(redirect_posts, [{'method': 'POST', 'body': 'message=Submit+once'}])
        self.assertEqual(self.post_log.read_text(encoding='utf-8').splitlines(),
                         [json.dumps(posts[0])], 'The redirect destination received another request.')
        self.assertFalse((self.root/'profile/browser.sqlite3').exists())


if __name__ == '__main__':
    unittest.main(verbosity=2)
