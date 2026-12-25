"""Tests for the git workspace's worktree lifecycle (issue #29, phase 3):
`d`'s cleanup plan and its safety checks, and creating worktrees.

    venv/bin/python3 -m unittest test_worktree_cleanup

Each test builds a fresh repo with a bare `origin` in a temp dir; the merged
PRs are faked with real commit shas from that repo. No network.
"""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import dev_servers
from meta_db import MetaDb
from providers.base import RowKey
from providers.git_workspace_provider import GitWorkspaceProvider, PullRequest

SERVE = f"{sys.executable} -m http.server {{port}} --bind 127.0.0.1"


def git(cwd, *args) -> str:
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True,
                          text=True, env=env).stdout.strip()


def commit(cwd, name):
    Path(cwd, name).write_text(name)
    git(cwd, "add", name)
    git(cwd, "commit", "-m", name)
    return git(cwd, "rev-parse", "HEAD")


class Base(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        # Resolved: macOS's temp dir is a symlink (/var -> /private/var),
        # and git reports worktree paths resolved.
        base = base.resolve()
        self.origin, self.repo = base / "origin.git", base / "repo"
        git(base, "init", "--bare", "-b", "main", str(self.origin))
        git(base, "clone", str(self.origin), str(self.repo))
        git(self.repo, "checkout", "-b", "main")
        commit(self.repo, "readme")
        git(self.repo, "push", "-u", "origin", "main")
        self.meta = MetaDb(base)
        self.prs = {}

    def tearDown(self):
        if hasattr(self, "p"):
            for s in self.p.dev_servers.all():
                self.p.dev_servers.stop(s.worktree_path)
            self.p.engine.dispose()
        self.tmp.cleanup()

    def branch(self, name, pushed=True, worktree=False):
        """A branch one commit ahead of main; returns its tip."""
        git(self.repo, "checkout", "-q", "-b", name, "main")
        tip = commit(self.repo, name.replace("/", "-"))
        if pushed:
            git(self.repo, "push", "-q", "-u", "origin", name)
        git(self.repo, "checkout", "-q", "main")
        if worktree:
            git(self.repo, "worktree", "add", str(self.wt(name)), name)
        return tip

    def wt(self, name):
        return self.repo / ".claude" / "worktrees" / name.replace("/", "-")

    def merged(self, name, head, number=1):
        self.prs[name] = [PullRequest(number, "merged", f"https://gh/pull/{number}", "main", head)]

    def connect(self):
        with mock.patch.object(GitWorkspaceProvider, "_fetch_prs", lambda _self: self.prs):
            self.p = GitWorkspaceProvider(f"worktrees://{self.repo}", "t", meta=self.meta)
        self.p._fetch_prs = lambda: self.prs
        self.p.get_page("work", "table", {}, None, 500)
        return self.p

    def local_branches(self):
        return set(git(self.repo, "for-each-ref", "--format=%(refname:lstrip=2)", "refs/heads").split())

    def remote_branches(self):
        out = git(self.repo, "ls-remote", "--heads", "origin")
        return {line.split("refs/heads/")[1] for line in out.splitlines()}


class CleanupTest(Base):

    def test_merged_branch_is_cleaned_up_completely(self):
        tip = self.branch("feat/a", worktree=True)
        self.merged("feat/a", tip)
        p = self.connect()
        plan = p.plan_cleanup("feat/a")
        self.assertEqual(plan.steps(p.root),
                         ["remove worktree .claude/worktrees/feat-a", "delete local branch", "delete origin/feat/a"])
        self.assertIn("Clean up feat/a?", p.describe_delete_row("work", "table", RowKey("feat/a")))

        summary = p.delete_row("work", "table", RowKey("feat/a"))
        self.assertIn("deleted origin/feat/a", summary)
        self.assertFalse(self.wt("feat/a").exists())
        self.assertNotIn("feat/a", self.local_branches())
        self.assertNotIn("feat/a", self.remote_branches())
        rows = {r[0] for r in p.get_page("work", "table", {}, None, 500).rows}
        self.assertNotIn("feat/a", rows)

    def test_local_branch_behind_the_pr_head_is_contained(self):
        # Someone else pushed the PR's last commit; our copy is older.
        tip = self.branch("feat/a")
        git(self.repo, "checkout", "-q", "feat/a")
        head = commit(self.repo, "more")
        git(self.repo, "push", "-q", "origin", "feat/a")
        git(self.repo, "reset", "-q", "--hard", tip)
        git(self.repo, "checkout", "-q", "main")
        self.merged("feat/a", head)
        plan = self.connect().plan_cleanup("feat/a")
        self.assertTrue(plan.delete_local and plan.delete_remote)

    def test_commits_after_the_merge_refuse_everything(self):
        tip = self.branch("feat/a", worktree=True)
        self.merged("feat/a", tip)
        late = commit(self.wt("feat/a"), "after-merge")
        p = self.connect()
        with self.assertRaises(ValueError) as e:
            p.plan_cleanup("feat/a")
        self.assertIn("1 commit that isn't in merged PR #1", str(e.exception))
        self.assertIn(late[:7], str(e.exception))
        with self.assertRaises(ValueError):
            p.delete_row("work", "table", RowKey("feat/a"))
        self.assertTrue(self.wt("feat/a").exists())
        self.assertIn("feat/a", self.local_branches())

    def test_remote_with_extra_commits_refuses(self):
        tip = self.branch("feat/a")
        self.merged("feat/a", tip)
        git(self.repo, "checkout", "-q", "feat/a")
        commit(self.repo, "pushed-later")
        git(self.repo, "push", "-q", "origin", "feat/a")
        git(self.repo, "reset", "-q", "--hard", tip)
        git(self.repo, "checkout", "-q", "main")
        with self.assertRaisesRegex(ValueError, "origin/feat/a has 1 commit"):
            self.connect().plan_cleanup("feat/a")

    def test_remote_already_deleted_is_skipped(self):
        tip = self.branch("feat/a")
        self.merged("feat/a", tip)
        git(self.origin, "branch", "-D", "feat/a")  # GitHub's delete-on-merge
        p = self.connect()
        plan = p.plan_cleanup("feat/a")
        self.assertEqual(plan.steps(), ["delete local branch"])
        self.assertIn("already gone", plan.describe())
        p.cleanup("feat/a")
        self.assertNotIn("feat/a", self.local_branches())
        # Our stale refs/remotes copy went too.
        self.assertEqual(git(self.repo, "branch", "-r", "--list", "origin/feat/a"), "")

    def test_pr_head_missing_from_repo_asks_for_a_fetch(self):
        self.branch("feat/a")
        self.merged("feat/a", "f" * 40)
        with self.assertRaisesRegex(ValueError, "git fetch"):
            self.connect().plan_cleanup("feat/a")

    def test_unmerged_is_only_put_away(self):
        self.branch("feat/b", worktree=True)
        self.prs["feat/b"] = [PullRequest(2, "open", "u", "main", "x")]
        p = self.connect()
        plan = p.plan_cleanup("feat/b")
        self.assertEqual(plan.steps(), [f"remove worktree {self.wt('feat/b')}"])
        self.assertIn("Put feat/b away?", plan.describe())
        self.assertIn("kept", plan.describe())
        p.cleanup("feat/b")
        self.assertFalse(self.wt("feat/b").exists())
        self.assertIn("feat/b", self.local_branches())
        self.assertIn("feat/b", self.remote_branches())

    def test_unmerged_without_worktree_has_nothing_to_do(self):
        self.branch("feat/b", pushed=False)
        with self.assertRaisesRegex(ValueError, "nothing to do"):
            self.connect().plan_cleanup("feat/b")

    def test_uncommitted_changes_refuse_up_front(self):
        tip = self.branch("feat/a", worktree=True)
        self.merged("feat/a", tip)
        (self.wt("feat/a") / "scratch.txt").write_text("x")  # untracked counts
        with self.assertRaisesRegex(ValueError, "1 uncommitted change in .claude/worktrees/feat-a"):
            self.connect().plan_cleanup("feat/a")
        self.assertIn("feat/a", self.local_branches())

    def test_ignored_files_dont_block(self):
        Path(self.repo, ".gitignore").write_text("node_modules/\n")
        git(self.repo, "add", ".gitignore")
        git(self.repo, "commit", "-m", "ignore")
        git(self.repo, "push", "-q", "origin", "main")
        tip = self.branch("feat/a", worktree=True)
        self.merged("feat/a", tip)
        (self.wt("feat/a") / "node_modules").mkdir()
        (self.wt("feat/a") / "node_modules" / "x.js").write_text("x")
        self.connect().cleanup("feat/a")
        self.assertFalse(self.wt("feat/a").exists())

    def test_default_branch_and_main_checkout_refuse(self):
        self.branch("feat/a")
        p = self.connect()
        with self.assertRaisesRegex(ValueError, "default branch"):
            p.plan_cleanup("main")
        git(self.repo, "checkout", "-q", "feat/a")
        p.get_page("work", "table", {}, None, 500)
        with self.assertRaisesRegex(ValueError, "main checkout"):
            p.plan_cleanup("feat/a")

    def test_running_server_is_stopped_first(self):
        tip = self.branch("feat/a", worktree=True)
        self.merged("feat/a", tip)
        p = self.connect()
        target = p.dev_server_target("work", "table", RowKey("feat/a"))
        settings = dev_servers.Settings(serve_command=SERVE, port_base=18600, exclude_ports=(), ready_timeout=15)
        server = p.dev_servers.start(target, settings)
        self.assertEqual(server.status, "running")
        p.get_page("work", "table", {}, None, 500)
        self.assertEqual(p.plan_cleanup("feat/a").steps(p.root)[0], "stop dev server (:18600)")
        summary = p.cleanup("feat/a")
        self.assertTrue(summary.startswith("feat/a: stopped its dev server"))
        self.assertFalse(dev_servers.group_alive(server.pid, server.pgid)[0])
        self.assertIsNone(p.dev_servers.get(target.worktree_path))

    def test_a_failing_step_reports_what_was_done(self):
        tip = self.branch("feat/a", worktree=True)
        self.merged("feat/a", tip)
        p = self.connect()
        real = p._git

        def fail_branch_delete(cwd, *args):
            if args[:2] == ("branch", "-D"):
                raise RuntimeError("git branch: boom")
            return real(cwd, *args)
        p._git = fail_branch_delete
        with self.assertRaisesRegex(RuntimeError, "feat/a: removed its worktree; then git branch: boom"):
            p.cleanup("feat/a")
        self.assertIn("feat/a", self.remote_branches())  # stopped before the push


class CreateWorktreeTest(Base):

    def test_next_to_the_other_worktrees(self):
        self.branch("feat/a", worktree=True)
        self.branch("feat/b")
        p = self.connect()
        path = p.suggest_worktree_path("feat/b")
        self.assertEqual(path, str(self.wt("feat/b")))
        self.assertTrue(p.can_create_worktree("feat/b"))
        self.assertFalse(p.can_create_worktree("feat/a"))
        p.create_worktree("feat/b", path)
        self.assertEqual(git(self.wt("feat/b"), "branch", "--show-current"), "feat/b")
        # The provider knows at once, for a dev server start right after.
        self.assertEqual(p.dev_server_target("work", "table", RowKey("feat/b")).worktree_path, path)

    def test_detached_worktrees_elsewhere_are_ignored(self):
        # branch-review's throwaway copies live in $TMPDIR, detached.
        self.branch("feat/a", worktree=True)
        self.branch("feat/b")
        review = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, review, True)
        git(self.repo, "worktree", "add", "--detach", os.path.join(review, "copy"), "feat/a")
        p = self.connect()
        self.assertEqual(p.suggest_worktree_path("feat/b"), str(self.wt("feat/b")))

    def test_outside_the_repo_when_there_are_none(self):
        self.branch("feat/b")
        p = self.connect()
        self.assertEqual(p.suggest_worktree_path("feat/b"), f"{p.root}-worktrees/feat-b")

    def test_remote_only_branch_gets_a_tracking_branch(self):
        self.branch("feat/c")
        git(self.repo, "branch", "-D", "feat/c")
        self.prs["feat/c"] = [PullRequest(3, "open", "u", "main", "x")]
        p = self.connect()
        path = p.create_worktree("feat/c", str(self.wt("feat/c")))
        self.assertEqual(git(path, "rev-parse", "--abbrev-ref", "@{upstream}"), "origin/feat/c")

    def test_refuses_an_existing_folder(self):
        self.branch("feat/b")
        p = self.connect()
        os.makedirs(self.wt("feat/b"))
        with self.assertRaisesRegex(ValueError, "already exists"):
            p.create_worktree("feat/b", str(self.wt("feat/b")))


if __name__ == "__main__":
    unittest.main()
