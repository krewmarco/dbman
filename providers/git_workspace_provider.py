"""Git workspace provider: a local repository's work in progress as one table,
one row per branch, joining its worktree, its GitHub PR and a derived state.
Issue #29, phase 1 (read-only). See CLAUDE.md for the architecture writeup.

    ./dbman worktrees:///Users/ball/dev/hgf2 --name hgf2-work

Answering "what's in flight here" otherwise takes `git worktree list`,
`git for-each-ref` and `gh pr list` joined by hand. Like CsvProvider, the
joined rows go into an in-memory SQLite database, so this is a
SqlAlchemyProvider: filters, sort, `/` search, SQL mode and the saved views
(plain SQL views over `work`) are all inherited.

Dev servers (phase 2): `server`/`server_status` join dev_servers.py's
registry on the worktree path, reconciled on every refresh, and `space`
opens a running server before the PR. Starting/stopping is
table_actions.py's, through dev_server_target().

Freshness: the git half is local and fast, so every first-page load rescans
it (paging forward reads the same snapshot). The PR half is the only network
round trip, so it's cached for PR_CACHE_SECONDS; `r` drops that cache
(Provider.reload). Without a GitHub remote or a token, the PR columns stay
empty and nothing else changes.

E2E (phase 4): `e2e` is the worktree's latest test run from e2e.py
(running / passed / failed), started from the command palette.

Cleanup (phase 3): `d` on a row stops its dev server and removes its
worktree, and on a merged row also deletes the local and origin branches -
but only when every commit on them is in the merged PR (see plan_cleanup).
A worktree can be created for a row from the command palette.

Claude sessions: `claude` names the Claude Code conversations that worked
on each branch (claude_sessions.py reads them from ~/.claude), with the
best one's id and resume directory beside it for a row command to launch;
the `claude_sessions` table lists every session, one row each.

Stacks: `parent` is the branch this one is built on (infer_parents), rows
are stored in tree order (tree_order), and `branch` declares
Column.tree_parent so the grid indents each branch under its parent.
`blocks` counts the unfinished branches stacked on top of one: the bottom
of a tall stack is what to land first.
"""
import os
import re
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from sqlalchemy.pool import StaticPool

import claude_sessions
import dev_servers
import e2e

from .base import Column, ColumnOption, RowKey, RowPage
from .sqlalchemy_provider import SqlAlchemyProvider

SCHEME = "worktrees://"
WORK_TABLE = "work"
SESSIONS_TABLE = "claude_sessions"
PR_CACHE_SECONDS = 60
STALE_DAYS = 30
STALE_SUFFIX = " · stale"
_PR_PAGE = 100
_PR_LIMIT = 300  # most recently updated PRs considered, besides every open one

# (name, SQLite type). `branch` is the key: one row per branch.
_COLUMNS = [
    ("branch", "TEXT PRIMARY KEY"),
    ("parent", "TEXT"),
    ("worktree", "TEXT"),
    ("pr", "TEXT"),
    ("pr_state", "TEXT"),
    ("ahead", "INTEGER"),
    ("behind", "INTEGER"),
    ("dirty", "INTEGER"),
    ("updated", "TEXT"),
    ("state", "TEXT"),
    ("blocks", "INTEGER"),
    ("server", "TEXT"),
    ("server_status", "TEXT"),
    ("e2e", "TEXT"),
    # The branch's Claude Code sessions (claude_sessions.summary), and the
    # best one's id and resume directory - for a row command, which reads
    # hidden columns too. With no session, claude_cwd is the worktree, so
    # the same command can start one there.
    ("claude", "TEXT"),
    ("claude_size", "TEXT"),  # the best session's context ("182k" tokens)
    ("claude_idle", "TEXT"),  # since its last activity ("3h")
    ("claude_session", "TEXT"),
    ("claude_cwd", "TEXT"),
    ("path", "TEXT"),  # the worktree, absolute ("worktree" is relative to the root)
]

# One row per Claude Code session run in the repo or its worktrees.
_SESSION_COLUMNS = [
    ("session", "TEXT PRIMARY KEY"),
    ("title", "TEXT"),
    ("live", "TEXT"),       # status of a running claude for it, else ""
    ("size", "TEXT"),       # context a resume re-reads, in tokens ("182k")
    ("idle", "TEXT"),       # since its last activity ("3h")
    ("branch", "TEXT"),     # the branch it was last on
    ("branches", "TEXT"),   # every branch it touched, most lines first
    ("prs", "TEXT"),        # PRs it linked
    ("started", "TEXT"),
    ("active", "TEXT"),
    ("continued_in", "TEXT"),
    ("cwd", "TEXT"),        # where `claude --resume` finds it
]

LIVE_OPTIONS = (
    ColumnOption("busy", "yellow"),
    ColumnOption("idle", "green"),
    ColumnOption("running", "green"),
)

SERVER_STATUS_OPTIONS = (
    ColumnOption(dev_servers.INSTALLING, "yellow"),
    ColumnOption(dev_servers.STARTING, "yellow"),
    ColumnOption(dev_servers.RUNNING, "green"),
    ColumnOption("exited", "red"),
    ColumnOption("timed out", "red"),
)

