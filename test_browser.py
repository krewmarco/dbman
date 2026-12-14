"""browser.py: settings, the v8 upgrade, and the command path (the Chrome
path drives a real Chrome, so it's tested by hand).

    venv/bin/python3 -m unittest test_browser
"""
import sqlite3
import tempfile
import unittest
from pathlib import Path

import browser
import meta_db
from meta_db import MetaDb
from providers.dbman_meta_provider import DbmanMetaProvider


class BrowserTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.db = MetaDb(self.dir)

    def tearDown(self):
        self.tmp.cleanup()

    def _set(self, **values):
        with self.db.write() as conn:
            conn.execute("INSERT OR IGNORE INTO workspace (id) VALUES (1)")
            for column, value in values.items():
                conn.execute(f"UPDATE workspace SET {column} = ? WHERE id = 1", (value,))

    def test_defaults_without_a_file(self):
        self.assertEqual(browser.read_settings(self.db), browser.BrowserSettings())
        self.assertFalse(self.db.path.exists())

    def test_command_gets_quoted_url(self):
        out = self.dir / "out.txt"
        self._set(browser=f"printf %s {{url}} > {out}")
        browser.open_url("https://example.com/a b?q='x'&y=1", self.db)
        self.assertEqual(out.read_text(), "https://example.com/a b?q='x'&y=1")

    def test_command_without_placeholder_appends_url(self):
        out = self.dir / "out.txt"
        self._set(browser=f"sh -c 'printf %s \"$1\" > {out}' _")
        browser.open_url("https://example.com/", self.db)
        self.assertEqual(out.read_text(), "https://example.com/")

    def test_failing_command_raises_its_stderr(self):
        self._set(browser="sh -c 'echo nope >&2; exit 3' _")
        with self.assertRaisesRegex(RuntimeError, "nope"):
            browser.open_url("https://example.com/", self.db)

    def test_browsing_normalizes(self):
        norm = DbmanMetaProvider._normalize_value
        self.assertEqual(norm("workspace", "browser", " Google Chrome "), browser.CHROME)
        self.assertIsNone(norm("workspace", "browser", "default"))
        self.assertEqual(norm("workspace", "browser", "~/bin/term-open-url"), "~/bin/term-open-url")
        self.assertEqual(norm("workspace", "browser_window", " DBMAN "), "dbman")
        self.assertIsNone(norm("workspace", "browser_window", ""))
        with self.assertRaises(ValueError):
            norm("workspace", "browser_window", "sideways")

    def test_upgrade_from_v7(self):
        path = self.dir / "old" / meta_db.DB_FILENAME
        path.parent.mkdir()
        conn = sqlite3.connect(path)
        conn.executescript(
            meta_db.CONNECTIONS_DDL
            + "CREATE TABLE workspace (id INTEGER PRIMARY KEY CHECK (id = 1), last_connection TEXT);"
            + "INSERT INTO workspace VALUES (1, 'x'); PRAGMA user_version = 7;"
        )
        conn.close()
        old = MetaDb(path.parent)
        self.assertEqual(browser.read_settings(old), browser.BrowserSettings())
        with old.read() as c:
            self.assertEqual(c.execute("PRAGMA user_version").fetchone()[0], meta_db.SCHEMA_VERSION)
            self.assertEqual(c.execute("SELECT last_connection FROM workspace").fetchone()[0], "x")


if __name__ == "__main__":
    unittest.main()
