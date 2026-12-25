"""Tests for providers/git_workspace_provider.py (issue #29, phase 1).

    venv/bin/python3 -m unittest test_git_workspace

A fixture repo is built in a temp dir (a bare `origin`, a clone with
branches, a worktree, a dirty file); the GitHub PR fetch is faked, so
nothing touches the network.
"""
import os
import subprocess
import tempfile
import time
import unittest
from unittest import mock

from pathlib import Path

from meta_db import MetaDb
from providers.base import RowKey
from providers.git_workspace_provider import (
    Branch, GitWorkspaceProvider, PullRequest, count_blocked, derive_state, infer_parents,
    parse_github_remote, parse_worktrees, pick_pr, tree_order,
)
from providers.base import Column
from table_model import indent_tree, tree_depths, tree_prefixes

DAY = 86400
_REAL_FETCH_PRS = GitWorkspaceProvider._fetch_prs


def git(cwd, *args, date=None):
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    if date:
        env["GIT_AUTHOR_DATE"] = env["GIT_COMMITTER_DATE"] = date
    subprocess.run(["git", "-C", cwd, *args], check=True, capture_output=True, env=env)


def commit(cwd, name, date=None):
    with open(os.path.join(cwd, name), "w") as f:
        f.write(name)
    git(cwd, "add", name)
    git(cwd, "commit", "-m", name, date=date)


class DeriveStateTest(unittest.TestCase):
    now = 1_800_000_000

    def state(self, pr_state=None, is_default=False, age_days=1, **kw):
        b = Branch(name="b", updated=self.now - age_days * DAY, **kw)
        pr = PullRequest(1, pr_state, "u") if pr_state else None
        return derive_state(b, pr, is_default, self.now)

    def test_first_match_wins(self):
        self.assertEqual(self.state("merged", dirty=3), "merged")
        self.assertEqual(self.state("draft", dirty=3), "uncommitted")
        self.assertEqual(self.state("draft"), "draft")
        self.assertEqual(self.state("open"), "in review")
        self.assertEqual(self.state("closed"), "closed")
        self.assertEqual(self.state(upstream=True, ahead=2), "no PR")
        self.assertEqual(self.state(upstream=True, ahead=0), "no changes")
        self.assertEqual(self.state(ahead=5), "local only")
        self.assertEqual(self.state(is_default=True, dirty=4), "default branch")

    def test_stale_is_a_suffix(self):
        self.assertEqual(self.state("open", age_days=31), "in review · stale")
        self.assertEqual(self.state(ahead=1, age_days=40), "local only · stale")
        self.assertEqual(self.state("merged", age_days=90), "merged")


class ParsingTest(unittest.TestCase):

    def test_github_remote(self):
        for url in ("git@github.com:krewmarco/hgf2.git", "https://github.com/krewmarco/hgf2",
                    "https://x@github.com/krewmarco/hgf2.git", "ssh://git@github.com/krewmarco/hgf2.git"):
            self.assertEqual(parse_github_remote(url), ("krewmarco", "hgf2"), url)
        self.assertIsNone(parse_github_remote("/srv/git/repo.git"))
        self.assertIsNone(parse_github_remote("git@gitlab.com:a/b.git"))

    def test_worktrees(self):
        text = ("worktree /r\nHEAD 1\nbranch refs/heads/main\n\n"
                "worktree /r/wt\nHEAD 2\ndetached\n\n"
                "worktree /r/x\nHEAD 3\nbranch refs/heads/feat/x\nprunable gitdir file points to non-existent location\n")
        self.assertEqual(parse_worktrees(text), [("/r", "main"), ("/r/wt", None), ("/r/x", "feat/x")])

    def test_pick_pr_prefers_open(self):
        merged, opened = PullRequest(1, "merged", "a"), PullRequest(2, "draft", "b")
        self.assertIs(pick_pr([merged, opened]), opened)
        self.assertIs(pick_pr([merged, PullRequest(3, "closed", "c")]), merged)
        self.assertIsNone(pick_pr([]))


