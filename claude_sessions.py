"""Claude Code sessions for a git repository, attributed to its branches.

Claude Code keeps each session as a JSON-lines file under
`~/.claude/projects/<cwd, every non-alphanumeric as "-">/<session-id>.jsonl`,
and every message line records the `cwd` and `gitBranch` it ran with. So
which conversations worked on a branch is already on disk; this reads it.
Nothing here is a documented format, so every field is optional and a line
that doesn't parse is skipped - an unreadable session costs its row, never
the table.

- A session is attributed to every branch it has lines on, and to the head
  branch of every PR it linked (`pr-link` lines; the caller passes the
  PR-number -> branch map). Sessions drift: one started on `main` often ends
  on the branch it created.
- Resuming needs the session's own directory (`claude --resume` looks in
  the project dir of the cwd it's run from). A session that entered a
  worktree (`relocated`) lives under the worktree's dir, so the resume
  directory is the recorded cwd whose encoding names the file's folder.
- A session `continued-in` another is superseded: listed, never the latest.
- Live sessions come from `~/.claude/sessions/<pid>.json` (sessionId,
  status), kept only while the pid is alive.
- `context` is what resuming re-reads: the last main-thread reply's
  `usage` (input + cache write + cache read + output tokens). It drops after
  a compaction, unlike the file's size. With `idle` (time since the last
  line) it says what a resume costs: a big context idle past the prompt
  cache's lifetime (an hour at most) is re-read at full price.

Files only ever grow, so each is read from where the last scan stopped
(module-level cache keyed by path; a file that shrank is reread): a refresh
costs the new lines, not the 18MB of history.
"""
import json
import os
import re
import time
from collections import Counter
from datetime import datetime
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional


def claude_home() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")


def encode(path: str) -> str:
    """A cwd as Claude Code names its project folder."""
    return re.sub(r"[^A-Za-z0-9]", "-", path)


@dataclass
class Session:
    id: str
    file: Path
    name: str = ""        # agent-name: what /resume shows; set by -n or derived
    ai_title: str = ""
    cwds: list = field(default_factory=list)  # in first-seen order
    branches: Counter = field(default_factory=Counter)  # branch -> lines on it
    last_branch: str = ""
    started: str = ""     # ISO timestamps from the lines
    active: str = ""
    prs: set = field(default_factory=set)
    continued_in: str = ""
    live: str = ""        # status of a running claude for it ("idle", "busy"), else ""
    context: int = 0      # tokens in context at the last reply (0: unknown)

    @property
    def title(self) -> str:
        return self.name or self.ai_title or self.id[:8]

    @property
    def cwd(self) -> str:
        """Where `claude --resume` finds it: the cwd its folder is named after."""
        folder = self.file.parent.name
        for c in reversed(self.cwds):
            if encode(c) == folder:
                return c
        return self.cwds[-1] if self.cwds else ""


_SMALL_TYPES = (b'"type":"agent-name"', b'"type":"ai-title"', b'"type":"pr-link"',
                b'"type":"continued-in"', b'"type":"custom-title"')


def _last(key: str, line: bytes) -> Optional[str]:
    """The last top-level `"key":"value"` in a raw line, without parsing it
    (assistant lines run to megabytes; json.loads on all of them was most
    of a first scan). The same text inside message content is a JSON
    string, so its quotes are escaped: a match after a backslash is skipped.
    Plain rfind, not a regex: a lookbehind costs the literal-prefix search,
    10x slower here."""
    needle = b'"' + key.encode() + b'":"'
    end = len(line)
    while True:
        i = line.rfind(needle, 0, end)
        if i < 0:
            return None
        if i == 0 or line[i - 1] != 0x5C:  # not \"key\"
            break
        end = i
    start = i + len(needle)
    j = start
    while True:
        j = line.find(b'"', j)
        if j < 0:
            return None
        if line[j - 1] != 0x5C:
            break
        j += 1
    try:
        return json.loads(line[start - 1:j + 1])
    except ValueError:
        return None


def _usage_tokens(line: bytes) -> Optional[int]:
    """Context tokens from an assistant line's message.usage: decodes just
    that object (raw_decode from its brace), not the whole line."""
    needle = b'"usage":{'
    end = len(line)
    while True:
        i = line.rfind(needle, 0, end)
        if i < 0:
            return None
        if i == 0 or line[i - 1] != 0x5C:
            break
        end = i
    try:
        usage, _ = json.JSONDecoder().raw_decode(line[i + len(needle) - 1:].decode("utf-8", "replace"))
    except ValueError:
        return None
    total = 0
    for key in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens"):
        value = usage.get(key)
        if isinstance(value, int):
            total += value
    return total or None


def _read_line(s: Session, line: bytes) -> None:
    if len(line) < 4000 and any(t in line for t in _SMALL_TYPES):
        try:
            d = json.loads(line)
        except ValueError:
            return
        kind = d.get("type")
        if kind in ("agent-name", "custom-title"):
            s.name = d.get("agentName") or d.get("customTitle") or s.name
        elif kind == "ai-title":
            s.ai_title = d.get("aiTitle") or s.ai_title
        elif kind == "pr-link" and isinstance(d.get("prNumber"), int):
            s.prs.add(d["prNumber"])
        elif kind == "continued-in":
            s.continued_in = d.get("continuedInSessionId") or ""
        return
    for key in ("cwd", "relocatedCwd"):
        cwd = _last(key, line)
        if cwd and cwd not in s.cwds:
            s.cwds.append(cwd)
    branch = _last("gitBranch", line)
    if branch and branch != "HEAD":
        s.branches[branch] += 1
        s.last_branch = branch
    if b'"type":"assistant"' in line and b'"isSidechain":true' not in line:
        tokens = _usage_tokens(line)
        if tokens:
            s.context = tokens
    ts = _last("timestamp", line)
    if ts:
        s.started = s.started or ts
        s.active = max(s.active, ts)


