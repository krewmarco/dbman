"""Tests for e2e.py and the e2e_command setting (issue #29, phase 4).

    venv/bin/python3 -m unittest test_e2e

The "test suite" is a small Python command that fetches $PW_BASE_URL from
a real `python3 -m http.server` and prints a Playwright-style summary.
Everything lives in a temp dir; ports come from 18700 up.
"""
import os
import re
import shlex
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import dev_servers
import e2e
import meta_db
from dev_servers import DevServers, Settings, Target
from meta_db import MetaDb
from providers.git_workspace_provider import GitWorkspaceProvider

PY = shlex.quote(sys.executable)
SERVE = f"{PY} -m http.server {{port}} --bind 127.0.0.1"


def suite(summary: str, code: int = 0) -> str:
    """A stand-in e2e command: hits the server, prints `summary`, exits `code`."""
    script = ("import os,sys,urllib.request; urllib.request.urlopen(os.environ['PW_BASE_URL']).close(); "
              f"print({summary!r}); sys.exit({code})")
    return f"{PY} -c {shlex.quote(script)}"


class SummaryTest(unittest.TestCase):

    def test_summarize(self):
        self.assertEqual(e2e.summarize("Running 42 tests\n\n  42 passed (1.2m)\n", 0), "passed (42)")
        self.assertEqual(e2e.summarize("  3 failed\n    [chromium] x.spec.ts\n  1 flaky\n  41 passed (2m)\n", 1),
                         "failed (3 of 45)")
        self.assertEqual(e2e.summarize("Error: no tests found\n", 1), "exited (1)")
        self.assertEqual(e2e.summarize("all good\n", 0), "passed")

    def test_guess_command(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(e2e.guess_command(d), "")
            Path(d, "playwright.config.ts").write_text("")
            self.assertEqual(e2e.guess_command(d), "npx playwright test")


class RunTest(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.servers = DevServers(MetaDb(self.dir))
        self.wt = self.dir / "wt"
        self.wt.mkdir()
        settings = Settings(serve_command=SERVE, port_base=18700, exclude_ports=(), ready_timeout=15)
        self.server = self.servers.start(Target("conn", str(self.wt), "feat/x"), settings)
        self.assertEqual(self.server.status, "running")
        e2e._runs.clear()

    def tearDown(self):
        e2e.stop_all()
        for s in self.servers.all():
            self.servers.stop(s.worktree_path)
        e2e._runs.clear()
        self.tmp.cleanup()

    def start(self, command, extra="", connection="conn", path=None):
        return e2e.start(connection, "feat/x", str(path or self.wt), command, self.server.url, extra)

    def test_passes_against_the_branchs_server(self):
        run = self.start(suite("  5 passed (1s)"))
        self.assertTrue(run.active)
        self.assertIs(e2e.get(str(self.wt)), run)
        e2e.wait(run)
        self.assertEqual(run.status, "passed (5)")
        log = run.log_path.read_text()
        self.assertIn(f"PW_BASE_URL={self.server.url}", log)

    def test_failure_counts(self):
        run = e2e.wait(self.start(suite("  2 failed\n  8 passed (3s)", 1)))
        self.assertEqual(run.status, "failed (2 of 10)")
        self.assertIn("2 failed", e2e.result_tail(run))

    def test_url_placeholder_and_extra_args(self):
        run = e2e.wait(self.start("echo base={url}", extra="--grep login"))
        self.assertIn(f"base={self.server.url} --grep login", run.log_path.read_text())

    def test_one_run_at_a_time_per_connection(self):
        first = self.start("sleep 30")
        with self.assertRaisesRegex(ValueError, "already going on feat/x"):
            self.start("true")
        other = self.dir / "other"
        other.mkdir()
        e2e.wait(self.start("true", connection="elsewhere", path=other))  # another repo is fine
        e2e.stop(first)
        e2e.wait(first)
        self.assertEqual(first.status, "stopped")
        e2e.wait(self.start("true"))  # free again

    def test_stop_kills_the_whole_group(self):
        run = self.start("sleep 30 & sleep 30; wait")
        time.sleep(0.3)
        e2e.stop(run)
        e2e.wait(run)
        with self.assertRaises(ProcessLookupError):
            os.killpg(run.proc.pid, 0)

    def test_stop_all(self):
        run = self.start("sleep 30")
        e2e.stop_all()
        e2e.wait(run)
        self.assertEqual(run.status, "stopped")


class SettingTest(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def columns(self, path):
        conn = sqlite3.connect(path)
        try:
            return {r[1] for r in conn.execute("PRAGMA table_info(dev_server_settings)")}
        finally:
            conn.close()

    def test_round_trip(self):
        servers = DevServers(MetaDb(self.dir))
        servers.set_e2e_command("conn", "npx playwright test")
        self.assertEqual(servers.settings("conn").e2e_command, "npx playwright test")
        self.assertIn("e2e_command", self.columns(self.dir / meta_db.DB_FILENAME))

    def old_file(self, version):
        """A config db whose dev_server_settings predates e2e_command."""
        path = self.dir / meta_db.DB_FILENAME
        conn = sqlite3.connect(path)
        ddl = re.sub(r"ready_timeout INTEGER DEFAULT 60,.*?e2e_command TEXT",
                     "ready_timeout INTEGER DEFAULT 60", meta_db.CONNECTIONS_DDL + meta_db.CHILD_DDL,
                     flags=re.S)
        meta_db._execute_ddl(conn, ddl)
        conn.execute(f"PRAGMA user_version = {version}")
        conn.commit()
        conn.close()
        self.assertNotIn("e2e_command", self.columns(path))
        return path

    def test_added_on_open_at_the_current_version(self):
        path = self.old_file(meta_db.SCHEMA_VERSION)
        with MetaDb(self.dir).read():
            pass
        self.assertIn("e2e_command", self.columns(path))

    def test_added_on_open_past_the_current_version(self):
        # A file another branch already moved on (the connection picker's
        # v10): no numbered step of ours would run, the column still comes.
        path = self.old_file(meta_db.SCHEMA_VERSION + 1)
        with MetaDb(self.dir).read():
            pass
        self.assertIn("e2e_command", self.columns(path))
        with MetaDb(self.dir).read():  # and again: idempotent
            pass


class ProviderColumnTest(unittest.TestCase):

    def test_e2e_column(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d).resolve()
            repo = d / "repo"
            env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                   "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
            for args in (["init", "-q", "-b", "main", str(repo)], ["-C", str(repo), "commit", "-q",
                         "--allow-empty", "-m", "i"], ["-C", str(repo), "branch", "feat/x"],
                         ["-C", str(repo), "worktree", "add", "-q", str(repo / "wt"), "feat/x"]):
                subprocess.run(["git", *args], check=True, env=env)
            with mock.patch.object(GitWorkspaceProvider, "_fetch_prs", lambda self: {}):
                p = GitWorkspaceProvider(f"worktrees://{repo}", "conn", meta=MetaDb(d))

                def e2e_cell():
                    page = p.get_page("work", "table", {}, None, 500)
                    i = [c.name for c in page.columns].index("e2e")
                    return {r[0]: r[i] for r in page.rows}["feat/x"]
                self.assertEqual(e2e_cell(), "")
                e2e._runs.clear()
                run = e2e.start("conn", "feat/x", str(repo / "wt"), "true", "http://localhost:1")
                e2e.wait(run)
                self.assertEqual(e2e_cell(), "passed")
                e2e._runs.clear()
                p.engine.dispose()


if __name__ == "__main__":
    unittest.main()
