import tempfile
import unittest
from pathlib import Path
from feather.store import Store


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / 'profile' / 'browser.sqlite3'
        self.store = Store(self.path)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_permissions(self):
        self.assertEqual(self.path.parent.stat().st_mode & 0o777, 0o700)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)

    def test_session_round_trip(self):
        tabs = [{'uri':'https://example.com', 'title':'Example', 'keep_awake': True},
                {'uri':'https://python.org', 'title':'Python', 'keep_awake':False}]
        self.store.save_session(tabs, 1)
        self.assertEqual(self.store.load_session(), (tabs, 1))

    def test_ql_session_history_and_bookmark_survive_reopen(self):
        uri = 'ql://demo.ql:443/docs?q=one#section'
        tabs = [{'uri': uri, 'title': 'Quantum page', 'keep_awake': False}]
        self.store.save_session(tabs, 0)
        self.store.visit(uri, 'Quantum page')
        self.assertTrue(self.store.toggle_bookmark(uri, 'Quantum page'))
        self.store.close()
        self.store = Store(self.path)
        self.assertEqual(self.store.load_session(), (tabs, 0))
        self.assertEqual(self.store.history('Quantum'), [{'uri': uri, 'title': 'Quantum page'}])
        self.assertEqual(self.store.bookmarks(), [{'uri': uri, 'title': 'Quantum page'}])

    def test_unsafe_session_filtered(self):
        self.store.save_session([{'uri':'javascript:alert(1)', 'title':'Bad'},
                                 {'uri':'https://example.com', 'title':'Good'}], 1)
        rows, active = self.store.load_session()
        self.assertEqual(len(rows), 1)
        self.assertEqual(active, 0)

    def test_history_upsert(self):
        self.store.visit('https://example.com', 'First')
        self.store.visit('https://example.com', 'Second')
        result = self.store.history('Second')
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]['title'], 'Second')

    def test_history_limit(self):
        for i in range(25):
            self.store.visit(f'https://example.com/{i}', 'Page', limit=10)
        self.assertEqual(len(self.store.history(limit=100)), 10)

    def test_history_no_blank_or_credentials(self):
        self.store.visit('about:blank', 'Blank')
        self.store.visit('https://user:password@example.com', 'Auth')
        self.assertEqual(self.store.history(), [])

    def test_history_literal_query(self):
        self.store.visit('https://example.com', 'Ordinary')
        self.assertEqual(self.store.history("' OR 1=1 --"), [])
        self.assertEqual(self.store.history('%'), [])

    def test_bookmarks_toggle(self):
        self.assertTrue(self.store.toggle_bookmark('https://example.com', 'Example'))
        self.assertEqual(len(self.store.bookmarks()), 1)
        self.assertFalse(self.store.toggle_bookmark('https://example.com', 'Example'))
        self.assertEqual(self.store.bookmarks(), [])

    def test_clear_history_preserves_bookmarks(self):
        self.store.visit('https://example.com', 'Example')
        self.store.toggle_bookmark('https://example.com', 'Example')
        self.store.clear_history()
        self.assertEqual(self.store.history(), [])
        self.assertEqual(len(self.store.bookmarks()), 1)

    def test_private_memory_only(self):
        private = Store(None)
        private.visit('https://private.example', 'Private')
        self.assertEqual(len(private.history()), 1)
        private.close()
        again = Store(None)
        self.assertEqual(again.history(), [])
        again.close()

    def test_persist_reopen(self):
        self.store.toggle_bookmark('https://example.com', 'Persist')
        self.store.close()
        self.store = Store(self.path)
        self.assertEqual(self.store.bookmarks()[0]['title'], 'Persist')

    def test_history_recall_after_reopen(self):
        self.store.visit('https://example.com/remember', 'Remembered')
        self.store.close()
        self.store = Store(self.path)
        self.assertEqual(self.store.history('remember', limit=8),
                         [{'uri': 'https://example.com/remember', 'title': 'Remembered'}])

    def test_transaction_empty_session(self):
        self.store.save_session([], 50)
        self.assertEqual(self.store.load_session(), ([], 0))

if __name__ == '__main__':
    unittest.main()
