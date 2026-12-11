import os
import tempfile
import unittest
from pathlib import Path

from feather.core import (Settings, TabSnapshot, eviction_candidates, normalize_input,
                          navigation_kind, safe_filename, session_uri, process_tree_usage)


class AddressTests(unittest.TestCase):
    def test_ql_unicode_host_is_normalized_before_webkit(self):
        self.assertEqual(normalize_input('ql://bücher.example/a#part'),
                         'ql://xn--bcher-kva.example/a#part')
        self.assertEqual(normalize_input('ql://bücher.example:443/a'),
                         'ql://xn--bcher-kva.example:443/a')
        self.assertEqual(normalize_input('ql://bücher.example/a?#'),
                         'ql://xn--bcher-kva.example/a?#')

    def test_public_host_https(self):
        self.assertEqual(normalize_input('example.com/a?q=x'), 'https://example.com/a?q=x')

    def test_explicit_scheme(self):
        self.assertEqual(normalize_input('http://example.com'), 'http://example.com')

    def test_ql_address_remains_native(self):
        for uri in ('ql://demo.ql/', 'ql://localhost:49444/dashboard?q=one&q=two#status',
                    'ql://127.0.0.1:443/index.html'):
            with self.subTest(uri=uri):
                self.assertEqual(normalize_input(uri), uri)
                self.assertEqual(navigation_kind(uri, from_web=True), 'web')
                self.assertEqual(session_uri(uri), uri)

    def test_ql_authority_rejects_unsafe_or_unsupported_addresses(self):
        for uri in ('ql:///index.html', 'ql://user:secret@demo.ql/',
                    'ql://demo.ql:0/', 'ql://demo.ql:65536/', 'ql://demo.ql:/',
                    'ql://demo.ql:notaport/', 'ql://de mo.ql/', 'ql://demo%2Eql/',
                    'ql://demo.ql\\evil/', 'ql://[::1]/', 'ql://-bad.ql/',
                    'ql://demo..ql/', 'ql://demo.ql/\x7f'):
            with self.subTest(uri=uri):
                with self.assertRaises(ValueError):
                    normalize_input(uri)
                self.assertEqual(navigation_kind(uri, from_web=True), 'deny')
                self.assertIsNone(session_uri(uri))

    def test_search(self):
        self.assertEqual(normalize_input('red fox & dog'), 'https://duckduckgo.com/?q=red+fox+%26+dog')

    def test_empty(self):
        self.assertEqual(normalize_input('  '), 'about:blank')

    def test_localhost(self):
        self.assertEqual(normalize_input('localhost:8080/a'), 'http://localhost:8080/a')

    def test_private_ipv4(self):
        self.assertEqual(normalize_input('192.168.1.5:8000'), 'http://192.168.1.5:8000')

    def test_public_ipv4(self):
        self.assertEqual(normalize_input('8.8.8.8'), 'https://8.8.8.8')

    def test_ipv6_loopback(self):
        self.assertEqual(normalize_input('[::1]:8080'), 'http://[::1]:8080')

    def test_local_name(self):
        self.assertEqual(normalize_input('printer.local'), 'http://printer.local')

    def test_single_word_search(self):
        self.assertEqual(normalize_input('weather'), 'https://duckduckgo.com/?q=weather')

    def test_forced_search(self):
        self.assertEqual(normalize_input('? example.com'), 'https://duckduckgo.com/?q=example.com')

    def test_local_file(self):
        self.assertEqual(normalize_input('/tmp/test page.html'), 'file:///tmp/test%20page.html')

    def test_disallowed_schemes(self):
        for value in ('javascript:alert(1)', 'data:text/html,hi', 'ftp://example.com', 'about:config'):
            with self.subTest(value=value), self.assertRaises(ValueError):
                normalize_input(value)

    def test_malformed_port(self):
        with self.assertRaises(ValueError):
            normalize_input('https://example.com:99999')

    def test_control_characters(self):
        with self.assertRaises(ValueError):
            normalize_input('https://example.com/\x00')

    def test_no_authority(self):
        with self.assertRaises(ValueError):
            normalize_input('https:///hello')

    def test_credentials_rejected(self):
        with self.assertRaises(ValueError):
            normalize_input('https://alice:secret@example.com')

    def test_scheme_relative(self):
        self.assertEqual(normalize_input('//example.com'), 'https://example.com')

    def test_web_nav_and_external(self):
        self.assertEqual(navigation_kind('https://example.com'), 'web')
        self.assertEqual(navigation_kind('mailto:x@example.com'), 'external')
        self.assertEqual(navigation_kind('javascript:alert(1)'), 'deny')
        self.assertEqual(navigation_kind('file:///etc/passwd', from_web=True), 'deny')
        self.assertEqual(navigation_kind('blob:https://example.com/id', from_web=True), 'web')

    def test_safe_session_uris(self):
        self.assertEqual(session_uri('https://example.com'), 'https://example.com')
        self.assertIsNone(session_uri('data:text/html,test'))
        self.assertIsNone(session_uri('https://user:password@example.com'))
        self.assertIsNone(session_uri('blob:https://example.com/id'))

    def test_filename(self):
        self.assertEqual(safe_filename('../../evil.txt'), 'evil.txt')
        self.assertEqual(safe_filename('..\\a.exe'), 'a.exe')
        self.assertEqual(safe_filename(''), 'download')
        self.assertNotIn('\x00', safe_filename('a\x00b'))
        self.assertNotEqual(safe_filename('.'), '.')


