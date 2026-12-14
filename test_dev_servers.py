"""Tests for dev_servers.py and its use by GitWorkspaceProvider (issue #29,
phase 2).

    venv/bin/python3 -m unittest test_dev_servers

Real processes on real local ports: the "dev server" is
`python3 -m http.server`, ports come from 18500 up. Everything else (the
config db, the repo, the logs' contents) lives in a temp dir.
"""
import os
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import dev_servers
import meta_db
from dev_servers import DevServers, Settings, Target, parse_ports
from meta_db import MetaDb
from providers.base import RowKey
from providers.dbman_meta_provider import DbmanMetaProvider, _normalize_dev_server_setting
from providers.git_workspace_provider import GitWorkspaceProvider

PORT_BASE = 18500
SERVE = f"{sys.executable} -m http.server {{port}} --bind 127.0.0.1"


def git(cwd, *args):
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    subprocess.run(["git", "-C", cwd, *args], check=True, capture_output=True, env=env)


class Base(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.meta = MetaDb(self.dir)
        self.servers = DevServers(self.meta)
        self.wt = self.dir / "wt"
        self.wt.mkdir()
        self.settings = Settings(serve_command=SERVE, port_base=PORT_BASE, exclude_ports=(), ready_timeout=15)
        self.target = Target("conn", str(self.wt), "feature/x")

    def tearDown(self):
        for s in self.servers.all():
            self.servers.stop(s.worktree_path)
        self.tmp.cleanup()


class PortTest(Base):

    def test_parse_ports(self):
        self.assertEqual(parse_ports("5173, 5180 5181"), (5173, 5180, 5181))
        self.assertEqual(parse_ports(""), ())
        with self.assertRaises(ValueError):
            parse_ports("5173, nope")
        with self.assertRaises(ValueError):
            parse_ports("70000")

    def test_skips_a_held_port_and_excluded_ones(self):
        with socket.socket() as held:
            held.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            held.bind(("127.0.0.1", PORT_BASE))
            held.listen()
            settings = Settings(port_base=PORT_BASE, exclude_ports=(PORT_BASE + 1,))
            self.assertEqual(self.servers.pick_port(settings), PORT_BASE + 2)

    def test_skips_ports_registered_to_live_servers(self):
        server = self.servers.start(self.target, self.settings)
        self.assertEqual(server.port, PORT_BASE)
        self.assertEqual(self.servers.pick_port(self.settings), PORT_BASE + 1)


class OpenPathTest(unittest.TestCase):

    def test_normalize(self):
        for given, want in (("", ""), ("/?uploadOnInit=fine_farm", "/?uploadOnInit=fine_farm"),
                            ("uploadOnInit=snapshots:latest", "/?uploadOnInit=snapshots:latest"),
                            ("?a=b", "/?a=b"), ("#top", "/#top"), ("admin", "/admin"),
                            ("admin/x?a=b", "/admin/x?a=b"), ("  /x  ", "/x")):
            self.assertEqual(dev_servers.normalize_open_path(given), want, given)

    def test_open_url(self):
        base = "http://localhost:5174"
        self.assertEqual(dev_servers.open_url(base, ""), base)
        self.assertEqual(dev_servers.open_url(base, "uploadOnInit=snapshots:latest"),
                         "http://localhost:5174/?uploadOnInit=snapshots:latest")
        self.assertEqual(dev_servers.open_url(base + "/", "/x"), "http://localhost:5174/x")

    def test_browsing_stores_it_normalized(self):
        self.assertEqual(_normalize_dev_server_setting("open_path", "a=b"), "/?a=b")
        self.assertIsNone(_normalize_dev_server_setting("open_path", "  "))


class BranchOverrideTest(Base):

    def test_pinned_port_and_command_apply_to_their_branch_only(self):
        self.servers.set_serve_command("conn", "npm run dev")
        self.servers.set_branch_port("conn", "main", PORT_BASE + 7)
        with self.meta.write() as c:
            c.execute("UPDATE dev_server_branches SET serve_command = 'npm run prod' WHERE branch = 'main'")
        main = self.servers.settings("conn", "main")
        self.assertEqual((main.port, main.serve_command, main.reserved_ports), (PORT_BASE + 7, "npm run prod", ()))
        other = self.servers.settings("conn", "feature/x")
        self.assertEqual((other.port, other.serve_command, other.reserved_ports), (None, "npm run dev", (PORT_BASE + 7,)))

    def test_pick_skips_ports_pinned_by_other_branches(self):
        settings = Settings(port_base=PORT_BASE, exclude_ports=(), reserved_ports=(PORT_BASE,))
        self.assertEqual(self.servers.pick_port(settings), PORT_BASE + 1)

    def test_pinned_port_is_used_exactly_or_refused(self):
        pinned = Settings(serve_command=SERVE, port_base=PORT_BASE, exclude_ports=(), ready_timeout=15,
                          port=PORT_BASE + 9)
        server = self.servers.start(self.target, pinned)
        self.assertEqual((server.port, server.status), (PORT_BASE + 9, "running"))
        other = Target("conn", str(self.dir), "other")
        with self.assertRaisesRegex(ValueError, "taken by feature/x"):
            self.servers.start(other, pinned)
        self.servers.stop(server.worktree_path)
        with socket.socket() as held:
            held.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            held.bind(("127.0.0.1", PORT_BASE + 9))
            held.listen()
            with self.assertRaisesRegex(ValueError, "didn't start"):
                self.servers.pick_port(pinned)

    def test_a_port_pins_to_one_branch(self):
        self.servers.set_branch_port("conn", "main", 7135)
        with self.assertRaisesRegex(ValueError, "pinned to main"):
            self.servers.set_branch_port("conn", "feature/x", 7135)
        self.servers.set_branch_port("conn", "main", None)
        self.servers.set_branch_port("conn", "feature/x", 7135)
        self.assertEqual(self.servers.settings("conn", "feature/x").port, 7135)

    def test_browsing_normalizes(self):
        norm = DbmanMetaProvider._normalize_value
        self.assertEqual(norm("dev_server_branches", "port", " 5199 "), 5199)
        self.assertIsNone(norm("dev_server_branches", "port", ""))
        self.assertIsNone(norm("dev_server_branches", "serve_command", "  "))
        for bad in ("x", "0", "70000"):
            with self.assertRaises(ValueError):
                norm("dev_server_branches", "port", bad)


class LifecycleTest(Base):

    def test_start_runs_and_registers(self):
        changes = []
        server = self.servers.start(self.target, self.settings, lambda s: changes.append(s.status))
        self.assertEqual(server.status, "running")
        self.assertEqual(changes, ["starting", "starting", "running"])
        self.assertEqual(server.url, f"http://localhost:{PORT_BASE}")
        self.assertTrue(dev_servers.http_ready(server.port))
        stored = self.servers.get(str(self.wt))
        self.assertEqual((stored.status, stored.pid, stored.port), ("running", server.pid, PORT_BASE))
        self.assertIn("http.server", stored.command)

    def test_refuses_a_second_start(self):
        self.servers.start(self.target, self.settings)
        with self.assertRaisesRegex(ValueError, "already running"):
            self.servers.start(self.target, self.settings)

    def test_stop_kills_the_process_group(self):
        server = self.servers.start(self.target, self.settings)
        stopped = self.servers.stop(str(self.wt))
        self.assertEqual(stopped.pid, server.pid)
        self.assertFalse(dev_servers.group_alive(server.pid, server.pgid)[0])
        self.assertIsNone(self.servers.get(str(self.wt)))
        self.assertFalse(dev_servers.port_open(server.port))

    def test_killed_outside_shows_exited(self):
        server = self.servers.start(self.target, self.settings)
        os.killpg(server.pgid, signal.SIGKILL)
        for _ in range(50):
            if not dev_servers.group_alive(server.pid, server.pgid)[0]:
                break
            time.sleep(0.1)
        (reconciled,) = self.servers.reconcile()
        self.assertTrue(reconciled.status.startswith("exited"), reconciled.status)
        self.assertEqual(self.servers.get(str(self.wt)).status, reconciled.status)
        # An exited server no longer holds its port.
        self.assertEqual(self.servers.pick_port(self.settings), PORT_BASE)

    def test_exit_before_ready(self):
        settings = Settings(serve_command="exit 4", port_base=PORT_BASE, exclude_ports=(), ready_timeout=10)
        server = self.servers.start(self.target, settings)
        self.assertEqual(server.status, "exited (4)")

    def test_timeout_stops_it(self):
        settings = Settings(serve_command="sleep 30", port_base=PORT_BASE, exclude_ports=(), ready_timeout=1)
        server = self.servers.start(self.target, settings)
        self.assertEqual(server.status, "timed out")
        self.assertFalse(dev_servers.group_alive(server.pid, server.pgid)[0])

    def test_install_runs_when_node_modules_is_missing(self):
        settings = Settings(serve_command=SERVE, install_command="mkdir node_modules && echo installed",
                            port_base=PORT_BASE, exclude_ports=(), ready_timeout=15)
        changes = []
        server = self.servers.start(self.target, settings, lambda s: changes.append(s.status))
        self.assertEqual(changes[0], "installing")
        self.assertEqual(server.status, "running")
        self.assertIn("installed", dev_servers.log_tail(server))
        # Installed now, so a restart skips it.
        self.servers.stop(str(self.wt))
        changes.clear()
        self.servers.start(self.target, settings, lambda s: changes.append(s.status))
        self.assertNotIn("installing", changes)

    def test_install_failure(self):
        settings = Settings(serve_command=SERVE, install_command="exit 3",
                            port_base=PORT_BASE, exclude_ports=(), ready_timeout=15)
        server = self.servers.start(self.target, settings)
        self.assertEqual(server.status, "install failed (3)")
        self.assertIsNone(server.pid)

    def test_abandoned_install_reads_exited(self):
        settings = Settings(serve_command=SERVE, install_command="true",
                            port_base=PORT_BASE, exclude_ports=(), ready_timeout=15)
        # A row a dbman that quit mid-install left behind.
        server = dev_servers.Server(str(self.wt), "conn", "b", PORT_BASE, None, None, "u", "c", None, "t",
                                    "installing")
        self.servers._put(server)
        self.assertEqual(self.servers.reconcile()[0].status, "exited")
        del settings


class SettingsTest(Base):

    def test_seeded_and_saved(self):
        (self.wt / "package.json").write_text("{}")
        self.servers.ensure_settings("conn", str(self.wt))
        s = self.servers.settings("conn")
        self.assertEqual((s.serve_command, s.install_command, s.port_base, s.exclude_ports, s.ready_timeout),
                         ("", "npm install", 5174, (5173,), 60))
        self.servers.set_serve_command("conn", "npm run dev")
        self.servers.ensure_settings("conn", str(self.wt))  # doesn't reset it
        self.assertEqual(self.servers.settings("conn").serve_command, "npm run dev")

    def test_browsing_normalizes(self):
        self.assertEqual(_normalize_dev_server_setting("exclude_ports", "5173 5180"), "5173, 5180")
        self.assertEqual(_normalize_dev_server_setting("port_base", "6000"), 6000)
        for column, bad in (("port_base", "abc"), ("port_base", "70000"), ("ready_timeout", "0"),
                            ("exclude_ports", "x")):
            with self.assertRaises(ValueError):
                _normalize_dev_server_setting(column, bad)

    def test_upgrade_from_v6(self):
        path = self.dir / "old" / meta_db.DB_FILENAME
        path.parent.mkdir()
        conn = sqlite3.connect(path)
        conn.executescript(meta_db.CONNECTIONS_DDL + "PRAGMA user_version = 6;")
        conn.close()
        with MetaDb(path.parent).read() as c:
            tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
            self.assertEqual(c.execute("PRAGMA user_version").fetchone()[0], meta_db.SCHEMA_VERSION)
        self.assertTrue({"dev_servers", "dev_server_settings"} <= tables)


class ProviderTest(Base):
    """GitWorkspaceProvider's server columns, view and open_row."""

    def setUp(self):
        super().setUp()
        repo = self.dir / "repo"
        git(self.dir, "init", "-b", "main", str(repo))
        git(repo, "commit", "--allow-empty", "-m", "init")
        git(repo, "branch", "feature/x")
        git(repo, "worktree", "add", str(repo / "wt-x"), "feature/x")
        self.repo = repo
        with mock.patch.object(GitWorkspaceProvider, "_fetch_prs", return_value={}):
            self.p = GitWorkspaceProvider(f"worktrees://{repo}", "conn", meta=self.meta)
        self.p._fetch_prs = lambda: {}
        self.p.dev_servers.set_serve_command("conn", SERVE)

    def tearDown(self):
        self.p.engine.dispose()
        super().tearDown()

    def row(self, branch):
        page = self.p.get_page("work", "table", {}, None, 500)
        names = [c.name for c in page.columns]
        return dict(zip(names, next(r for r in page.rows if r[0] == branch)))

    def test_server_lifecycle_in_the_table(self):
        target = self.p.dev_server_target("work", "table", RowKey("feature/x"))
        self.assertEqual(os.path.realpath(target.worktree_path), os.path.realpath(self.repo / "wt-x"))
        with self.assertRaisesRegex(ValueError, "no worktree"):
            self.p.dev_server_target("work", "table", RowKey("nope"))

        with mock.patch.object(DevServers, "settings", return_value=Settings(
                serve_command=SERVE, port_base=PORT_BASE, exclude_ports=(), ready_timeout=15, open_path="x=1")):
            server = self.p.dev_servers.start(target, self.p.dev_servers.settings("conn"))
            row = self.row("feature/x")
            self.assertEqual((row["server"], row["server_status"]), (server.url + "/?x=1", "running"))
            running = {r[0] for r in self.p.get_page("running", "view", {}, None, 500).rows}
            self.assertEqual(running, {"feature/x"})
            self.assertEqual(self.p.open_row("work", "table", RowKey("feature/x")).value, row["server"])

            os.killpg(server.pgid, signal.SIGKILL)
            time.sleep(0.5)
            row = self.row("feature/x")
            self.assertEqual(row["server"], "")
            self.assertTrue(row["server_status"].startswith("exited"))
            with self.assertRaisesRegex(ValueError, "no running server"):
                self.p.open_row("work", "table", RowKey("feature/x"))


if __name__ == "__main__":
    unittest.main()
