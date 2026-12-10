"""Opt-in REAL GTK/WebKit checks, not part of the toolkit-independent test count.
Run as a normal desktop user: ./run --gui-test
Uses only an ephemeral profile and a loopback HTTP fixture. Never bypasses sandboxing.
"""
import gc
import ctypes
import json
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import gi
gi.require_version('Gtk', '4.0')
gi.require_version('Adw', '1')
gi.require_version('WebKit', '6.0')
from gi.repository import Adw, GLib, Gdk, WebKit
from feather.core import Settings
from feather.store import Store
from feather.engine import Engine, WORLD
from feather.window import BrowserWindow


class Fixture(BaseHTTPRequestHandler):
    def do_GET(self):
        from urllib.parse import urlsplit
        if urlsplit(self.path).path == '/identity':
            self.server.identity_requests.append(self.headers.get('User-Agent'))
            body = b'<script>document.title=navigator.userAgent</script><iframe src="http://frame.example.test/frame"></iframe>'
            self.send_response(200)
            self.send_header('Content-Type', 'text/html')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        body = (b'feather-download-fixture\n' if self.path == '/download' else
                b'<title>Start</title><input id="edit"><script>document.title="JS works"</script>')
        self.send_response(200)
        self.send_header('Content-Type', 'application/octet-stream' if self.path == '/download' else 'text/html')
        self.send_header('Content-Length', str(len(body)))
        if self.path == '/download':
            self.send_header('Content-Disposition', 'attachment; filename="fixture.bin"')
        self.end_headers()
        self.wfile.write(body)
    def log_message(self, *_):
        pass


def spin_until(predicate, timeout=15):
    end = time.monotonic() + timeout
    context = GLib.MainContext.default()
    while time.monotonic() < end:
        # Bound iterations so an animated document cannot starve the timeout.
        for _ in range(100):
            if not context.pending():
                break
            context.iteration(False)
        if predicate():
            return
        time.sleep(.02)
    raise AssertionError('GTK/WebKit condition timed out')


