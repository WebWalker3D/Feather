import unittest
from feather import core


class NavigationGuardTests(unittest.TestCase):
    def new_guard(self):
        self.assertTrue(hasattr(core, 'NavigationGuard'), 'NavigationGuard must track native authorization separately')
        return core.NavigationGuard()

    def test_web_cannot_open_file(self):
        guard = self.new_guard()
        guard.committed('https://example.com')
        self.assertEqual(guard.decide('file:///etc/passwd', user_gesture=True), 'deny')

    def test_ql_navigation_never_grants_local_file_access(self):
        guard = self.new_guard()
        guard.authorize_native('ql://demo.ql/')
        self.assertEqual(guard.decide('ql://demo.ql/'), 'web')
        guard.committed('ql://demo.ql/')
        self.assertEqual(guard.decide('ql://demo.ql/next'), 'web')
        self.assertEqual(guard.decide('file:///etc/passwd', user_gesture=True), 'deny')

    def test_ql_commit_revokes_previously_local_document(self):
        guard = self.new_guard()
        guard.committed('file:///tmp/a.html')
        guard.committed('ql://demo.ql/')
        self.assertEqual(guard.decide('file:///tmp/b.html', user_gesture=True), 'deny')

    def test_web_can_load_inline_srcdoc_frame(self):
        guard = self.new_guard()
        guard.committed('https://example.com')
        self.assertEqual(guard.decide('about:srcdoc'), 'web')

    def test_srcdoc_is_not_native_or_restorable_address(self):
        with self.assertRaises(ValueError):
            core.normalize_input('about:srcdoc')
        self.assertEqual(core.navigation_kind('about:srcdoc'), 'deny')
        self.assertIsNone(core.session_uri('about:srcdoc'))

    def test_inline_frame_allowance_does_not_allow_other_schemes(self):
        guard = self.new_guard()
        guard.committed('https://example.com')
        for uri in ('about:config', 'about:srcdoc?unsafe', 'data:text/html,hi',
                    'javascript:alert(1)', 'file:///etc/passwd'):
            self.assertEqual(guard.decide(uri, user_gesture=True), 'deny', uri)

    def test_exact_native_file_permit_is_consumed(self):
        guard = self.new_guard()
        guard.authorize_native('file:///tmp/a.html')
        self.assertEqual(guard.decide('file:///tmp/b.html'), 'deny')
        guard.authorize_native('file:///tmp/a.html')
        self.assertEqual(guard.decide('file:///tmp/a.html'), 'web')
        self.assertEqual(guard.decide('file:///tmp/a.html'), 'deny')

    def test_redirect_does_not_inherit_file_permit(self):
        guard = self.new_guard()
        guard.authorize_native('file:///tmp/a.html')
        self.assertEqual(guard.decide('https://example.com'), 'web')
        self.assertEqual(guard.decide('file:///tmp/a.html'), 'deny')

    def test_local_link_requires_gesture(self):
        guard = self.new_guard()
        guard.committed('file:///tmp/a.html')
        self.assertEqual(guard.decide('file:///tmp/b.html'), 'deny')
        self.assertEqual(guard.decide('file:///tmp/b.html', user_gesture=True), 'web')

    def test_remote_commit_revokes_local_authority(self):
        guard = self.new_guard()
        guard.committed('file:///tmp/a.html')
        guard.committed('https://example.com')
        self.assertEqual(guard.decide('file:///tmp/b.html', user_gesture=True), 'deny')

    def test_active_uri_is_not_an_authority_input(self):
        guard = self.new_guard()
        guard.committed('https://example.com')
        guard.provisional_uri = 'file:///tmp/a.html'
        self.assertEqual(guard.decide(guard.provisional_uri), 'deny')


class ObservedAddressTests(unittest.TestCase):
    def observed(self, old, candidate, loading=False):
        self.assertTrue(hasattr(core, 'observed_uri'), 'Provisional addresses must not become saved restore grants')
        return core.observed_uri(old, candidate, loading)

    def test_rejected_file_uri_does_not_enter_session_state(self):
        self.assertEqual(self.observed('https://example.com', 'file:///etc/passwd'), 'https://example.com')

    def test_loading_uri_is_not_committed_state(self):
        self.assertEqual(self.observed('https://example.com/a', 'https://example.com/b', True), 'https://example.com/a')

    def test_same_origin_spa_url_updates_after_load(self):
        self.assertEqual(self.observed('https://example.com/a', 'https://example.com/b#c'), 'https://example.com/b#c')

    def test_ql_spa_update_keeps_origin_and_fragment(self):
        self.assertEqual(self.observed('ql://demo.ql/a', 'ql://demo.ql/b#c'), 'ql://demo.ql/b#c')
        self.assertEqual(self.observed('ql://demo.ql/a', 'ql://other.ql/b'), 'ql://demo.ql/a')

    def test_cross_origin_needs_load_commit(self):
        self.assertEqual(self.observed('https://example.com', 'https://elsewhere.example'), 'https://example.com')

    def test_credential_url_never_becomes_a_session_address(self):
        self.assertEqual(self.observed('https://example.com', 'https://u:p@example.com'), 'https://example.com')