PR_STATE_OPTIONS = (
    ColumnOption("draft", "gray"),
    ColumnOption("open", "green"),
    ColumnOption("merged", "purple"),
    ColumnOption("closed", "red"),
)

# Base states in derivation order, with their colors (cell_render.OPTION_STYLES
# names). Each also exists with the stale suffix; see _state_options.
_STATE_COLORS = {
    "merged": "dim",
    "uncommitted": "orange",
    "draft": "gray",
    "in review": "green",
    "closed": "red",
    "no PR": "blue",
    "local only": "default",
    "no changes": "default",
    "default branch": "default",
}


def _state_options() -> tuple:
    opts = [ColumnOption(name, color) for name, color in _STATE_COLORS.items()]
    for name, color in _STATE_COLORS.items():
        if name in ("merged", "default branch"):
            continue  # never suffixed, see derive_state
        # The don't-delete-this warning outranks staleness.
        opts.append(ColumnOption(name + STALE_SUFFIX, color if name == "uncommitted" else "dim_italic"))
    return tuple(opts)


STATE_OPTIONS = _state_options()

# name -> (SQL body, description).
_VIEWS = {
    "in_progress": (
        "SELECT * FROM work WHERE state NOT IN ('merged', 'default branch')",
        "Everything not merged, minus the default branch",
    ),
    "with_worktree": (
        "SELECT * FROM work WHERE worktree != ''",
        "Branches checked out in a worktree",
    ),
    "merged_cleanup": (
        "SELECT * FROM work WHERE pr_state = 'merged'",
        "PR merged, but the branch (or its worktree) still exists: the cleanup list",
    ),
    "stacked": (
        "SELECT * FROM work WHERE parent != '' OR blocks > 0",
        "Branches built on another branch, and the branches they're built on",
    ),
    "running": (
        "SELECT * FROM work WHERE server_status IN ('installing', 'starting', 'running')",
        "Branches with a dev server up or on its way",
    ),
}


@dataclass
class Branch:
    """One row's git facts, before the PR join."""
    name: str
    worktree: str = ""        # relative to the repo root; "" if none
    worktree_path: Optional[str] = None
    upstream: bool = False    # has a live upstream (not [gone])
    remote_only: bool = False  # origin/<name> with no local branch
    ahead: Optional[int] = None
    behind: Optional[int] = None
    dirty: Optional[int] = None
    updated: Optional[int] = None  # committer date of the tip, unix seconds
    tip: str = ""             # commit sha
    # Shas of the commits ahead of the base (None: no base to count from).
    commits: Optional[frozenset] = None


@dataclass
class CleanupPlan:
    """What `d` will do to one branch, in order (GitWorkspaceProvider.plan_cleanup)."""
    branch: str
    merged: bool = False
    server: Optional[object] = None      # dev_servers.Server to stop
    worktree_path: Optional[str] = None  # worktree to remove
    delete_local: bool = False
    delete_remote: bool = False
    forget_remote_ref: bool = False      # origin already deleted it; drop the stale ref

    def steps(self, root: str = "") -> list:
        out = []
        if self.server:
            port = f" (:{self.server.port})" if self.server.port else ""
            out.append(f"stop dev server{port}")
        if self.worktree_path:
            shown = os.path.relpath(self.worktree_path, root) if root else self.worktree_path
            out.append(f"remove worktree {shown}")
        if self.delete_local:
            out.append("delete local branch")
        if self.delete_remote:
            out.append(f"delete origin/{self.branch}")
        return out

    def describe(self, root: str = "") -> str:
        lines = [f"Clean up {self.branch}?" if self.merged else f"Put {self.branch} away?"]
        lines += [f"  • {s}" for s in self.steps(root)]
        if not self.merged:
            lines.append("Its branches are kept: it isn't merged.")
        elif not self.delete_remote:
            lines.append(f"origin/{self.branch} is already gone.")
        return "\n".join(lines)


@dataclass
class PullRequest:
    number: int
    state: str  # draft | open | merged | closed
    url: str
    base: str = ""  # baseRefName: the branch it merges into
    head: str = ""  # headRefOid: the PR's last commit (for a merged PR, what was merged)


def derive_state(branch: Branch, pr: Optional[PullRequest], is_default: bool, now: float) -> str:
    """First match wins. `merged` has to come from the PR, not git: a
    squash-merged branch never looks merged to `git branch --merged`."""
    if is_default:
        return "default branch"
    if pr and pr.state == "merged":
        return "merged"
    if branch.dirty:
        state = "uncommitted"
    elif pr and pr.state == "draft":
        state = "draft"
    elif pr and pr.state == "open":
        state = "in review"
    elif pr and pr.state == "closed":
        state = "closed"
    elif not branch.upstream and not branch.remote_only:
        state = "local only"
    elif branch.ahead:
        state = "no PR"
    else:
        state = "no changes"
    if branch.updated is not None and now - branch.updated > STALE_DAYS * 86400:
        state += STALE_SUFFIX
    return state


