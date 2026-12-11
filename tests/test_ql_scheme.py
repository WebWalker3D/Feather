"""Browser-facing policy tests; no GTK runtime or network is required."""
import unittest

from feather.ql_scheme import (check_request_origin, browser_response_headers,
                               ql_redirect_target)


class QLOriginPolicyTests(unittest.TestCase):
    def test_same_browser_origin_is_allowed(self):
        check_request_origin('ql://demo.ql/page', (('Origin', 'ql://demo.ql'),))
        check_request_origin('ql://demo.ql:443/page', (('Origin', 'ql://demo.ql:443'),))

    def test_explicit_default_port_is_a_distinct_webkit_origin(self):
        with self.assertRaises(ValueError):
            check_request_origin('ql://demo.ql/page', (('Origin', 'ql://demo.ql:443'),))

    def test_native_navigation_and_assets_without_origin_are_allowed(self):
        check_request_origin('ql://demo.ql/assets/a.png', (('accept', 'image/png'),))

    def test_cross_origin_and_opaque_origin_do_not_spend_identity(self):
        for origin in ('https://demo.ql', 'ql://other.ql', 'ql://demo.ql:444',
                       'null', 'ql://user@demo.ql', 'ql://demo.ql/path'):
            with self.subTest(origin=origin), self.assertRaises(ValueError):
                check_request_origin('ql://demo.ql/page', (('origin', origin),))

    def test_duplicate_origin_is_not_accepted(self):
        with self.assertRaises(ValueError):
            check_request_origin('ql://demo.ql/', (('origin', 'ql://demo.ql'),
                                                  ('Origin', 'ql://other.ql')))


class QLResponsePolicyTests(unittest.TestCase):
    def test_mime_and_repeated_cookie_headers_are_preserved(self):
        headers = browser_response_headers((('content-type', 'text/css'),
            ('set-cookie', 'a=1'), ('set-cookie', 'b=2')))
        self.assertIn(('content-type', 'text/css'), headers)
        self.assertEqual([v for k, v in headers if k == 'set-cookie'], ['a=1', 'b=2'])

    def test_site_cannot_relax_browser_origin_policy(self):
        headers = browser_response_headers((('access-control-allow-origin', '*'),
            ('access-control-allow-credentials', 'true'),
            ('content-security-policy', "script-src 'self'"),
            ('cache-control', 'public, max-age=3600')))
        self.assertNotIn('access-control-allow-origin', dict(headers))
        self.assertNotIn('access-control-allow-credentials', dict(headers))
        policies = [v for k, v in headers if k == 'content-security-policy']
        self.assertIn("script-src 'self'", policies)
        self.assertTrue(any("connect-src 'self'" in p and "form-action 'self'" in p
                            and "frame-src 'self'" in p for p in policies))
        self.assertEqual(dict(headers)['cache-control'], 'no-store')

    def test_unsafe_header_text_is_rejected(self):
        for field in (('location', '/ok\r\nx-injected: true'), ('X-Name', 'ok')):
            with self.subTest(field=field), self.assertRaises(ValueError):
                browser_response_headers((field,))


class QLRedirectTests(unittest.TestCase):
    def test_relative_directory_redirect_preserves_query(self):
        self.assertEqual(ql_redirect_target('ql://demo.ql/docs?x=1&x=2',
                                           '/docs/?x=1&x=2', 308, 'GET'),
                         'ql://demo.ql/docs/?x=1&x=2')

    def test_relative_page_and_fragment(self):
        self.assertEqual(ql_redirect_target('ql://demo.ql/a/b', '../c#part', 302, 'GET'),
                         'ql://demo.ql/c#part')

    def test_empty_query_clears_the_original_query(self):
        self.assertEqual(ql_redirect_target('ql://demo.ql/path?token=secret#part', '?', 302),
                         'ql://demo.ql/path?#part')
        self.assertEqual(ql_redirect_target('ql://demo.ql/path?old=1', '/dest?', 302),
                         'ql://demo.ql/dest?')

    def test_redirect_inherits_fragment_unless_location_specifies_one(self):
        self.assertEqual(ql_redirect_target('ql://demo.ql/a#part', '/b', 302),
                         'ql://demo.ql/b#part')
        self.assertEqual(ql_redirect_target('ql://demo.ql/a#part', '/b#', 302),
                         'ql://demo.ql/b#')

    def test_confirmed_post_can_redirect_to_get_but_is_never_replayed(self):
        self.assertEqual(ql_redirect_target('ql://demo.ql/form', '/done', 303, 'POST'),
                         'ql://demo.ql/done')
        with self.assertRaises(ValueError):
            ql_redirect_target('ql://demo.ql/form', '/new-form', 307, 'POST')

    def test_redirect_does_not_cross_trust_boundary_or_hide_unsafe_url(self):
        for target in ('ql://other.ql/', '//other.ql/', 'https://demo.ql/', 'ql://demo.ql:443/',
                       'file:///etc/passwd', 'ql://user:password@demo.ql/',
                       '/bad\r\naddress'):
            with self.subTest(target=target), self.assertRaises(ValueError):
                ql_redirect_target('ql://demo.ql/', target, 302, 'GET')


if __name__ == '__main__':
    unittest.main()