# path -> (offset read up to, Session)
_cache: dict = {}


def read_session(path: Path) -> Optional[Session]:
    try:
        size = path.stat().st_size
    except OSError:
        _cache.pop(path, None)
        return None
    offset, s = _cache.get(path, (0, None))
    if s is None or size < offset:
        offset, s = 0, Session(path.stem, path)
    if size > offset:
        try:
            with open(path, "rb") as f:
                f.seek(offset)
                data = f.read(size - offset)
        except OSError:
            return s if s.cwds else None
        end = data.rfind(b"\n") + 1  # a half-written last line waits for the next scan
        for line in data[:end].splitlines():
            if line.strip():
                _read_line(s, line)
        offset += end
    _cache[path] = (offset, s)
    return s


def _belongs(cwd: str, roots: list) -> bool:
    return any(cwd == r or cwd.startswith(r.rstrip("/") + "/") for r in roots)


def scan(root: str, worktree_paths=(), home: Optional[Path] = None) -> list:
    """Every session run in the repo at `root` or one of its worktrees
    (current ones, `<root>-worktrees/...`, and removed ones that lived
    under the root), newest activity first."""
    projects = (home or claude_home()) / "projects"
    roots = [root, f"{root.rstrip('/')}-worktrees"] + [p for p in worktree_paths if p]
    prefixes = {encode(r) for r in roots}
    try:
        folders = [d for d in projects.iterdir() if d.is_dir()]
    except OSError:
        return []
    out = []
    for d in folders:
        if not any(d.name == p or d.name.startswith(p + "-") for p in prefixes):
            continue
        for f in d.glob("*.jsonl"):
            s = read_session(f)
            # The folder prefix also matches /dev/dbman2; the cwds decide.
            if s and s.cwds and _belongs(s.cwd, roots):
                out.append(s)
    live = live_sessions(home)
    for s in out:
        s.live = live.get(s.id, "")
    out.sort(key=lambda s: s.active, reverse=True)
    return out


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def live_sessions(home: Optional[Path] = None) -> dict:
    """sessionId -> status ("idle", "busy", ...) of every running claude."""
    out = {}
    folder = (home or claude_home()) / "sessions"
    try:
        files = list(folder.glob("*.json"))
    except OSError:
        return out
    for f in files:
        try:
            d = json.loads(f.read_text())
            pid, sid = int(d["pid"]), d["sessionId"]
        except (OSError, ValueError, KeyError, TypeError):
            continue
        if _alive(pid):
            out[sid] = d.get("status") or "running"
    return out


def by_branch(sessions: list, pr_branches: Optional[dict] = None) -> dict:
    """branch -> its sessions, best first: those that ended on the branch
    (the conversation is still about it), then the rest; newest first
    within each, superseded (`continued-in`) ones last."""
    out: dict = {}
    superseded = superseded_ids(sessions)
    for s in sessions:
        names = set(s.branches)
        names |= {pr_branches[n] for n in s.prs if pr_branches and n in pr_branches}
        for b in names:
            out.setdefault(b, []).append(s)
    for b, items in out.items():
        items.sort(key=lambda s: (s.id not in superseded, s.last_branch == b, s.active), reverse=True)
    return out


def superseded_ids(sessions: list) -> set:
    """Sessions continued in another that's listed too, to be resumed
    instead (a background job's continuation often isn't: no branch lines)."""
    listed = {s.id for s in sessions}
    return {s.id for s in sessions if s.continued_in and s.continued_in in listed}


def size_text(tokens: int) -> str:
    """182345 -> "182k"; 0 (unknown) -> ""."""
    if not tokens:
        return ""
    return f"{tokens / 1000:.0f}k" if tokens >= 1000 else str(tokens)


def idle_seconds(active: str, now: Optional[float] = None) -> Optional[float]:
    if not active:
        return None
    try:
        at = datetime.fromisoformat(active.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None
    return max(0.0, (now if now is not None else time.time()) - at)


def idle_text(active: str, now: Optional[float] = None) -> str:
    """Time since the session's last line: "now", "12m", "3h", "5d"."""
    seconds = idle_seconds(active, now)
    if seconds is None:
        return ""
    if seconds < 60:
        return "now"
    if seconds < 3600:
        return f"{seconds // 60:.0f}m"
    if seconds < 86400:
        return f"{seconds // 3600:.0f}h"
    return f"{seconds // 86400:.0f}d"


def summary(items: list) -> str:
    """The `claude` cell: the best session's title, `+N` for the others, a
    leading ● while it's open somewhere."""
    if not items:
        return ""
    best = items[0]
    text = ("● " if best.live else "") + best.title
    return text + (f" (+{len(items) - 1})" if len(items) > 1 else "")
