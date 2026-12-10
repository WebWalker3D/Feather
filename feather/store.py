"""Small transactional local database. None selects a memory-only private store."""
from __future__ import annotations

import os
import sqlite3
import time
from pathlib import Path
from .core import session_uri


class Store:
    def __init__(self, path: Path | None):
        self.path = path
        if path is not None:
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            os.chmod(path.parent, 0o700)
        self.db = sqlite3.connect(str(path) if path else ':memory:')
        self.db.row_factory = sqlite3.Row
        if path is not None:
            os.chmod(path, 0o600)
        self.db.executescript('''
            PRAGMA busy_timeout = 3000;
            CREATE TABLE IF NOT EXISTS session (
                position INTEGER PRIMARY KEY, uri TEXT NOT NULL,
                title TEXT NOT NULL, keep_awake INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS history (
                uri TEXT PRIMARY KEY, title TEXT NOT NULL, visited REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS bookmarks (
                uri TEXT PRIMARY KEY, title TEXT NOT NULL, added REAL NOT NULL);
        ''')
        self.closed = False

    def save_session(self, tabs: list[dict], active: int) -> None:
        records = []
        selected = 0
        for index, tab in enumerate(tabs[:200]):
            uri = session_uri(tab.get('uri', ''))
            if uri is None:
                continue
            if index == active:
                selected = len(records)
            records.append((len(records), uri, str(tab.get('title', ''))[:256],
                            int(tab.get('keep_awake') is True)))
        with self.db:
            self.db.execute('DELETE FROM session')
            self.db.executemany('INSERT INTO session VALUES (?,?,?,?)', records)
            self.db.execute('INSERT OR REPLACE INTO meta VALUES (?,?)', ('active', str(selected)))

    def load_session(self) -> tuple[list[dict], int]:
        tabs = []
        for row in self.db.execute('SELECT * FROM session ORDER BY position LIMIT 200'):
            if session_uri(row['uri']) is not None:
                tabs.append({'uri': row['uri'], 'title': row['title'][:256],
                             'keep_awake': bool(row['keep_awake'])})
        row = self.db.execute('SELECT value FROM meta WHERE key=?', ('active',)).fetchone()
        try:
            active = min(max(0, int(row[0])), max(0, len(tabs)-1)) if row else 0
        except (ValueError, TypeError):
            active = 0
        return tabs, active

    def visit(self, uri: str, title: str, limit: int = 2000) -> None:
        if not session_uri(uri) or uri == 'about:blank':
            return
        with self.db:
            self.db.execute('INSERT OR REPLACE INTO history VALUES (?,?,?)',
                            (uri, title[:256], time.time()))
            self.db.execute('DELETE FROM history WHERE uri NOT IN '
                            '(SELECT uri FROM history ORDER BY visited DESC LIMIT ?)', (limit,))

    @staticmethod
    def _query(text: str) -> str:
        return '%' + text.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_') + '%'

    def history(self, query: str = '', limit: int = 200) -> list[dict]:
        pattern = self._query(query)
        return [dict(row) for row in self.db.execute(
            "SELECT uri,title FROM history WHERE title LIKE ? ESCAPE '\\' OR uri LIKE ? ESCAPE '\\' "
            'ORDER BY visited DESC LIMIT ?', (pattern, pattern, min(2000, max(1, limit))))]

    def bookmarks(self, query: str = '') -> list[dict]:
        pattern = self._query(query)
        return [dict(row) for row in self.db.execute(
            "SELECT uri,title FROM bookmarks WHERE title LIKE ? ESCAPE '\\' OR uri LIKE ? ESCAPE '\\' "
            'ORDER BY added DESC LIMIT 2000', (pattern, pattern))]

    def toggle_bookmark(self, uri: str, title: str) -> bool:
        if not session_uri(uri) or uri == 'about:blank':
            return False
        with self.db:
            if self.db.execute('SELECT 1 FROM bookmarks WHERE uri=?', (uri,)).fetchone():
                self.db.execute('DELETE FROM bookmarks WHERE uri=?', (uri,))
                return False
            self.db.execute('INSERT INTO bookmarks VALUES (?,?,?)', (uri, title[:256], time.time()))
            return True

    def clear_history(self) -> None:
        with self.db:
            self.db.execute('DELETE FROM history')

    def close(self) -> None:
        if not self.closed:
            self.db.close()
            self.closed = True