def infer_parents(branches: list, prs: dict, default: Optional[str]) -> dict:
    """branch name -> the branch it's built on, "" for one built on the
    default branch (or on nothing we can tell).

    An open PR's base wins: it's what the author declared, and GitHub keeps
    it right after a squash merge (the child is retargeted), where git
    ancestry goes wrong. Otherwise git: the nearest other branch whose tip is
    among this branch's commits ahead of the base, nearest meaning the one
    with the most commits of its own. Branches sharing a tip are siblings,
    not parent and child, since neither is built on the other.

    `prs` is branch name -> its picked PullRequest (or None). Cycles (two
    PRs based on each other) are cut where they close."""
    by_tip: dict = {}
    for b in branches:
        if b.tip and b.commits:
            by_tip.setdefault(b.tip, []).append(b)
    parents = {}
    for b in branches:
        if b.name == default:
            continue
        pr = prs.get(b.name)
        if pr and pr.state in ("open", "draft") and pr.base:
            parents[b.name] = "" if pr.base == default else pr.base
            continue
        best = None
        for sha in b.commits or ():
            if sha == b.tip:
                continue
            for c in by_tip.get(sha, ()):
                if c.name == default or c.tip == b.tip:
                    continue
                if best is None or (len(c.commits), best.name) > (len(best.commits), c.name):
                    best = c
        parents[b.name] = best.name if best else ""
    for name in parents:
        seen = {name}
        node = parents[name]
        while node:
            if node in seen:
                parents[name] = ""  # cut the loop here
                break
            seen.add(node)
            node = parents.get(node, "")
    return parents


def tree_order(names: list, parents: dict, default: Optional[str]) -> list:
    """`names` (already in sibling order, newest first) depth-first: the
    default branch, then each stack's root followed by what's built on it.
    A parent that isn't a row (a PR based on a branch with no row here)
    makes its children roots."""
    present = set(names)
    children: dict = {}
    roots = []
    for n in names:
        p = parents.get(n, "")
        if p and p in present:
            children.setdefault(p, []).append(n)
        else:
            roots.append(n)
    roots.sort(key=lambda n: n != default)  # stable: keeps newest-first
    out = []

    def walk(n):
        out.append(n)
        for c in children.get(n, ()):
            walk(c)
    for r in roots:
        walk(r)
    return out


def count_blocked(parents: dict, done: set) -> dict:
    """branch -> how many branches stacked above it (transitively) are
    still unfinished, i.e. not in `done`."""
    blocks = {n: 0 for n in parents}
    for n in parents:
        if n in done:
            continue
        p, seen = parents.get(n, ""), {n}
        while p and p not in seen:
            seen.add(p)
            blocks[p] = blocks.get(p, 0) + 1
            p = parents.get(p, "")
    return blocks


def parse_github_remote(url: str) -> Optional[tuple]:
    """(owner, repo) for a github.com remote in ssh or https form, else None."""
    m = re.match(r"^(?:git@github\.com:|ssh://git@github\.com/|https?://(?:[^@/]+@)?github\.com/)"
                 r"([^/]+)/([^/]+?)(?:\.git)?/?$", url.strip())
    return (m.group(1), m.group(2)) if m else None


def _local_time(iso: str) -> str:
    """A session line's UTC timestamp as local `YYYY-MM-DD HH:MM`, like `updated`."""
    if not iso:
        return ""
    try:
        return datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone().strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return iso


def parse_worktrees(porcelain: str) -> list:
    """`git worktree list --porcelain` -> [(path, branch or None)]."""
    out = []
    for block in porcelain.strip().split("\n\n"):
        path, branch = None, None
        for line in block.splitlines():
            if line.startswith("worktree "):
                path = line[len("worktree "):]
            elif line.startswith("branch refs/heads/"):
                branch = line[len("branch refs/heads/"):]
        if path:
            out.append((path, branch))
    return out


def pick_pr(prs: list) -> Optional[PullRequest]:
    """A branch's PR when it has several (reopened under a new number, say):
    an open one, else the most recently updated - `prs` is in that order."""
    for pr in prs:
        if pr.state in ("open", "draft"):
            return pr
    return prs[0] if prs else None


def _pr_state(node) -> str:
    if node.get("state") == "MERGED":
        return "merged"
    if node.get("state") == "CLOSED":
        return "closed"
    return "draft" if node.get("isDraft") else "open"


_PR_FIELDS = "number headRefName baseRefName headRefOid state isDraft url isCrossRepository"
_PR_QUERY = f"""
query($o: String!, $n: String!, $after: String) {{
  repository(owner: $o, name: $n) {{
    open: pullRequests(states: OPEN, first: {_PR_PAGE}) {{ nodes {{ {_PR_FIELDS} }} }}
    recent: pullRequests(first: {_PR_PAGE}, after: $after, orderBy: {{field: UPDATED_AT, direction: DESC}}) {{
      pageInfo {{ hasNextPage endCursor }}
      nodes {{ {_PR_FIELDS} }}
    }}
  }}
}}
"""