class BrowserSmoke(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        Adw.init()
        cls.app = Adw.Application(application_id='org.feather.Browser.Smoke')
        cls.app.register(None)
        cls.server = ThreadingHTTPServer(('127.0.0.1', 0), Fixture)
        cls.server.daemon_threads = True
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.url = f'http://127.0.0.1:{cls.server.server_port}'

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=3)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.settings = Settings(max_live_tabs=1)
        self.store = Store(None)
        self.engine = Engine(Path(self.tmp.name), Path(self.tmp.name)/'cache', self.settings, private=True)
        self.win = BrowserWindow(self.app, self.engine, self.store, self.settings,
                                 Path(self.tmp.name)/'settings.json', private=True)
        self.win.present()

    def tearDown(self):
        self.win.shutdown()
        self.win.destroy()
        self.store.close()
        self.win = self.engine = None
        gc.collect()
        self.tmp.cleanup()

    def loaded_tab(self):
        tab = self.win.new_tab(self.url)
        spin_until(lambda: tab.view is not None and not tab.view.is_loading() and tab.view.get_title() == 'JS works')
        return tab

    def js(self, tab, script, world=None):
        result = []
        def done(view, task):
            result.append(view.evaluate_javascript_finish(task).to_string())
        tab.view.evaluate_javascript(script, -1, world, None, None, done)
        spin_until(lambda: result)
        return result[0]

    def paste_keys(self, tab):
        # Real X11 key events in an isolated Xvfb display, not a synthetic DOM event.
        if tab.view.get_display().__gtype__.name != 'GdkX11Display':
            self.skipTest('Physical keyboard paste test requires GDK_BACKEND=x11 (use Xvfb).')
        tab.view.grab_focus()
        x11 = ctypes.CDLL('libX11.so.6')
        xtst = ctypes.CDLL('libXtst.so.6')
        x11.XOpenDisplay.restype = ctypes.c_void_p
        display = x11.XOpenDisplay(None)
        self.assertTrue(display)
        x11.XKeysymToKeycode.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
        xtst.XTestFakeKeyEvent.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_int, ctypes.c_ulong]
        x11.XFlush.argtypes = x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
        try:
            ctrl = x11.XKeysymToKeycode(display, 0xffe3)
            v = x11.XKeysymToKeycode(display, ord('v'))
            for key, down in ((ctrl, 1), (v, 1), (v, 0), (ctrl, 0)):
                xtst.XTestFakeKeyEvent(display, key, down, 0)
            x11.XFlush(display)
        finally:
            x11.XCloseDisplay(display)

    def test_ctrl_v_image_delivers_file(self):
        tab = self.loaded_tab()
        self.image_clipboard(tab)
        clipboard = tab.view.get_clipboard()
        self.js(tab, '''
            window.pasted = null; window.pasteCount = 0;
            document.addEventListener('paste', async e => {
                window.pasteCount++; const f = e.clipboardData.files[0];
                window.pasted = {trusted: e.isTrusted, count: e.clipboardData.files.length,
                    types: Array.from(e.clipboardData.types), type: f?.type, size: f?.size,
                    bytes: f ? Array.from(new Uint8Array(await f.arrayBuffer())).slice(0, 8) : []};
                e.preventDefault();
            });
            document.querySelector('#edit').focus();
            'ready';
        ''')
        self.paste_keys(tab)
        spin_until(lambda: self.js(tab, 'JSON.stringify(window.pasted)') != 'null')
        pasted = json.loads(self.js(tab, 'JSON.stringify(window.pasted)'))
        self.assertEqual(pasted['count'], 1, pasted)
        self.assertEqual(self.js(tab, 'String(window.pasteCount)'), '1')
        self.assertTrue(tab.dirty)
        self.assertEqual(pasted['type'], 'image/png')
        self.assertGreater(pasted['size'], 8)
        self.assertEqual(pasted['bytes'], [137, 80, 78, 71, 13, 10, 26, 10])
        clipboard.set_content(None)

    def image_clipboard(self, tab):
        texture = Gdk.MemoryTexture.new(2, 2, Gdk.MemoryFormat.R8G8B8A8,
                                       GLib.Bytes.new(bytes([255, 0, 0, 255] * 4)), 8)
        tab.view.get_clipboard().set_content(Gdk.ContentProvider.new_for_bytes(
            'image/png', texture.save_to_png_bytes()))

    def test_ctrl_v_text_stays_native(self):
        tab = self.loaded_tab()
        tab.view.get_clipboard().set_content(Gdk.ContentProvider.new_for_value('plain text paste'))
        self.js(tab, "document.querySelector('#edit').focus(); 'ready'")
        self.paste_keys(tab)
        spin_until(lambda: self.js(tab, "document.querySelector('#edit').value") == 'plain text paste')
        self.assertTrue(tab.dirty)
        tab.view.get_clipboard().set_content(None)

    def test_ctrl_v_image_in_rich_editor(self):
        tab = self.loaded_tab()
        self.image_clipboard(tab)
        self.js(tab, "document.body.innerHTML = '<div id=rich contenteditable=true></div>'; document.querySelector('#rich').focus(); 'ready'")
        self.paste_keys(tab)
        spin_until(lambda: self.js(tab, "String(!!document.querySelector('#rich img'))") == 'true')
        self.assertTrue(self.js(tab, "document.querySelector('#rich img').src").startswith('data:image/png;base64,'))
        self.assertTrue(tab.dirty)
        tab.view.get_clipboard().set_content(None)

    def test_synthetic_empty_paste_cannot_read_clipboard(self):
        tab = self.loaded_tab()
        self.image_clipboard(tab)
        self.js(tab, '''
            window.pasteCount = 0; window.files = 0;
            document.addEventListener('paste', e => {
                window.pasteCount++; window.files += e.clipboardData.files.length;
            });
            document.querySelector('#edit').dispatchEvent(new ClipboardEvent('paste', {
                clipboardData: new DataTransfer(), bubbles: true
            })); 'ready';
        ''')
        # Flush any incorrectly scheduled async read without a keyboard gesture.
        self.js(tab, "'flush'")
        self.assertEqual(self.js(tab, 'String(window.pasteCount)'), '1')
        self.assertEqual(self.js(tab, 'String(window.files)'), '0')
        self.assertFalse(tab.dirty)
        tab.view.get_clipboard().set_content(None)

    def test_ctrl_v_image_in_frame(self):
        tab = self.loaded_tab()
        self.image_clipboard(tab)
        self.js(tab, '''
            document.body.innerHTML = '<iframe src="/"></iframe>';
            'ready';
        ''')
        spin_until(lambda: self.js(tab, "String(!!document.querySelector('iframe').contentDocument?.querySelector('#edit'))") == 'true')
        self.js(tab, '''
            const frame = document.querySelector('iframe').contentWindow;
            window.frameFiles = null;
            frame.document.addEventListener('paste', e => {
                window.frameFiles = Array.from(e.clipboardData.files).map(f => f.type);
                e.preventDefault();
            });
            frame.document.querySelector('#edit').focus(); 'ready';
        ''')
        self.paste_keys(tab)
        spin_until(lambda: self.js(tab, 'JSON.stringify(window.frameFiles)') != 'null')
        self.assertEqual(self.js(tab, 'JSON.stringify(window.frameFiles)'), '["image/png"]')
        self.assertTrue(tab.dirty)
        tab.view.get_clipboard().set_content(None)

    def test_image_paste_cancelled_after_focus_leaves_and_returns(self):
        tab = self.loaded_tab()
        self.image_clipboard(tab)
        self.js(tab, '''
            const read = navigator.clipboard.read.bind(navigator.clipboard);
            navigator.clipboard.read = async () => {
                const items = await read();
                window.readWaiting = true;
                await new Promise(resolve => { window.releaseRead = resolve; });
                return items;
            }; 'ready';
        ''', WORLD)
        self.js(tab, '''
            window.pasteCount = 0;
            document.addEventListener('paste', e => { window.pasteCount++; });
            document.querySelector('#edit').focus(); 'ready';
        ''')
        self.paste_keys(tab)
        spin_until(lambda: self.js(tab, 'String(window.readWaiting)', WORLD) == 'true')
        self.js(tab, '''
            const input = document.querySelector('#edit');
            input.blur(); input.focus(); 'ready';
        ''')
        self.js(tab, "window.releaseRead(); 'ready';", WORLD)
        self.js(tab, "'flush'")
        self.assertEqual(self.js(tab, 'String(window.pasteCount)'), '0')
        self.assertFalse(tab.dirty)
        tab.view.get_clipboard().set_content(None)

    def test_native_home_has_no_webview(self):
        tab = self.win.new_tab()
        self.assertIsNone(tab.view)
        self.assertEqual(self.win.live_count(), 0)

    def test_cold_background_tab(self):
        self.win.new_tab()
        tab = self.win.new_tab(self.url, select=False)
        self.assertIsNone(tab.view)

    def test_real_webkit_javascript(self):
        tab = self.loaded_tab()
        self.assertEqual(tab.view.get_title(), 'JS works')

    def test_inline_frame_loads_without_navigation_warning(self):
        tab = self.loaded_tab()
        notices = []
        self.win.notify_user = notices.append
        self.js(tab, '''
            const frame = document.createElement('iframe');
            frame.srcdoc = '<p id="inline">inline frame loaded</p><script>parent.document.title="Inline ready";<\/script>';
            document.body.appendChild(frame); 'ready';
        ''')
        spin_until(lambda: notices or tab.view.get_title() == 'Inline ready')
        self.assertEqual(notices, [])
        self.assertEqual(self.js(tab, "document.querySelector('iframe').contentDocument.querySelector('#inline').textContent"),
                         'inline frame loaded')

    def test_sleep_destroys_and_recreates_view(self):
        tab = self.loaded_tab()
        self.win.new_tab()
        self.assertTrue(tab.sleep())
        self.assertIsNone(tab.view)
        self.win.tab_view.set_selected_page(tab.page)
        spin_until(lambda: tab.view is not None and tab.view.get_title() == 'JS works')

    def test_dirty_tab_is_protected(self):
        tab = self.loaded_tab()
        tab.dirty = True
        self.win.new_tab()
        self.win.sleep_background()
        self.assertIsNotNone(tab.view)

    def test_idle_time_starts_when_tab_becomes_background(self):
        tab = self.loaded_tab()
        tab.last_used = 0
        before = time.monotonic()
        self.win.new_tab()
        self.assertGreaterEqual(tab.last_used, before)

    def test_address_completion_bounded_literal_and_clear(self):
        self.win.new_tab()
        self.win.focus_address()
        for i in range(12):
            self.store.visit(self.url + f'/remember/{i}', 'Remembered page')
        self.win.address.set_text('remember')
        completion = self.win.address.get_completion()
        self.assertIsNotNone(completion)
        rows = list(completion.get_model())
        self.assertEqual(len(rows), 8)
        self.assertEqual(rows[0][0], self.url + '/remember/11')
        self.assertEqual(self.win.address.get_text(), 'remember')
        self.win.address.set_text('%')
        self.assertEqual(len(completion.get_model()), 0)
        self.store.clear_history()
        self.win.address.set_text('remember')
        self.assertEqual(len(completion.get_model()), 0)

    def test_kairo_rejects_changed_element_and_never_summarizes_field_values(self):
        from feather.kairo_browser import BrowserAdapter
        tab=self.loaded_tab()
        self.js(tab, "document.body.innerHTML='<textarea>private textarea value</textarea><div contenteditable=true>private editor value</div><a href=/first>Original link</a>'")
        approvals=[]
        adapter=BrowserAdapter(self.win,lambda detail,respond:approvals.append((detail,respond)))
        captures=[];adapter.capture(captures.append,include_image=False)
        spin_until(lambda:captures)
        self.assertNotIn('private textarea value',json.dumps(captures[0]))
        self.assertNotIn('private editor value',json.dumps(captures[0]))
        element=next(e for e in captures[0]['elements'] if e['role']=='a')
        results=[]
        adapter.dispatch({'operation':'click','element':element['id'],'generation':captures[0]['generation']},results.append,default_tab=tab.key,valid=lambda:True)
        spin_until(lambda:approvals)
        self.assertEqual(approvals[0][0]['target']['name'],'Original link')
        self.js(tab, "document.querySelector('a').href='/changed'")
        approvals[0][1](True)
        spin_until(lambda:results)
        self.assertIn('Stale',results[0]['error'])
        self.assertEqual(tab.uri,self.url + "/")

    def test_kairo_normal_panel_adds_no_webview(self):
        tab=self.loaded_tab()
        self.win.private=False
        self.win.toggle_kairo()
        self.assertIs(self.win.current_tab(),tab)
        self.assertIsNotNone(self.win.kairo_panel)
        spin_until(lambda:'not been enrolled' in self.win.kairo_panel.status.get_text())
        self.assertEqual(len([t for t in self.win.ordered_tabs() if t.view]),1)
        self.win.toggle_kairo()
        self.assertFalse(self.win.kairo_panel.get_visible())

    def test_kairo_panel_is_lazy_and_private_context_is_disabled(self):
        tab = self.loaded_tab()
        self.assertIsNone(self.win.kairo_panel)
        self.win.toggle_kairo()
        self.assertIs(self.win.current_tab(), tab)
        self.assertIsNone(self.win.kairo_panel)
        self.assertEqual(len(self.win.ordered_tabs()), 1)

    def test_kairo_reconnect_preserves_unsent_question_without_submitting(self):
        from feather.kairo_client import Client
        self.win.new_tab();self.win.private=False;self.win.toggle_kairo()
        panel=self.win.kairo_panel
        spin_until(lambda:not panel.busy)
        bodies=[]
        def api(path,body=None):
            bodies.append(body);return []
        panel.client=Client({'base_url':'https://connect.kairo.icu','token':'fixture','session_id':'s','workspace_id':'w'},Path(self.tmp.name)/'state',api=api)
        panel.client.prepare('My original question','a'*43,key='original-key')
        panel.reconcile()
        spin_until(lambda:not panel.busy)
        self.assertEqual(panel.entry.get_text(),'My original question')
        self.assertFalse(panel.entry.get_editable())
        self.assertTrue(panel.send_button.get_sensitive())
        self.assertEqual(panel.client.state['pending']['key'],'original-key')
        self.assertEqual(bodies,[None])
        panel.client.lookup_pending=lambda:{'id':'original-job'}
        monitored=[];panel.monitor=monitored.append
        panel.reconcile()
        spin_until(lambda:bool(monitored))
        self.assertEqual(monitored,['original-job'])
        self.assertTrue(panel.entry.get_editable())
        self.assertEqual(panel.entry.get_text(),'')
        self.assertFalse(panel.resend_pending)
        panel.client.finish('original-job')
        panel.event({'type':'JobSettled','status':'cancelled'},'original-job')
        self.assertTrue(panel.entry.get_editable())
        self.assertFalse(panel.resend_pending)
        self.assertFalse(panel.busy)

    def test_kairo_scroll_follows_reply_but_preserves_reading_position_and_clear(self):
        self.win.new_tab();self.win.private=False;self.win.toggle_kairo()
        panel=self.win.kairo_panel
        spin_until(lambda:not panel.busy)
        panel.lines=['Kairo: '+('A readable line.\n'*300)]
        panel.render(follow=True)
        adj=panel.scroll.get_vadjustment()
        spin_until(lambda:adj.get_upper()>adj.get_page_size()+100)
        spin_until(lambda:abs(adj.get_value()-(adj.get_upper()-adj.get_page_size()))<3)
        adj.set_value(100)
        panel.provisional='A new response.\n'*80;panel.render()
        spin_until(lambda:abs(adj.get_value()-100)<3)
        self.assertLess(adj.get_value(),adj.get_upper()-adj.get_page_size()-100)
        from feather.kairo_client import Client
        panel.client=Client({'base_url':'https://connect.kairo.icu','token':'fixture','session_id':'s','workspace_id':'w'},Path(self.tmp.name)/'clear-state',api=lambda *_:[])
        panel.client.prepare('Preserve this draft','a'*43,key='saved-draft')
        panel.client.state['hidden_jobs']=['z-old-'+str(i) for i in range(200)]
        panel.visible_jobs={'completed-job'}
        panel.clear_conversation()
        saved=json.loads(panel.client.path.read_text())
        self.assertEqual(saved['hidden_jobs'][-1],'completed-job')
        self.assertEqual(len(saved['hidden_jobs']),200)
        self.assertEqual(saved['pending']['key'],'saved-draft')
        buf=panel.transcript.get_buffer()
        self.assertEqual(buf.get_text(buf.get_start_iter(),buf.get_end_iter(),True),'')
        self.assertEqual(panel.lines,[])
        self.assertEqual(panel.provisional,'')

    def test_kairo_blank_tab_keeps_chat_context_without_creating_webview(self):
        from feather.kairo_browser import BrowserAdapter
        tab=self.win.new_tab()
        captures=[]
        BrowserAdapter(self.win).capture(captures.append,include_image=False)
        spin_until(lambda:captures)
        self.assertNotIn('error',captures[0])
        self.assertEqual(captures[0]['status'],'unavailable')
        self.assertEqual(captures[0]['text'],'')
        self.assertEqual(captures[0]['tab_id'],tab.key)
        self.assertIsNone(tab.view)

    def test_kairo_can_inspect_and_navigate_native_blank_tab_with_approval(self):
        from feather.kairo_browser import BrowserAdapter
        tab=self.win.new_tab();approvals=[]
        def approve(args,done):approvals.append(args);done(True)
        adapter=BrowserAdapter(self.win,approve)
        observations=[]
        adapter.dispatch({'operation':'inspect'},observations.append,default_tab=tab.key,valid=lambda:True)
        spin_until(lambda:observations)
        self.assertEqual(observations[0]['status'],'unavailable')
        self.assertTrue(observations[0]['generation'])
        self.assertIsNone(tab.view)
        results=[]
        from feather.kairo_bridge import Bridge
        bridge=Bridge(adapter,'x'*43,schedule=GLib.idle_add)
        token=bridge.grants.create('s','r',tab.key,observations[0])
        # Replay the exact missing-generation argument shape from the user's failed job.
        request={'token':token,'session':'s','request':'r','job':'j','call':'navigate',
                 'arguments':{'operation':'navigate','url':self.url+'/next'}}
        thread=threading.Thread(target=lambda:results.append(bridge.request(request)))
        thread.start()
        try:spin_until(lambda:results)
        finally:bridge.close();thread.join(timeout=2)
        self.assertEqual(results[0]['status'],'performed')
        self.assertEqual(len(approvals),1)
        spin_until(lambda:tab.view is not None and not tab.view.is_loading())
        self.assertEqual(tab.uri,self.url+'/next')

    def test_kairo_native_blank_identity_rechecked_after_approval(self):
        from feather.kairo_browser import BrowserAdapter
        tab=self.win.new_tab();approvals=[]
        adapter=BrowserAdapter(self.win,lambda args,done:approvals.append(done))
        observations=[];adapter.capture(observations.append,include_image=False)
        spin_until(lambda:observations)
        results=[]
        adapter.dispatch({'operation':'navigate','generation':observations[0].get('generation'),'url':self.url+'/unwanted'},results.append,default_tab=tab.key,valid=lambda:True)
        spin_until(lambda:approvals or results)
        self.assertEqual(len(approvals),1)
        tab.navigate('about:blank')
        approvals[0](True)
        spin_until(lambda:results)
        self.assertIn('Stale',results[0]['error'])
        self.assertIsNone(tab.view)

    def test_kairo_context_excludes_fields_and_rejects_stale_actions(self):
        from feather.kairo_browser import BrowserAdapter
        tab = self.loaded_tab()
        self.js(tab, "document.body.innerHTML='<h1>Fixture heading</h1><p>Fixture violet otter</p><input value=secret><button id=go>Choose</button><script>badsecret</script>'")
        adapter = BrowserAdapter(self.win)
        captured = []
        adapter.capture(captured.append, include_image=True)
        spin_until(lambda: captured)
        context = captured[0]
        self.assertIn('Fixture violet otter', context['text'])
        self.assertEqual(context['headings'],[{'level':1,'text':'Fixture heading'}])
        self.assertNotIn('secret', context['text'])
        self.assertIn('omitted', context['image_status'])
        self.assertEqual(context['tab_id'], tab.key)
        old_generation = context['generation']
        tab.navigate(self.url + '/next')
        spin_until(lambda: not tab.view.is_loading())
        results = []
        adapter.dispatch({'operation':'scroll','tab_id':tab.key,'generation':old_generation,'amount':100}, results.append, default_tab=tab.key, valid=lambda: True)
        spin_until(lambda: results)
        self.assertIn('stale', results[0]['error'].lower())

    def test_kairo_viewport_and_tab_context(self):
        from feather.kairo_browser import BrowserAdapter
        tab = self.loaded_tab()
        self.js(tab, "document.body.innerHTML='<p>Visual fixture</p><canvas width=200 height=100></canvas>';let c=document.querySelector('canvas').getContext('2d');c.fillStyle='red';c.fillRect(0,0,200,100)")
        captured = []
        BrowserAdapter(self.win).capture(captured.append, include_image=True)
        spin_until(lambda: captured)
        self.assertEqual(captured[0]['image_status'], 'included', captured[0].get('debug'))
        self.assertTrue(captured[0]['image_base64'].startswith('iVBOR'))
        self.assertEqual(captured[0]['tabs'][0]['id'], tab.key)

    def test_address_completion_selection_navigates(self):
        tab = self.loaded_tab()
        self.store.visit(self.url + '/remember', 'Remembered')
        self.win.focus_address()
        self.win.address.set_text('remember')
        completion = self.win.address.get_completion()
        self.assertIsNotNone(completion)
        model = completion.get_model()
        completion.emit('match-selected', model, model.get_iter_first())
        spin_until(lambda: tab.uri == self.url + '/remember' and not tab.view.is_loading())
        self.assertEqual(tab.view.get_uri(), self.url + '/remember')

    def test_address_completion_keyboard(self):
        tab = self.loaded_tab()
        if tab.view.get_display().__gtype__.name != 'GdkX11Display':
            self.skipTest('Real keyboard test requires Xvfb/X11')
        self.store.visit(self.url + '/remember', 'Remembered')
        self.win.focus_address()
        self.win.address.set_text('remember')
        # GTK's native completion waits briefly before showing its popup.
        ready = []
        GLib.timeout_add(500, lambda: (ready.append(True), False)[1])
        spin_until(lambda: ready)
        x11 = ctypes.CDLL('libX11.so.6')
        xtst = ctypes.CDLL('libXtst.so.6')
        x11.XOpenDisplay.restype = ctypes.c_void_p
        display = x11.XOpenDisplay(None)
        x11.XKeysymToKeycode.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
        xtst.XTestFakeKeyEvent.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_int, ctypes.c_ulong]
        x11.XFlush.argtypes = x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
        try:
            for symbol in (0xff54, 0xff0d):  # Down, Enter
                key = x11.XKeysymToKeycode(display, symbol)
                xtst.XTestFakeKeyEvent(display, key, 1, 0)
                xtst.XTestFakeKeyEvent(display, key, 0, 0)
            x11.XFlush(display)
            spin_until(lambda: tab.uri == self.url + '/remember' and not tab.view.is_loading())
        finally:
            x11.XCloseDisplay(display)
        self.assertEqual(tab.view.get_uri(), self.url + '/remember')

    def test_address_completion_programmatic_update_is_quiet(self):
        self.win.new_tab()
        self.store.visit(self.url + '/remember', 'Remembered')
        self.win.updating = True
        self.win.address.set_text('remember')
        self.win.updating = False
        completion = self.win.address.get_completion()
        self.assertIsNotNone(completion)
        self.assertEqual(len(completion.get_model()), 0)

    def test_native_identity_matches_http_javascript_across_sites_and_reload(self):
        self.server.identity_requests = []
        self.engine.session.set_proxy_settings(
            WebKit.NetworkProxyMode.CUSTOM,
            WebKit.NetworkProxySettings.new(self.url, []))
        expected = WebKit.Settings.new().get_user_agent()
        tab = self.win.new_tab('http://chatgpt.com/identity')
        for host in ('chatgpt.com', 'example.test', 'chatgpt.com', 'chatgpt.com'):
            before = len(self.server.identity_requests)
            uri = 'http://' + host + '/identity'
            if tab.view.get_uri() == uri:
                tab.view.reload()
            else:
                tab.view.load_uri(uri)
            spin_until(lambda: len(self.server.identity_requests) > before and not tab.view.is_loading())
            self.assertEqual(self.server.identity_requests[-1], expected)
            self.assertEqual(self.js(tab, 'navigator.userAgent'), expected)
            self.assertEqual(tab.view.get_settings().get_user_agent(), expected)

    def test_address_typing_survives_background_ui_updates(self):
        tab = self.loaded_tab()
        self.win.focus_address()
        self.win.address.set_text('unfinished search')
        for _ in range(20):
            tab._changed()
        ready = []
        GLib.idle_add(lambda: (ready.append(True), False)[1])
        spin_until(lambda: ready)
        self.assertEqual(self.win.address.get_text(), 'unfinished search')

    def test_burst_updates_show_latest_selected_tab_state(self):
        first = self.win.new_tab()
        second = self.win.new_tab()
        for i in range(100):
            first.title = f'Background {i}'
            first.update()
        self.win.tab_view.set_selected_page(second.page)
        second.title = 'Latest selected tab'
        second.update()
        spin_until(lambda: self.win.get_title().startswith('Latest selected tab'))
        self.assertEqual(first.page.get_title(), 'Background 99')
        self.assertTrue(self.win.get_title().startswith('Latest selected tab'))

    def test_tls_policy_is_fail(self):
        self.assertEqual(self.engine.session.get_tls_errors_policy(), WebKit.TLSErrorsPolicy.FAIL)

    def test_ephemeral_session(self):
        self.assertTrue(self.engine.session.is_ephemeral())
        self.assertFalse((Path(self.tmp.name)/'web/cookies.sqlite3').exists())

    def test_renderer_crash_shows_recovery_ui(self):
        tab = self.loaded_tab()
        tab.view.terminate_web_process()
        spin_until(lambda: tab.failed)
        self.assertIsNotNone(self.win.get_content())

    def test_download_and_release(self):
        self.win.new_tab()
        destination = Path(self.tmp.name)/'fixture.bin'
        def choose(download, suggested, item):
            item.name = suggested
            item.path = str(destination)
            download.set_destination(str(destination))
            return True
        # Replace only the interactive destination selection in this test.
        self.win.downloads.choose = choose
        self.engine.session.download_uri(self.url + '/download')
        spin_until(lambda: self.win.downloads.items and self.win.downloads.items[-1].done)
        item = self.win.downloads.items[-1]
        self.assertFalse(item.failed)
        self.assertEqual(destination.read_bytes(), b'feather-download-fixture\n')
        spin_until(lambda: item.download is None)


if __name__ == '__main__':
    unittest.main()