class SettingsTests(unittest.TestCase):
    def test_defaults(self):
        settings = Settings()
        self.assertEqual(settings.max_live_tabs, 3)
        self.assertEqual(settings.idle_seconds, 300)

    def test_bad_settings(self):
        for data in ({'max_live_tabs':0}, {'idle_seconds':3}, {'max_live_tabs':'2'},
                     {'max_live_tabs':True}, {'restore_session':'true'}):
            with self.subTest(data=data), self.assertRaises(ValueError):
                Settings.from_dict(data)

    def test_idle_disabled(self):
        self.assertEqual(Settings.from_dict({'idle_seconds':0}).idle_seconds, 0)

    def test_round_trip(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / 'settings.json'
            s = Settings(max_live_tabs=2, idle_seconds=120)
            s.save(p)
            self.assertEqual(Settings.load(p), s)
            self.assertEqual(p.stat().st_mode & 0o777, 0o600)

    def test_missing_file_default(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(Settings.load(Path(d) / 'missing'), Settings())

    def test_corrupt_not_silently_overwritten(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / 'settings.json'
            p.write_text('{bad')
            with self.assertRaises(ValueError):
                Settings.load(p)
            self.assertEqual(p.read_text(), '{bad')


class EvictionTests(unittest.TestCase):
    def tab(self, key, **kw):
        return TabSnapshot(key=key, live=True, last_used=0, **kw)

    def test_active_never_evicted(self):
        t = [self.tab('a', active=True), self.tab('b')]
        self.assertEqual(eviction_candidates(t, 1, 300, 400), ['b'])

    def test_lru_target(self):
        t = [TabSnapshot('a', True, 10), TabSnapshot('b', True, 5),
             TabSnapshot('c', True, 20, active=True)]
        self.assertEqual(eviction_candidates(t, 2, 300, 30), ['b'])

    def test_idle_eviction(self):
        self.assertEqual(eviction_candidates([self.tab('a')], 3, 300, 301), ['a'])

    def test_no_idle_eviction_when_disabled(self):
        self.assertEqual(eviction_candidates([self.tab('a')], 3, 0, 500), [])

    def test_every_protection(self):
        for prop in ('keep_awake','dirty','audio','capturing','loading','active','inspecting'):
            with self.subTest(prop=prop):
                self.assertEqual(eviction_candidates([self.tab('a', **{prop: True})], 1, 60, 1000), [])

    def test_download_global_protection(self):
        self.assertEqual(eviction_candidates([self.tab('a')], 1, 60, 1000, downloads=True), [])

    def test_soft_target(self):
        t = [self.tab('a', dirty=True), self.tab('b', keep_awake=True), self.tab('c', active=True)]
        self.assertEqual(eviction_candidates(t, 1, 60, 1000), [])

    def test_cold_tab_not_evicted(self):
        self.assertEqual(eviction_candidates([TabSnapshot('a', False, 0)], 1, 60, 1000), [])

    def test_boundary_idle(self):
        self.assertEqual(eviction_candidates([self.tab('a')], 3, 300, 299), [])
        self.assertEqual(eviction_candidates([self.tab('a')], 3, 300, 300), ['a'])

    def test_usage(self):
        usage = process_tree_usage(os.getpid())
        self.assertGreaterEqual(usage['processes'], 1)
        self.assertGreater(usage['rss_bytes'], 0)


if __name__ == '__main__':
    unittest.main()
