"""Tests for claude_sessions.py and the git workspace's Claude columns.

    venv/bin/python3 -m unittest test_claude_sessions

Sessions are written into a fake Claude home (CLAUDE_CONFIG_DIR) in a temp
dir, in the shape Claude Code writes them, so the real ~/.claude is never
read.
"""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import claude_sessions as cs
from meta_db import MetaDb
from providers.base import RowKey
from providers.git_workspace_provider import GitWorkspaceProvider, PullRequest
from test_git_workspace import commit, git


def compact(d) -> str:
    """Claude Code writes compact JSON, which claude_sessions._last relies on."""
    return json.dumps(d, separators=(",", ":"))


def msg(cwd, branch, ts, text="hi", kind="user"):
    """A message line: content first, the session fields after, as Claude writes them."""
    return {"type": kind, "message": {"role": kind, "content": text}, "timestamp": ts,
            "cwd": cwd, "sessionId": "x", "gitBranch": branch}


class FakeHome:
    def __init__(self, base: str):
        self.home = Path(base) / "claude-home"
        (self.home / "projects").mkdir(parents=True)
        (self.home / "sessions").mkdir()

    def write(self, folder_cwd: str, sid: str, lines: list, mode="w") -> Path:
        folder = self.home / "projects" / cs.encode(folder_cwd)
        folder.mkdir(exist_ok=True)
        path = folder / f"{sid}.jsonl"
        with open(path, mode) as f:
            for line in lines:
                f.write((line if isinstance(line, str) else compact(line)) + "\n")
        return path

    def live(self, sid: str, pid: int, status="idle"):
        (self.home / "sessions" / f"{pid}.json").write_text(
            json.dumps({"pid": pid, "sessionId": sid, "status": status}))