class FixtureRepoTest(unittest.TestCase):
    """origin (bare) <- clone with:
      main            pushed, the default branch
      feature/wt      pushed, 2 ahead, in a worktree with 1 dirty file, draft PR
      merged-squash   pushed, 1 ahead, PR merged (git can't tell: squash)
      pushed-no-pr    pushed, 1 ahead
      old-local       never pushed, committed 60 days ago
      remote-pr       only on origin, open PR
      remote-no-pr    only on origin, no PR -> not a row
    """

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        base = cls.tmp.name
        origin, repo = os.path.join(base, "origin.git"), os.path.join(base, "repo")
        git(base, "init", "--bare", "-b", "main", origin)
        git(base, "clone", origin, repo)
        git(repo, "checkout", "-b", "main")
        commit(repo, "readme")
        git(repo, "push", "-u", "origin", "main")
        for name, n in (("feature/wt", 2), ("merged-squash", 1), ("pushed-no-pr", 1),
                        ("remote-pr", 1), ("remote-no-pr", 1)):
            git(repo, "checkout", "-b", name, "main")
            for i in range(n):
                commit(repo, f"{name.replace('/', '-')}-{i}")
            git(repo, "push", "-u", "origin", name)
            git(repo, "checkout", "main")
        for name in ("remote-pr", "remote-no-pr"):
            git(repo, "branch", "-D", name)
        old = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(time.time() - 60 * DAY))
        git(repo, "checkout", "-b", "old-local", "main")
        commit(repo, "old", date=old)
        git(repo, "checkout", "main")
        wt = os.path.join(repo, ".claude", "worktrees", "wt")
        git(repo, "worktree", "add", wt, "feature/wt")
        with open(os.path.join(wt, "scratch.txt"), "w") as f:
            f.write("dirty")
        cls.repo, cls.wt = repo, wt

        prs = {
            "feature/wt": [PullRequest(53, "draft", "https://gh/pull/53")],
            "merged-squash": [PullRequest(40, "merged", "https://gh/pull/40")],
            "remote-pr": [PullRequest(58, "open", "https://gh/pull/58")],
        }
        cls.patcher = mock.patch.object(GitWorkspaceProvider, "_fetch_prs", return_value=prs)
        cls.patcher.start()
        # Connecting through a worktree finds the same root.
        cls.p = GitWorkspaceProvider(f"worktrees://{wt}", "fixture", meta=MetaDb(Path(base)))
        page = cls.p.get_page("work", "table", {}, None, 500)
        cls.names = [c.name for c in page.columns]
        cls.rows = {r[0]: r for r in page.rows}
        cls.views = {v: {r[0] for r in cls.p.get_page(v, "view", {}, None, 500).rows}
                     for v in cls.p.list_views()}

    @classmethod
    def tearDownClass(cls):
        cls.patcher.stop()
        cls.p.engine.dispose()
        cls.tmp.cleanup()

    def col(self, branch, column):
        return self.rows[branch][self.names.index(column)]

    def test_root_and_base(self):
        self.assertEqual(os.path.realpath(self.p.root), os.path.realpath(self.repo))
        self.assertEqual(self.p.base, "origin/main")

    def test_rows(self):
        self.assertEqual(set(self.rows), {"main", "feature/wt", "merged-squash", "pushed-no-pr",
                                          "old-local", "remote-pr"})

    def test_join(self):
        self.assertEqual(self.col("feature/wt", "worktree"), ".claude/worktrees/wt")
        self.assertEqual(self.col("main", "worktree"), ".")
        self.assertEqual(self.col("old-local", "worktree"), "")
        self.assertEqual((self.col("feature/wt", "pr"), self.col("feature/wt", "pr_state")), ("#53", "draft"))
        self.assertEqual((self.col("feature/wt", "ahead"), self.col("feature/wt", "behind")), (2, 0))
        self.assertEqual(self.col("feature/wt", "dirty"), 1)
        self.assertIsNone(self.col("old-local", "dirty"))
        self.assertEqual(self.col("remote-pr", "ahead"), 1)

    def test_states(self):
        expect = {
            "main": "default branch",
            "feature/wt": "uncommitted",
            "merged-squash": "merged",
            "pushed-no-pr": "no PR",
            "old-local": "local only · stale",
            "remote-pr": "in review",
        }
        self.assertEqual({b: self.col(b, "state") for b in expect}, expect)

    def test_views(self):
        self.assertEqual(self.views["with_worktree"], {"main", "feature/wt"})
        self.assertEqual(self.views["merged_cleanup"], {"merged-squash"})
        self.assertEqual(self.views["in_progress"],
                         {"feature/wt", "pushed-no-pr", "old-local", "remote-pr"})
        self.assertEqual(self.views["running"], set())

    def test_row_keys_and_open(self):
        page = self.p.get_page("with_worktree", "view", {}, None, 500)
        self.assertIn(RowKey("feature/wt"), page.row_keys)
        self.assertEqual(self.p.open_row("work", "table", RowKey("feature/wt")).value, "https://gh/pull/53")
        with self.assertRaises(ValueError):
            self.p.open_row("work", "table", RowKey("old-local"))

    def test_read_only(self):
        self.assertFalse(self.p.is_editable("table"))
        self.assertTrue(all(c.read_only for c in self.p.get_schema("work", "table")))
        with self.assertRaises(ValueError):
            self.p.update_cell("work", "table", RowKey("main"), "state", "x")

    def test_no_github_remote_means_no_prs(self):
        self.assertIsNone(self.p.github)
        self.assertEqual(_REAL_FETCH_PRS(self.p), {})


def _b(name, tip, *commits, updated=0):
    """A branch whose commits ahead of the base are its tip plus `commits`."""
    return Branch(name=name, tip=tip, commits=frozenset((tip, *commits)), updated=updated)


