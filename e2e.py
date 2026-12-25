"""End-to-end test runs against a branch's own dev server (issue #29,
phase 4).

"dbman: run e2e here" runs the connection's `e2e_command` in the cursor
row's worktree, with the branch's running dev server as the base url
($PW_BASE_URL, or `{url}` in the command). Each worktree's server is its
own origin, so a branch is tested against its own code.

Runs live in this process only: the `e2e` column shows `running`, then
`passed`/`failed` with Playwright's counts, until dbman quits. Quitting
stops any run still going - a test run is something you watch, and a
headless browser left running unseen just eats CPU. The log stays on disk
(`$TMPDIR/dbman-dev-servers/`).

One run at a time per connection: every worktree's dev server shares the
same backend (hgf2's auth and sync proxies, one Postgres), so two suites
writing at once would fail each other's tests.

Independent of any provider, like dev_servers.py.
"""
import os
import re
import signal
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from dev_servers import LOG_DIR, _slug, file_tail

RUNNING = "running"

# Playwright's closing summary lines: "  3 failed", "  42 passed (1.2m)",
# "  2 flaky", "  1 skipped".
_SUMMARY = re.compile(r"^\s*(\d+) (passed|failed|flaky|skipped|did not run|interrupted)\b", re.M)


@dataclass
class Run:
    connection: str
    branch: str
    worktree_path: str
    command: str
    url: str
    log_path: Path
    proc: Optional[subprocess.Popen] = None
    status: str = RUNNING
    started: float = field(default_factory=time.time)
    stopped: bool = False

    @property
    def active(self) -> bool:
        return self.status == RUNNING


# worktree path -> its latest Run, running or finished.
_runs: dict = {}
_lock = threading.Lock()


def guess_command(root: str) -> str:
    """What to offer the first time: Playwright's runner when the repo has
    a Playwright config, else nothing to suggest."""
    for name in ("playwright.config.ts", "playwright.config.js", "playwright.config.mjs"):
        if os.path.exists(os.path.join(root, name)):
            return "npx playwright test"
    return ""


def summarize(log_text: str, code: int) -> str:
    """'passed (42)', 'failed (3 of 45)', or 'exited (N)' when the output
    has no Playwright summary to read counts from."""
    counts = {kind: int(n) for n, kind in _SUMMARY.findall(log_text)}
    total = sum(counts.values())
    if code == 0:
        return f"passed ({counts['passed']})" if "passed" in counts else "passed"
    if counts.get("failed"):
        return f"failed ({counts['failed']} of {total})"
    return f"exited ({code})"


def get(worktree_path: str) -> Optional[Run]:
    return _runs.get(worktree_path)


def active_for(connection: str) -> Optional[Run]:
    return next((r for r in _runs.values() if r.connection == connection and r.active), None)


def start(connection: str, branch: str, worktree_path: str, command: str, url: str,
          extra_args: str = "") -> Run:
    """Spawn the run and return at once; `wait` blocks until it ends."""
    with _lock:
        busy = active_for(connection)
        if busy:
            raise ValueError(f"an e2e run is already going on {busy.branch} - one at a time, "
                             "since every branch's server shares the same backend")
        full = command.replace("{url}", url)
        if extra_args.strip():
            full += " " + extra_args.strip()
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        log_path = LOG_DIR / f"{_slug(connection)}-{_slug(branch)}-e2e.log"
        run = Run(connection, branch, worktree_path, full, url, log_path)
        with open(log_path, "w") as log:
            log.write(f"$ PW_BASE_URL={url} {full}\n")
            log.flush()
            run.proc = subprocess.Popen(
                full, shell=True, cwd=worktree_path, start_new_session=True,
                stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                # CI=1: Playwright's list reporter instead of the live one,
                # and no HTML report server left open at the end.
                env={**os.environ, "PW_BASE_URL": url, "CI": "1"},
            )
        _runs[worktree_path] = run
        return run


def wait(run: Run) -> Run:
    """Block until the run ends; sets and returns its final status."""
    code = run.proc.wait()
    if run.stopped:
        run.status = "stopped"
    else:
        try:
            text = run.log_path.read_text(errors="replace")
        except OSError:
            text = ""
        run.status = summarize(text, code)
    return run


def stop(run: Run, grace: float = 5) -> None:
    """SIGTERM the run's process group (the runner and its browsers),
    SIGKILL after `grace` seconds."""
    if not run.active or run.proc is None:
        return
    run.stopped = True
    try:
        os.killpg(run.proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    try:
        run.proc.wait(timeout=grace)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(run.proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def stop_all() -> None:
    """On quit: nothing is left running unwatched."""
    for run in list(_runs.values()):
        stop(run, grace=2)


def result_tail(run: Run, lines: int = 8) -> str:
    return file_tail(run.log_path, lines)