class ScanTest(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.fake = FakeHome(self.tmp.name)
        self.root = "/src/repo"
        self.wt = "/src/repo/.claude/worktrees/feat"

    def tearDown(self):
        self.tmp.cleanup()

    def scan(self):
        return {s.id: s for s in cs.scan(self.root, [self.wt], home=self.fake.home)}

    def test_branches_title_and_resume_dir(self):
        # Started in the root on main, entered a worktree and went on there.
        self.fake.write(self.wt, "s1", [
            msg(self.root, "main", "2026-01-01T10:00:00Z"),
            {"type": "relocated", "sessionId": "s1", "relocatedCwd": self.wt},
            msg(self.wt, "feat", "2026-01-01T11:00:00Z"),
            msg(self.wt, "feat", "2026-01-01T12:00:00Z"),
            {"type": "ai-title", "aiTitle": "the ai title", "sessionId": "s1"},
            {"type": "agent-name", "agentName": "feat work", "sessionId": "s1"},
            {"type": "pr-link", "sessionId": "s1", "prNumber": 7},
        ])
        s = self.scan()["s1"]
        self.assertEqual(dict(s.branches), {"main": 1, "feat": 2})
        self.assertEqual(s.last_branch, "feat")
        self.assertEqual(s.title, "feat work")
        self.assertEqual(s.cwd, self.wt)  # the folder it's stored under
        self.assertEqual((s.started, s.active), ("2026-01-01T10:00:00Z", "2026-01-01T12:00:00Z"))
        self.assertEqual(s.prs, {7})

    def test_text_inside_content_is_not_a_field(self):
        quoted = '"gitBranch":"decoy","cwd":"/elsewhere"'
        self.fake.write(self.root, "s1", [msg(self.root, "main", "2026-01-01T10:00:00Z", text=quoted)])
        s = self.scan()["s1"]
        self.assertEqual(dict(s.branches), {"main": 1})
        self.assertEqual(s.cwds, [self.root])

    def test_other_repos_are_left_out(self):
        self.fake.write("/src/repo2", "other", [msg("/src/repo2", "main", "2026-01-01T10:00:00Z")])
        self.fake.write("/elsewhere", "far", [msg("/elsewhere", "main", "2026-01-01T10:00:00Z")])
        self.fake.write(self.root, "mine", [msg(self.root, "main", "2026-01-01T10:00:00Z")])
        self.assertEqual(set(self.scan()), {"mine"})

    def test_sibling_worktree_folder_counts(self):
        sib = "/src/repo-worktrees/x"
        self.fake.write(sib, "s1", [msg(sib, "x", "2026-01-01T10:00:00Z")])
        self.assertEqual(set(self.scan()), {"s1"})

    def test_reads_only_what_was_appended(self):
        path = self.fake.write(self.root, "s1", [msg(self.root, "main", "2026-01-01T10:00:00Z")])
        self.assertEqual(self.scan()["s1"].branches["main"], 1)
        with open(path, "a") as f:
            f.write(compact(msg(self.root, "feat", "2026-01-01T11:00:00Z")) + "\n")
            f.write('{"type":"user","gitBranch":"half')  # still being written
        s = self.scan()["s1"]
        self.assertEqual(dict(s.branches), {"main": 1, "feat": 1})
        with open(path, "a") as f:
            f.write('-done","cwd":"/src/repo","timestamp":"2026-01-01T12:00:00Z"}\n')
        self.assertEqual(self.scan()["s1"].branches["half-done"], 1)

    def test_live(self):
        self.fake.write(self.root, "s1", [msg(self.root, "main", "2026-01-01T10:00:00Z")])
        self.fake.write(self.root, "s2", [msg(self.root, "main", "2026-01-01T10:00:00Z")])
        self.fake.live("s1", os.getpid(), "busy")
        self.fake.live("s2", 2 ** 22 + 12345)  # no such process
        found = self.scan()
        self.assertEqual((found["s1"].live, found["s2"].live), ("busy", ""))

    def test_by_branch_order(self):
        self.fake.write(self.root, "left", [  # newest, but moved on to another branch
            msg(self.root, "feat", "2026-01-01T09:00:00Z"),
            msg(self.root, "other", "2026-01-03T10:00:00Z")])
        self.fake.write(self.root, "stayed", [msg(self.root, "feat", "2026-01-02T10:00:00Z")])
        self.fake.write(self.root, "old", [
            msg(self.root, "feat", "2026-01-02T11:00:00Z"),
            {"type": "continued-in", "sessionId": "old", "continuedInSessionId": "stayed"}])
        self.fake.write(self.root, "gone", [
            msg(self.root, "x", "2026-01-01T10:00:00Z"),
            {"type": "continued-in", "sessionId": "gone", "continuedInSessionId": "not-listed"}])
        self.fake.write(self.root, "via-pr", [msg(self.root, "main", "2026-01-01T08:00:00Z"),
                                              {"type": "pr-link", "sessionId": "via-pr", "prNumber": 3}])
        sessions = cs.scan(self.root, home=self.fake.home)
        by = cs.by_branch(sessions, {3: "feat"})
        # Ended on feat first, then the rest by recency; superseded last.
        self.assertEqual([s.id for s in by["feat"]], ["stayed", "left", "via-pr", "old"])
        self.assertEqual(cs.summary(by["feat"]), "stayed (+3)")
        # A continuation that isn't listed doesn't supersede.
        self.assertEqual(cs.superseded_ids(sessions), {"old"})

    def test_context_size_and_idle(self):
        def reply(tokens, ts, sidechain=False, text="ok"):
            return {"type": "assistant", "isSidechain": sidechain, "timestamp": ts, "cwd": self.root,
                    "gitBranch": "main", "message": {"content": text, "usage": {
                        "input_tokens": 4, "cache_creation_input_tokens": 10,
                        "cache_read_input_tokens": tokens - 1014, "output_tokens": 1000,
                        "iterations": [{"input_tokens": 1}]}}}
        self.fake.write(self.root, "s1", [
            reply(150_000, "2026-01-01T10:00:00Z"),
            reply(182_400, "2026-01-01T11:00:00Z",
                  text='quoting "usage":{"input_tokens":999999} in content'),
            reply(5_000, "2026-01-01T11:30:00Z", sidechain=True),  # a subagent's, not ours
        ])
        s = self.scan()["s1"]
        self.assertEqual(s.context, 182_400)
        self.assertEqual(cs.size_text(s.context), "182k")
        self.assertEqual(cs.size_text(0), "")
        now = 1767267000.0  # 2026-01-01T11:30:00Z
        self.assertEqual(cs.idle_text(s.active, now), "now")
        self.assertEqual(cs.idle_text(s.active, now + 59 * 60), "59m")
        self.assertEqual(cs.idle_text(s.active, now + 3 * 3600 + 5), "3h")
        self.assertEqual(cs.idle_text(s.active, now + 5 * 86400), "5d")
        self.assertEqual(cs.idle_text(""), "")

    def test_unreadable_lines_are_skipped(self):
        self.fake.write(self.root, "s1", ["not json", '{"type":"ai-title",', msg(self.root, "main", "2026-01-01T10:00:00Z")])
        self.assertEqual(dict(self.scan()["s1"].branches), {"main": 1})


class ProviderTest(unittest.TestCase):
    """The work table's claude columns and the claude_sessions table."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        base = os.path.realpath(cls.tmp.name)
        repo = os.path.join(base, "repo")
        os.makedirs(repo)
        git(repo, "init", "-b", "main")
        commit(repo, "readme")
        git(repo, "branch", "feat")
        git(repo, "branch", "quiet")
        wt = os.path.join(repo, ".claude", "worktrees", "feat")
        git(repo, "worktree", "add", wt, "feat")
        fake = FakeHome(base)
        fake.write(wt, "s-feat", [msg(repo, "main", "2026-01-01T10:00:00Z"),
                                  msg(wt, "feat", "2026-01-02T10:00:00Z"),
                                  {"type": "agent-name", "agentName": "feat work", "sessionId": "s-feat"}])
        fake.write(repo, "s-pr", [msg(repo, "main", "2026-01-01T09:00:00Z"),
                                  {"type": "pr-link", "sessionId": "s-pr", "prNumber": 9}])
        fake.live("s-feat", os.getpid(), "busy")
        cls.env = mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(fake.home)})
        cls.env.start()
        prs = {"quiet": [PullRequest(9, "open", "https://gh/pull/9")]}
        cls.patcher = mock.patch.object(GitWorkspaceProvider, "_fetch_prs", return_value=prs)
        cls.patcher.start()
        cls.p = GitWorkspaceProvider(f"worktrees://{repo}", "fixture", meta=MetaDb(Path(base)))
        cls.repo, cls.wt = repo, wt

    @classmethod
    def tearDownClass(cls):
        cls.patcher.stop()
        cls.env.stop()
        cls.p.engine.dispose()
        cls.tmp.cleanup()

    def work(self):
        page = self.p.get_page("work", "table", {}, None, 500)
        names = [c.name for c in page.columns]
        return {r[0]: dict(zip(names, r)) for r in page.rows}

    def test_work_columns(self):
        rows = self.work()
        self.assertEqual(rows["feat"]["claude"], "● feat work")
        self.assertEqual((rows["feat"]["claude_session"], rows["feat"]["claude_cwd"]), ("s-feat", self.wt))
        self.assertEqual(rows["feat"]["path"], self.wt)
        self.assertEqual(rows["feat"]["claude_size"], "")  # no replies in the fixture
        self.assertTrue(rows["feat"]["claude_idle"].endswith("d"))  # its last line is in 2026-01
        # Both sessions touched main; s-pr, which is still on it, comes
        # first (s-feat moved on). s-pr reaches quiet through its PR.
        self.assertEqual(rows["main"]["claude"], "s-pr (+1)")
        self.assertEqual(rows["quiet"]["claude_session"], "s-pr")
        self.assertEqual(rows["quiet"]["claude_cwd"], self.repo)

    def test_no_session_resumes_nowhere_but_starts_in_the_worktree(self):
        git(self.repo, "branch", "fresh")
        rows = self.work()
        self.assertEqual((rows["fresh"]["claude"], rows["fresh"]["claude_session"]), ("", ""))
        self.assertEqual(rows["fresh"]["claude_cwd"], "")  # no worktree either
        git(self.repo, "branch", "-D", "fresh")

    def test_sessions_table(self):
        self.assertIn("claude_sessions", self.p.list_tables())
        page = self.p.get_page("claude_sessions", "table", {}, None, 500)
        names = [c.name for c in page.columns]
        rows = {r[0]: dict(zip(names, r)) for r in page.rows}
        self.assertEqual(set(rows), {"s-feat", "s-pr"})
        self.assertEqual(rows["s-feat"]["branches"], "main, feat")
        self.assertEqual((rows["s-feat"]["branch"], rows["s-feat"]["live"]), ("feat", "busy"))
        self.assertIn("size", rows["s-feat"])
        self.assertTrue(rows["s-feat"]["idle"].endswith("d"))
        self.assertEqual(rows["s-pr"]["prs"], "#9")
        self.assertEqual(page.row_keys[0], RowKey(page.rows[0][0]))
        key = next(c for c in page.columns if c.primary_key)
        self.assertEqual(key.name, "session")
        self.assertIsNone(key.tree_parent)

    def test_sessions_table_has_no_branch_actions(self):
        self.assertFalse(self.p.supports_dev_servers("claude_sessions", "table"))
        self.assertFalse(self.p.can_open_row("claude_sessions", "table"))
        with self.assertRaises(ValueError):
            self.p.describe_delete_row("claude_sessions", "table", RowKey("s-feat"))
        self.assertTrue(self.p.supports_dev_servers("work", "table"))


if __name__ == "__main__":
    unittest.main()