class StackInferenceTest(unittest.TestCase):

    def test_git_ancestry(self):
        branches = [Branch(name="main", tip="m", commits=frozenset()),
                    _b("a", "a1"), _b("b", "b1", "a1"), _b("c", "c1", "b1", "a1"),
                    _b("side", "s1"), _b("twin", "a1")]
        parents = infer_parents(branches, {}, "main")
        # c's nearest ancestor is b (more commits of its own than a); a and
        # twin share a tip, so neither is built on the other.
        self.assertEqual(parents, {"a": "", "b": "a", "c": "b", "side": "", "twin": ""})

    def test_open_pr_base_wins(self):
        branches = [_b("a", "a1"), _b("b", "b1", "a1"), _b("x", "x1")]
        prs = {"b": PullRequest(2, "open", "u", base="x"), "x": PullRequest(3, "draft", "u", base="main"),
               "a": PullRequest(1, "merged", "u", base="zzz")}
        self.assertEqual(infer_parents(branches, prs, "main"), {"a": "", "b": "x", "x": ""})

    def test_pr_cycle_is_cut(self):
        prs = {"a": PullRequest(1, "open", "u", base="b"), "b": PullRequest(2, "open", "u", base="a")}
        parents = infer_parents([_b("a", "a1"), _b("b", "b1")], prs, "main")
        self.assertEqual(sorted(parents.values()), ["", "a"])

    def test_tree_order_and_blocks(self):
        parents = {"a": "", "b": "a", "c": "b", "d": "a", "e": "", "f": "gone"}
        names = ["e", "d", "main", "c", "b", "a", "f"]  # newest first
        self.assertEqual(tree_order(names, parents, "main"), ["main", "e", "a", "d", "b", "c", "f"])
        blocks = count_blocked(parents, done={"d"})
        self.assertEqual((blocks["a"], blocks["b"], blocks["c"], blocks["e"]), (2, 1, 0, 0))


class TreeIndentTest(unittest.TestCase):

    def test_depths_follow_row_order(self):
        self.assertEqual(tree_depths(["main", "a", "b", "c", "d", "e"], ["", "", "a", "b", "a", ""]),
                         [0, 0, 1, 2, 1, 0])
        # Sorted apart from its parent, a child is flat, not misdrawn.
        self.assertEqual(tree_depths(["b", "a", "e"], ["a", "", ""]), [0, 0, 0])

    def test_prefixes(self):
        self.assertEqual(tree_prefixes([0, 1, 2, 1, 2, 0]),
                         ["", "├─ ", "│  └─ ", "└─ ", "   └─ ", ""])

    def test_indent_tree_uses_hidden_parent(self):
        columns = [Column("branch", "TEXT", tree_parent="parent"), Column("parent", "TEXT")]
        rows = [["a", ""], ["b", "a"]]
        shown = indent_tree(columns, rows, columns[:1], [["a"], ["b"]])
        self.assertEqual(shown, [["a"], ["└─ b"]])
        self.assertEqual(rows, [["a", ""], ["b", "a"]])  # untouched


class StackedFixtureTest(unittest.TestCase):
    """main <- s1 <- s2 <- s3, plus s2b also on s2, and solo on main."""

    def test_stack_in_the_table(self):
        with tempfile.TemporaryDirectory() as base:
            repo = os.path.join(base, "repo")
            git(base, "init", "-b", "main", repo)
            commit(repo, "readme")
            git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
            for name, frm in (("s1", "main"), ("s2", "s1"), ("s3", "s2"), ("s2b", "s2"), ("solo", "main")):
                git(repo, "checkout", "-q", "-b", name, frm)
                commit(repo, name)
            git(repo, "checkout", "-q", "main")
            with mock.patch.object(GitWorkspaceProvider, "_fetch_prs", return_value={}):
                p = GitWorkspaceProvider(f"worktrees://{repo}", "stack", meta=MetaDb(Path(base)))
                try:
                    page = p.get_page("work", "table", {}, None, 500)
                    stacked = {r[0] for r in p.get_page("stacked", "view", {}, None, 500).rows}
                finally:
                    p.engine.dispose()
        names = [c.name for c in page.columns]
        rows = [dict(zip(names, r)) for r in page.rows]
        self.assertEqual({r["branch"]: r["parent"] for r in rows},
                         {"main": "", "s1": "", "s2": "s1", "s3": "s2", "s2b": "s2", "solo": ""})
        order = [r["branch"] for r in rows]
        self.assertEqual(order[0], "main")
        i = order.index("s1")
        self.assertEqual(order[i:i + 2], ["s1", "s2"])
        self.assertEqual(set(order[i + 2:i + 4]), {"s3", "s2b"})
        blocks = {r["branch"]: r["blocks"] for r in rows}
        self.assertEqual((blocks["s1"], blocks["s2"], blocks["s3"], blocks["solo"]), (3, 2, 0, 0))
        self.assertEqual(stacked, {"s1", "s2", "s3", "s2b"})
        self.assertEqual(next(c for c in page.columns if c.name == "branch").tree_parent, "parent")


if __name__ == "__main__":
    unittest.main()
