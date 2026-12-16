"""Running a row's command as an observable process: the mechanics shared
by dev servers (dev_servers.py) and e2e runs (e2e.py).

Spawn a shell command in a directory, in its own session so it gets none
of the TUI's signals and stopping it takes the whole process group (`npm
run dev` and the Vite it spawns, a test runner and its browsers); send its
output to a log; ask whether the group is still alive; stop it with
SIGTERM, then SIGKILL after a grace period.

Policy stays with the callers: when a process counts as ready (an HTTP
answer, an exit), what its result means (Playwright's summary), which
resources it holds (a port, the one e2e slot per connection), and whether
it outlives dbman (dev servers do, e2e runs don't). This module knows
nothing of rows, providers or dbman.sqlite, so a general row -> command
mapper can be built on it later without touching either caller.
"""
import os
import re
import signal
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Optional

LOG_DIR = Path(tempfile.gettempdir()) / "dbman-dev-servers"
STOP_GRACE_SECONDS = 5

# Processes this dbman started. A child that exits stays a zombie until it's
# waited on, and a zombie still answers kill(pid, 0) - so liveness checks
# reap through Popen.poll() first, which also yields the exit code.
_children: dict = {}


def slug(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "-", text or "").strip("-") or "x"


def log_path(connection: str, branch: str, suffix: str = "") -> Path:
    """$TMPDIR/dbman-dev-servers/<connection>-<branch>[-suffix].log"""
    name = f"{slug(connection)}-{slug(branch)}"
    return LOG_DIR / (f"{name}-{suffix}.log" if suffix else f"{name}.log")


def open_log(path: Path):
    """The log, truncated, its directory created. A context manager."""
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    return open(path, "w")


def spawn(command: str, cwd: str, log, env: Optional[dict] = None,
          echo: Optional[str] = None) -> subprocess.Popen:
    """Start `command` (a shell command) in `cwd`, in a new session, with
    stdout and stderr to the open file `log`. Its first line is `$ <echo or
    command>`. `env` is added to the environment. Returns at once; the
    process is its own process group, so `proc.pid` is also its pgid."""
    log.write(f"$ {echo or command}\n")
    log.flush()
    proc = subprocess.Popen(
        command, shell=True, cwd=cwd, start_new_session=True,
        stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
        env={**os.environ, **(env or {})},
    )
    _children[proc.pid] = proc
    return proc


def run(command: str, cwd: str, log) -> int:
    """Run `command` to the end with output to the open file `log`.
    Blocking; returns its exit code. For a step before the real process
    (an install), not something to observe or stop."""
    log.write(f"$ {command}\n")
    log.flush()
    return subprocess.run(
        command, shell=True, cwd=cwd,
        stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
    ).returncode


def wait(proc: subprocess.Popen) -> int:
    """Block until `proc` exits; its exit code."""
    code = proc.wait()
    _children.pop(proc.pid, None)
    return code


def group_alive(pid: Optional[int], pgid: Optional[int]) -> tuple:
    """(any process of the group still running, exit code of `pid` if this
    dbman started it and it has exited)."""
    code = None
    child = _children.get(pid)
    if child is not None:
        code = child.poll()
    if not pgid:
        return False, code
    try:
        os.killpg(pgid, 0)
        return True, code
    except ProcessLookupError:
        return False, code
    except PermissionError:
        return True, code  # exists, but not ours to signal - someone reused the id


def kill_group(pid: Optional[int], pgid: Optional[int], grace: float = STOP_GRACE_SECONDS) -> None:
    """SIGTERM the process group, SIGKILL whatever is left after `grace`
    seconds. Blocking for up to that long."""
    if not pgid:
        return
    try:
        os.killpg(pgid, signal.SIGTERM)
    except ProcessLookupError:
        return
    except PermissionError:
        return  # the group id was reused by someone else's processes
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline:
        if not group_alive(pid, pgid)[0]:
            break
        time.sleep(0.1)
    else:
        try:
            os.killpg(pgid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
    group_alive(pid, pgid)  # reap our child
    _children.pop(pid, None)


def exited(code) -> str:
    """A finished process's status: 'exited (N)', or 'exited' when the
    code is unknown (not our child)."""
    return f"exited ({code})" if code is not None else "exited"


def file_tail(path, lines: int = 5) -> str:
    """The last `lines` of a file, stripped; empty if it can't be read."""
    try:
        with open(path, errors="replace") as f:
            return "".join(f.readlines()[-lines:]).strip()
    except OSError:
        return ""


def log_tail(path, lines: int = 200) -> str:
    """The last `lines` of a log, for showing: says so when there's no log,
    it can't be read, or it's empty."""
    if not path:
        return "(no log)"
    try:
        with open(path, errors="replace") as f:
            text = f.readlines()[-lines:]
    except OSError as e:
        return f"(can't read {path}: {e})"
    return "".join(text) or "(empty)"