class GitWorkspaceProvider(SqlAlchemyProvider):

    def __init__(self, db_url: str, name: Optional[str] = None, meta=None):
        super().__init__(
            "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False},
        )
        self.db_url = db_url
        path = os.path.abspath(os.path.expanduser(db_url[len(SCHEME):] or "."))
        if not os.path.isdir(path):
            raise ValueError(f"not a directory: {path}")
        # Any worktree of the repo works: the main worktree (first in
        # `git worktree list`) is the root everything is shown relative to.
        try:
            self._git(path, "rev-parse", "--git-common-dir")
        except RuntimeError:
            raise ValueError(f"not a git repository: {path}")
        self.root = parse_worktrees(self._git(path, "worktree", "list", "--porcelain"))[0][0]
        self.base = self._find_base()
        # Dev server settings and the registry are keyed by the saved
        # connection name, like CsvProvider's directory list.
        self.connection_name = name or Path(self.root).name
        self.dev_servers = dev_servers.DevServers(meta)
        try:
            self.dev_servers.ensure_settings(self.connection_name, self.root)
        except Exception:
            pass  # an unwritable dbman.sqlite costs the server actions, not the table

        remote = self._git_or_none("remote", "get-url", "origin")
        self.github = parse_github_remote(remote) if remote else None
        self._token = None  # resolved on first PR fetch
        self.pr_error: Optional[str] = None
        self._prs: dict = {}
        self._prs_at: Optional[float] = None
        self._pr_urls: dict = {}
        self._worktrees: dict = {}  # branch -> absolute worktree path
        self._servers: dict = {}    # branch -> dev_servers.Server
        self._branches: dict = {}   # branch -> Branch, from the last refresh
        self._picked: dict = {}     # branch -> its PullRequest or None
        self.sessions_error: Optional[str] = None

        self.capabilities = replace(
            self.capabilities,
            # Read-only in phase 1, and anything defined here would live only
            # in memory and vanish on restart.
            create_definition=False, create_table=False, delete_item=False,
            truncate_column=False, diagram=False, lookup_plugin=False,
            add_row=False,
            delete_row=True,  # d: put a branch away / clean it up, see plan_cleanup
            open_in_browser=True,  # space on a row opens its server, else its PR
        )
        for table, columns in ((WORK_TABLE, _COLUMNS), (SESSIONS_TABLE, _SESSION_COLUMNS)):
            cols = ", ".join(f'"{n}" {t}' for n, t in columns)
            self._execute(f"CREATE TABLE {table} ({cols})")
        for name, (body, _) in _VIEWS.items():
            self._execute(f"CREATE VIEW {name} AS {body}")
        self.refresh()

    # ---- git ----

    @staticmethod
    def _git(cwd: str, *args) -> str:
        try:
            out = subprocess.run(
                ["git", "-C", cwd, *args], capture_output=True, text=True, timeout=30,
            )
        except (OSError, subprocess.SubprocessError) as e:
            raise RuntimeError(f"git {args[0]}: {e}")
        if out.returncode != 0:
            raise RuntimeError(f"git {args[0]}: {out.stderr.strip()}")
        return out.stdout

    def _git_or_none(self, *args) -> Optional[str]:
        try:
            return self._git(self.root, *args).strip()
        except RuntimeError:
            return None

    def _find_base(self) -> Optional[str]:
        """What ahead/behind count against: origin's HEAD, else the usual
        names, remote before local."""
        head = self._git_or_none("symbolic-ref", "--short", "refs/remotes/origin/HEAD")
        candidates = [head] if head else []
        candidates += ["origin/main", "origin/master", "main", "master"]
        for ref in candidates:
            if self._git_or_none("rev-parse", "--verify", "--quiet", ref) is not None:
                return ref
        return None

    @property
    def default_branch(self) -> Optional[str]:
        return self.base.split("/", 1)[1] if self.base and self.base.startswith("origin/") else self.base

    def scan_branches(self, open_pr_branches=()) -> list:
        """Every local branch, plus origin branches with an open PR and no
        local checkout."""
        local = {}
        fmt = "%(refname:lstrip=2)\t%(upstream:short)\t%(upstream:track)\t%(committerdate:unix)\t%(objectname)"
        for line in self._git(self.root, "for-each-ref", f"--format={fmt}", "refs/heads").splitlines():
            name, upstream, track, date, tip = line.split("\t")
            local[name] = Branch(
                name=name, upstream=bool(upstream) and track != "[gone]",
                updated=int(date) if date else None, tip=tip,
            )
        remote = {}
        fmt = "%(refname:lstrip=3)\t%(committerdate:unix)\t%(objectname)"
        for line in self._git(self.root, "for-each-ref", f"--format={fmt}", "refs/remotes/origin").splitlines():
            name, date, tip = line.split("\t")
            if name != "HEAD" and name not in local and name in open_pr_branches:
                remote[name] = Branch(name=name, remote_only=True, updated=int(date) if date else None, tip=tip)

        root = Path(self.root)
        for path, branch in parse_worktrees(self._git(self.root, "worktree", "list", "--porcelain")):
            if branch in local:
                try:
                    rel = os.path.relpath(path, root)
                except ValueError:
                    rel = path
                local[branch].worktree = rel
                local[branch].worktree_path = path

        branches = list(local.values()) + list(remote.values())
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(self._fill_counts, branches))
        return branches

    def _fill_counts(self, b: Branch) -> None:
        ref = f"refs/remotes/origin/{b.name}" if b.remote_only else f"refs/heads/{b.name}"
        if self.base:
            # The ahead side's shas, not just a count: infer_parents finds
            # what a branch is built on among them. Still one call.
            try:
                out = self._git(self.root, "rev-list", "--left-right", f"{self.base}...{ref}")
            except RuntimeError:
                pass
            else:
                lines = out.split()
                commits = frozenset(line[1:] for line in lines if line.startswith(">"))
                b.ahead, b.behind, b.commits = len(commits), len(lines) - len(commits), commits
        if b.worktree_path and os.path.isdir(b.worktree_path):
            try:
                status = self._git(b.worktree_path, "status", "--porcelain")
                b.dirty = len(status.splitlines())
            except RuntimeError:
                pass

    # ---- GitHub ----

    def _fetch_prs(self) -> dict:
        """headRefName -> [PullRequest], open ones and the most recently
        updated, newest first. Cached; a failed fetch keeps the last data
        and records why in pr_error (shown in the definition pane)."""
        if not self.github:
            return {}
        if self._prs_at is not None and time.time() - self._prs_at < PR_CACHE_SECONDS:
            return self._prs
        self._prs_at = time.time()  # also after a failure: don't retry every load
        try:
            import requests  # lazy, as for the other HTTP providers
            from .github_provider import _resolve_token
            if self._token is None:
                self._token = _resolve_token(None)
            owner, repo = self.github
            nodes, after, seen = [], None, 0
            while True:
                resp = requests.post(
                    "https://api.github.com/graphql",
                    json={"query": _PR_QUERY, "variables": {"o": owner, "n": repo, "after": after}},
                    headers={"Authorization": f"Bearer {self._token}"},
                    timeout=15,
                )
                resp.raise_for_status()
                body = resp.json()
                if body.get("errors"):
                    raise RuntimeError("; ".join(e.get("message", "?") for e in body["errors"]))
                repo_data = body["data"]["repository"]
                if repo_data is None:
                    raise RuntimeError(f"{owner}/{repo} not found, or the token can't see it")
                if after is None:
                    nodes += repo_data["open"]["nodes"]
                recent = repo_data["recent"]
                nodes += recent["nodes"]
                seen += len(recent["nodes"])
                if not recent["pageInfo"]["hasNextPage"] or seen >= _PR_LIMIT:
                    break
                after = recent["pageInfo"]["endCursor"]
        except Exception as e:  # network, auth, no token: PR columns just stay as they were
            self.pr_error = str(e)
            return self._prs
        prs: dict = {}
        numbers = set()
        for node in nodes:
            # A fork's branch of the same name isn't this repo's branch.
            if not node or node.get("isCrossRepository") or node["number"] in numbers:
                continue
            numbers.add(node["number"])
            prs.setdefault(node["headRefName"], []).append(
                PullRequest(node["number"], _pr_state(node), node["url"], node.get("baseRefName") or "",
                            node.get("headRefOid") or ""))
        # `open` came first in `nodes`; pick_pr wants newest-first among the
        # rest, which `recent` already is.
        self._prs, self.pr_error = prs, None
        return prs

    # ---- the table ----

    def reload(self) -> None:
        self._prs_at = None

    def refresh(self) -> None:
        prs = self._fetch_prs()
        open_branches = {name for name, items in prs.items() if any(p.state in ("open", "draft") for p in items)}
        branches = self.scan_branches(open_branches)
        try:
            servers = {s.worktree_path: s for s in self.dev_servers.reconcile()}
            open_path = self.dev_servers.settings(self.connection_name).open_path
        except Exception:
            servers, open_path = {}, ""
        now = time.time()
        default = self.default_branch
        picked = {b.name: pick_pr(prs.get(b.name, [])) for b in branches}
        sessions = self._scan_sessions(branches)
        pr_branches = {pr.number: name for name, items in prs.items() for pr in items}
        claude_by_branch = claude_sessions.by_branch(sessions, pr_branches)
        parents = infer_parents(branches, picked, default)
        rows, urls, worktrees, by_branch = [], {}, {}, {}
        for b in branches:
            server = servers.get(b.worktree_path) if b.worktree_path else None
            if b.worktree_path:
                worktrees[b.name] = b.worktree_path
            if server:
                by_branch[b.name] = server
            pr = picked[b.name]
            if pr:
                urls[b.name] = pr.url
            updated = (datetime.fromtimestamp(b.updated).strftime("%Y-%m-%d %H:%M")
                       if b.updated is not None else "")
            rows.append((
                b.name, parents.get(b.name, ""), b.worktree,
                f"#{pr.number}" if pr else "", pr.state if pr else "",
                b.ahead, b.behind, b.dirty, updated,
                derive_state(b, pr, b.name == default and not b.remote_only, now),
                None,  # blocks, filled in below once every state is known
                # The url only while it answers (a dead link is worse than
                # none), and the one opening it leads to, open_path included:
                # `o` and `y` on the cell must agree with space on the row.
                dev_servers.open_url(server.url, open_path)
                if server and server.status == dev_servers.RUNNING else "",
                server.status if server else "",
                self._e2e_status(b.worktree_path),
                *self._claude_cells(claude_by_branch.get(b.name, []), b.worktree_path, now),
                b.worktree_path or "",
            ))
        # Newest activity first among siblings, then depth-first so each
        # branch sits right under the one it's built on (the grid's tree
        # indent needs exactly that order). No ORDER BY anywhere means rowid
        # order, i.e. this one, until the user sorts.
        names = [n for n, _ in _COLUMNS]
        i_updated, i_state, i_blocks = names.index("updated"), names.index("state"), names.index("blocks")
        rows.sort(key=lambda r: r[i_updated], reverse=True)
        done = {r[0] for r in rows if r[i_state].split(STALE_SUFFIX)[0] in ("merged", "closed")}
        blocks = count_blocked(parents, done)
        by_name = {r[0]: r for r in rows}
        rows = [by_name[n][:i_blocks] + (blocks.get(n, 0),) + by_name[n][i_blocks + 1:]
                for n in tree_order(list(by_name), parents, default)]
        with self.engine.begin() as conn:
            conn.exec_driver_sql(f"DELETE FROM {WORK_TABLE}")
            if rows:
                marks = ", ".join("?" for _ in _COLUMNS)
                conn.exec_driver_sql(f"INSERT INTO {WORK_TABLE} VALUES ({marks})", rows)
            conn.exec_driver_sql(f"DELETE FROM {SESSIONS_TABLE}")
            session_rows = self._session_rows(sessions, now)
            if session_rows:
                marks = ", ".join("?" for _ in _SESSION_COLUMNS)
                conn.exec_driver_sql(f"INSERT INTO {SESSIONS_TABLE} VALUES ({marks})", session_rows)
        self._pr_urls = urls
        self._worktrees = worktrees
        self._servers = by_branch
        self._branches = {b.name: b for b in branches}
        self._picked = picked

    def _scan_sessions(self, branches: list) -> list:
        """This repo's Claude Code sessions; none (and the reason, for the
        definition pane) if ~/.claude can't be read - never a failed load."""
        try:
            sessions = claude_sessions.scan(self.root, [b.worktree_path for b in branches])
            self.sessions_error = None
            return sessions
        except Exception as e:
            self.sessions_error = str(e)
            return []

    @staticmethod
    def _claude_cells(items: list, worktree_path: Optional[str], now: float) -> tuple:
        """(claude, claude_size, claude_idle, claude_session, claude_cwd)
        for a branch's row."""
        if not items:
            return "", "", "", "", worktree_path or ""
        best = items[0]
        return (claude_sessions.summary(items), claude_sessions.size_text(best.context),
                claude_sessions.idle_text(best.active, now), best.id, best.cwd)

    @staticmethod
    def _session_rows(sessions: list, now: float) -> list:
        superseded = claude_sessions.superseded_ids(sessions)
        rows = []
        for s in sessions:
            rows.append((
                s.id, s.title, s.live,
                claude_sessions.size_text(s.context), claude_sessions.idle_text(s.active, now),
                s.last_branch,
                ", ".join(b for b, _ in s.branches.most_common()),
                ", ".join(f"#{n}" for n in sorted(s.prs)),
                _local_time(s.started), _local_time(s.active),
                s.continued_in if s.id in superseded else "",
                s.cwd,
            ))
        return rows

    @staticmethod
    def _e2e_status(worktree_path) -> str:
        run = e2e.get(worktree_path) if worktree_path else None
        return run.status if run else ""

    def _execute(self, sql: str) -> None:
        with self.engine.begin() as conn:
            conn.exec_driver_sql(sql)

    # ---- Provider interface ----

    def list_tables(self) -> list:
        return [WORK_TABLE, SESSIONS_TABLE]

    def list_views(self) -> list:
        return list(_VIEWS)

    def is_editable(self, item_type: str) -> bool:
        return False

    def is_filterable(self, item_type: str) -> bool:
        return item_type in ("table", "view")

    def is_sortable(self, item_type: str) -> bool:
        return item_type in ("table", "view")

    def _decorate(self, columns: list, name: str) -> list:
        sessions = name == SESSIONS_TABLE
        key = "session" if sessions else "branch"
        out = []
        for c in columns:
            options = {
                "pr_state": PR_STATE_OPTIONS, "state": STATE_OPTIONS,
                "server_status": SERVER_STATUS_OPTIONS, "live": LIVE_OPTIONS,
            }.get(c.name, ())
            out.append(replace(
                c, read_only=True, options=options, primary_key=c.name == key,
                tree_parent="parent" if c.name == "branch" and not sessions else None,
            ))
        return out

    def get_schema(self, name, item_type) -> list:
        return self._decorate(super().get_schema(name, item_type), name)

    def get_page(self, name, item_type, filters, cursor, page_size, sort=None) -> RowPage:
        if cursor is None:
            self.refresh()  # a fresh load rescans; paging reads the snapshot
        page = super().get_page(name, item_type, filters, cursor, page_size, sort)
        page.columns = self._decorate(page.columns, name)
        # The branch is the row's identity in every table and view (views
        # have no rowid to key on anyway); a session's is its id.
        i = [c.name for c in page.columns].index("session" if name == SESSIONS_TABLE else "branch")
        page.row_keys = [RowKey(row[i]) for row in page.rows]
        return page

    def get_definition(self, name, item_type) -> str:
        lines = [f"-- git work in progress: {self.root}",
                 f"-- ahead/behind against: {self.base or '(no main branch found)'}"]
        if not self.github:
            lines.append("-- PRs: none (origin isn't a GitHub remote)")
        elif self.pr_error:
            lines.append(f"-- PRs: {self.github[0]}/{self.github[1]}, last fetch failed: {self.pr_error}")
        else:
            lines.append(f"-- PRs: {self.github[0]}/{self.github[1]}, cached {PR_CACHE_SECONDS}s (r refetches)")
        if name in _VIEWS:
            lines.append(f"-- {_VIEWS[name][1]}")
        if name == SESSIONS_TABLE:
            lines.append(f"-- Claude Code sessions from {claude_sessions.claude_home()}/projects"
                         + (f", last scan failed: {self.sessions_error}" if self.sessions_error else ""))
        return "\n".join(lines) + "\n\n" + super().get_definition(name, item_type)

    def can_open_row(self, name, item_type) -> bool:
        return name != SESSIONS_TABLE

    def get_row_url(self, name, item_type, row_key: RowKey) -> str:
        """The running dev server (plus open_path), else the PR."""
        server = self._servers.get(row_key.value)
        if server and server.status == dev_servers.RUNNING and server.url:
            return dev_servers.open_url(server.url, self.dev_servers.settings(self.connection_name).open_path)
        url = self.pr_url(row_key.value)
        if not url:
            raise ValueError(f"{row_key.value} has no running server and no PR")
        return url

    def pr_url(self, branch: str) -> Optional[str]:
        return self._pr_urls.get(branch)

    # ---- dev servers (dev_servers.py does the work) ----

    def supports_dev_servers(self, name, item_type) -> bool:
        return name != SESSIONS_TABLE  # its rows are sessions, not branches

    def dev_server_target(self, name, item_type, row_key: RowKey) -> dev_servers.Target:
        branch = row_key.value
        path = self._worktrees.get(branch)
        if not path:
            raise ValueError(f"{branch} has no worktree to serve from")
        return dev_servers.Target(self.connection_name, path, branch)

    # ---- worktree lifecycle (phase 3) ----

    def plan_cleanup(self, branch: str) -> "CleanupPlan":
        """What `d` would do to this branch's row, checked against the repo
        as it is now. Raises ValueError, naming the reason, for anything it
        won't do; nothing is changed either way.

        Unmerged rows are only put away (server stopped, worktree removed):
        their branches may hold the only copy of the work. Merged rows are
        cleaned up completely - but a squash merge leaves the branch looking
        unmerged to git, so deleting it takes `git branch -D`, and that's
        only allowed when every commit on it is in the PR GitHub merged:
        its tip is the PR's last commit, or an ancestor of it. Commits made
        after the merge would exist nowhere else, so they refuse the whole
        cleanup and are listed."""
        b = self._branches.get(branch)
        if b is None:
            raise ValueError(f"{branch} isn't in the table any more - reload")
        if branch == self.default_branch and not b.remote_only:
            raise ValueError(f"{branch} is the default branch")
        pr = self._picked.get(branch)
        merged = bool(pr and pr.state == "merged")
        plan = CleanupPlan(branch=branch, merged=merged)

        path = self._live_worktree(branch)
        if path and os.path.realpath(path) == os.path.realpath(self.root):
            raise ValueError(f"{branch} is checked out in the main checkout - switch that to another branch first")
        if path:
            dirty = self._dirty_count(path)
            if dirty:
                raise ValueError(
                    f"{dirty} uncommitted change{'s' if dirty != 1 else ''} in "
                    f"{os.path.relpath(path, self.root)} - commit or discard them first")
            plan.worktree_path = path
        try:
            server = self.dev_servers.get(path) if path else None
        except Exception:
            server = None
        if server:
            plan.server = server

        if merged:
            if not b.remote_only and self._ref_sha(f"refs/heads/{branch}"):
                self._check_contained(pr, self._ref_sha(f"refs/heads/{branch}"), f"local {branch}")
                plan.delete_local = True
            remote_sha = self._remote_sha(branch)
            if remote_sha:
                self._check_contained(pr, remote_sha, f"origin/{branch}")
                plan.delete_remote = True
            elif self._ref_sha(f"refs/remotes/origin/{branch}"):
                plan.forget_remote_ref = True  # GitHub deleted it; drop our stale copy

        if not plan.steps():
            raise ValueError(
                f"nothing to do: {branch} has no worktree or dev server, and its branch is kept "
                "because it isn't merged")
        return plan

    def _live_worktree(self, branch: str) -> Optional[str]:
        for path, b in parse_worktrees(self._git(self.root, "worktree", "list", "--porcelain")):
            if b == branch:
                return path
        return None

    def _dirty_count(self, path: str) -> int:
        if not os.path.isdir(path):
            return 0  # folder already gone: `git worktree prune` territory
        return len(self._git(path, "status", "--porcelain").splitlines())

    def _ref_sha(self, ref: str) -> Optional[str]:
        return self._git_or_none("rev-parse", "--verify", "--quiet", ref) or None

    def _remote_sha(self, branch: str) -> Optional[str]:
        """The branch's commit on origin as it is now - not our possibly
        stale refs/remotes copy, since GitHub may have deleted it on merge.
        One network round trip."""
        out = self._git(self.root, "ls-remote", "--heads", "origin", f"refs/heads/{branch}")
        line = out.strip().splitlines()[0] if out.strip() else ""
        return line.split()[0] if line else None

    def _check_contained(self, pr: "PullRequest", sha: str, label: str) -> None:
        """Refuse unless every commit at `sha` is in the merged PR."""
        if not pr.head:
            raise ValueError(f"GitHub didn't report PR #{pr.number}'s last commit, so {label} can't be checked")
        if sha == pr.head:
            return
        if self._git_or_none("cat-file", "-e", f"{pr.head}^{{commit}}") is None:
            raise ValueError(
                f"PR #{pr.number}'s last commit ({pr.head[:8]}) isn't in this repo, so {label} "
                "can't be checked - run `git fetch` and try again")
        if self._git_or_none("cat-file", "-e", f"{sha}^{{commit}}") is None:
            raise ValueError(f"{label} is at {sha[:8]}, which isn't in this repo - run `git fetch` and try again")
        if self._git_or_none("merge-base", "--is-ancestor", sha, pr.head) is not None:
            return
        extra = self._git(self.root, "log", "--format=  %h %s", f"{pr.head}..{sha}").rstrip()
        count = len(extra.splitlines())
        raise ValueError(
            f"{label} has {count} commit{'s' if count != 1 else ''} that "
            f"{'is' if count == 1 else 'are'}n't in merged PR "
            f"#{pr.number}, and deleting it would lose them:\n{extra}")

    def cleanup(self, branch: str) -> str:
        """Carry out plan_cleanup's steps, re-planned now so nothing that
        changed since the confirmation slips through. Stops at the first
        failure, saying what was already done. Returns a summary. Blocking:
        stopping a server waits for it, and deleting origin's branch is a
        push."""
        plan = self.plan_cleanup(branch)
        done = []
        try:
            if plan.server:
                self.dev_servers.stop(plan.server.worktree_path)
                done.append("stopped its dev server")
            if plan.worktree_path:
                if os.path.isdir(plan.worktree_path):
                    # No --force: git refuses untracked or modified files
                    # (ignored ones, node_modules included, go with the folder).
                    self._git(self.root, "worktree", "remove", plan.worktree_path)
                else:
                    self._git(self.root, "worktree", "prune")
                done.append("removed its worktree")
            if plan.delete_local:
                self._git(self.root, "branch", "-D", branch)
                done.append("deleted the local branch")
            if plan.delete_remote:
                self._git(self.root, "push", "origin", "--delete", branch)
                done.append(f"deleted origin/{branch}")
            elif plan.forget_remote_ref:
                self._git(self.root, "branch", "-d", "-r", f"origin/{branch}")
        except Exception as e:
            so_far = (", ".join(done) + "; then ") if done else ""
            raise RuntimeError(f"{branch}: {so_far}{e}")
        return f"{branch}: " + ", ".join(done)

    def describe_delete_row(self, name, item_type, row_key: RowKey) -> str:
        if name == SESSIONS_TABLE:
            raise ValueError("Claude sessions are read-only here")
        return self.plan_cleanup(row_key.value).describe(self.root)

    def delete_row(self, name, item_type, row_key: RowKey) -> str:
        if name == SESSIONS_TABLE:
            raise ValueError("Claude sessions are read-only here")
        return self.cleanup(row_key.value)

    def suggest_worktree_path(self, branch: str) -> str:
        """Where a new worktree for `branch` would go: next to the repo's
        other worktrees if they share a folder (hgf2: .claude/worktrees),
        else a sibling folder outside the repo - one inside it would show up
        as untracked files in the main checkout unless it's gitignored."""
        # Branch worktrees only: a detached one (branch-review's throwaway
        # copies in $TMPDIR) would add a second folder and send every new
        # worktree to the fallback.
        others = [p for p, b in parse_worktrees(self._git(self.root, "worktree", "list", "--porcelain"))
                  if b is not None and os.path.realpath(p) != os.path.realpath(self.root)]
        parents = {os.path.dirname(p) for p in others}
        folder = parents.pop() if len(parents) == 1 else f"{self.root}-worktrees"
        slug = re.sub(r"[^A-Za-z0-9._-]+", "-", branch).strip("-") or "worktree"
        return os.path.join(folder, slug)

    def can_create_worktree(self, branch: str) -> bool:
        b = self._branches.get(branch)
        return b is not None and not b.worktree_path

    def create_worktree(self, branch: str, path: str) -> str:
        """`git worktree add` for a row without one. A branch that's only on
        origin (an open PR) gets a local tracking branch. Returns the path."""
        b = self._branches.get(branch)
        if b is None:
            raise ValueError(f"{branch} isn't in the table any more - reload")
        if self._live_worktree(branch):
            raise ValueError(f"{branch} already has a worktree")
        path = os.path.abspath(os.path.expanduser(path))
        if os.path.exists(path):
            raise ValueError(f"{path} already exists")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        if self._ref_sha(f"refs/heads/{branch}"):
            self._git(self.root, "worktree", "add", path, branch)
        else:
            self._git(self.root, "worktree", "add", "--track", "-b", branch, path, f"origin/{branch}")
        # Known now, not at the next refresh: start_dev_server goes straight
        # on to serve from it.
        self._worktrees[branch] = path
        b.worktree_path = path
        return path

    def update_cell(self, *args, **kwargs):
        raise ValueError("The git workspace table is read-only")

    def delete_item(self, name, item_type) -> None:
        raise NotImplementedError("The git workspace table is read-only")
