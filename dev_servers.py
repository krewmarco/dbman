"""Dev servers run from dbman, one per worktree (issue #29, phase 2).

Start a branch's dev server on a free port, see whether it's still up, stop
it, read its log. The registry is `dbman.sqlite`'s `dev_servers` table, so
browsing that file shows every server dbman started, across every
connection; per-connection settings (the serve command, the port range,
...) are its `dev_server_settings` table, and per-branch overrides (a
pinned port, another serve command) its `dev_server_branches` table.

Deliberately independent of any provider: a caller hands over a `Target`
(which connection, which worktree, which branch) and gets `Server` rows
back. GitWorkspaceProvider is the only caller today; this is meant to
become a provider hook (#25) that works on any connection.

Servers are started in their own session (`start_new_session`), so they
outlive dbman, don't see the TUI's signals, and stop kills the whole
process group - `npm run dev` and the Vite it spawns, not just npm.
"""
import os
import re
import signal
import socket
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Callable, Optional

from meta_db import MetaDb

LOG_DIR = Path(tempfile.gettempdir()) / "dbman-dev-servers"
STOP_GRACE_SECONDS = 5
_PORT_SCAN = 200  # how far above port_base to look for a free port

INSTALLING, STARTING, RUNNING = "installing", "starting", "running"
# States that hold their port: a new server never gets it while one of these does.
ACTIVE = (INSTALLING, STARTING, RUNNING)

# Processes this dbman started. A child that exits stays a zombie until it's
# waited on, and a zombie still answers kill(pid, 0) - so liveness checks
# reap through Popen.poll() first, which also yields the exit code.
_children: dict = {}
# Worktrees whose install step is running in this process. An `installing`
# row nobody here is working on was left by a dbman that quit mid-install.
_installing: set = set()


@dataclass
class Target:
    connection: str
    worktree_path: str
    branch: str


@dataclass
class Settings:
    serve_command: str = ""  # empty: dev servers off for this connection
    install_command: str = ""
    port_base: int = 5174
    exclude_ports: tuple = (5173,)
    open_path: str = ""
    ready_timeout: int = 60
    e2e_command: str = ""  # empty: asked for on the first run (e2e.py)
    # From dev_server_branches: this branch's own port, used exactly, and
    # the ports other branches have pinned, which the pick skips.
    port: Optional[int] = None
    reserved_ports: tuple = ()


@dataclass
class Server:
    worktree_path: str
    connection: Optional[str]
    branch: Optional[str]
    port: Optional[int]
    pid: Optional[int]
    pgid: Optional[int]
    url: Optional[str]
    command: Optional[str]
    log_path: Optional[str]
    started_at: Optional[str]
    status: Optional[str]

    @property
    def active(self) -> bool:
        return self.status in ACTIVE


_SERVER_COLUMNS = [f.name for f in fields(Server)]


def parse_ports(text) -> tuple:
    """'5173, 5180' -> (5173, 5180). Raises ValueError on anything else."""
    ports = []
    for part in re.split(r"[,\s]+", str(text or "").strip()):
        if not part:
            continue
        port = int(part)
        if not 0 < port < 65536:
            raise ValueError(f"not a port: {part}")
        ports.append(port)
    return tuple(ports)


def guess_commands(root: str) -> tuple:
    """(install_command, serve_command) to offer for a repo: npm's for one
    with a package.json, else nothing. Only ever a suggestion - the serve
    command is confirmed before it first runs."""
    if os.path.exists(os.path.join(root, "package.json")):
        return "npm install", "npm run dev -- --port {port} --strictPort --host 127.0.0.1"
    return "", ""


def normalize_open_path(text) -> str:
    """open_path as a path that can follow the server's origin: "/x",
    "/?a=b". Typed without its leading part, "uploadOnInit=fine_farm" (a
    `=` before any `/`) is read as a query and "admin" as a path; a bare
    "?a=b" or "#x" gets the "/" in front."""
    text = str(text or "").strip()
    if not text or text.startswith("/"):
        return text
    if text[0] in "?#":
        return "/" + text
    if "=" in text.split("/", 1)[0]:
        return "/?" + text
    return "/" + text


def open_url(base_url: str, open_path) -> str:
    """Where opening a server leads: its origin plus the connection's
    open_path."""
    return base_url.rstrip("/") + normalize_open_path(open_path) if open_path else base_url


def port_open(port: int, timeout: float = 0.2) -> bool:
    """Something accepts connections on localhost:port, over IPv4 or IPv6 -
    Node binds `localhost` to ::1 alone on some systems."""
    for host in ("127.0.0.1", "::1"):
        try:
            with socket.create_connection((host, port), timeout=timeout):
                return True
        except OSError:
            continue
    return False


def port_free(port: int) -> bool:
    if port_open(port):
        return False
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            # As servers bind (Node and Python both set it): a port whose
            # last connection is in TIME_WAIT is free to them, so it is here.
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind(("127.0.0.1", port))
        return True
    except OSError:
        return False


def http_ready(port: int) -> bool:
    """The server answers HTTP - any status counts, a 404 included."""
    for host in ("127.0.0.1", "[::1]"):
        try:
            urllib.request.urlopen(f"http://{host}:{port}/", timeout=1).close()
            return True
        except urllib.error.HTTPError:
            return True
        except (OSError, ValueError):
            continue
    return False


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


def _slug(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "-", text or "").strip("-") or "x"


def _exited(code) -> str:
    return f"exited ({code})" if code is not None else "exited"


class DevServers:
    """The registry and the lifecycle. Reads the file on every call, like
    every other store over dbman.sqlite (see meta_db.py)."""

    def __init__(self, meta: Optional[MetaDb] = None):
        self.meta = meta or MetaDb()

    # ---- settings ----

    def ensure_settings(self, connection: str, root: str) -> None:
        """A settings row for this connection, seeded with the install
        command guessed from the repo. The serve command stays empty until
        it's confirmed (see table_actions.start_dev_server)."""
        install, _ = guess_commands(root)
        with self.meta.write() as conn:
            # dbman saves the connection row only after the provider
            # connects; a url-less one satisfies the foreign key until then.
            conn.execute("INSERT OR IGNORE INTO connections (name) VALUES (?)", (connection,))
            conn.execute(
                "INSERT OR IGNORE INTO dev_server_settings (connection, install_command) VALUES (?, ?)",
                (connection, install),
            )

    def settings(self, connection: str, branch: Optional[str] = None) -> Settings:
        """The connection's settings, with `branch`'s overrides applied
        when given."""
        s = Settings()
        with self.meta.read() as conn:
            row = conn and conn.execute(
                "SELECT serve_command, install_command, port_base, exclude_ports, open_path, ready_timeout,"
                " e2e_command FROM dev_server_settings WHERE connection = ?", (connection,),
            ).fetchone()
        if row:
            serve, install, base, exclude, open_path, timeout, e2e_command = row
            s.e2e_command = e2e_command or ""
            s.serve_command = serve or ""
            s.install_command = install or ""
            s.port_base = base or s.port_base
            if exclude is not None:
                try:
                    s.exclude_ports = parse_ports(exclude)
                except ValueError:
                    pass  # checked on edit (DbmanMetaProvider); a bad value keeps the default
            s.open_path = open_path or ""
            s.ready_timeout = timeout or s.ready_timeout
        reserved = []
        for name, port, serve in self.branch_overrides(connection):
            if name == branch:
                s.port = port
                s.serve_command = serve or s.serve_command
            elif port:
                reserved.append(port)
        s.reserved_ports = tuple(reserved)
        return s

    def branch_overrides(self, connection: str) -> list:
        """(branch, port, serve_command) rows for the connection."""
        with self.meta.read() as conn:
            if conn is None:
                return []
            return conn.execute(
                "SELECT branch, port, NULLIF(TRIM(serve_command), '') FROM dev_server_branches"
                " WHERE connection = ? AND branch IS NOT NULL AND branch != ''", (connection,),
            ).fetchall()

    def set_branch_port(self, connection: str, branch: str, port: Optional[int]) -> None:
        """Pin `branch` to `port`, or unpin it with None. A pin held by
        another branch of the connection is refused: two servers can't
        share a port."""
        with self.meta.write() as conn:
            if port is not None:
                holder = conn.execute(
                    "SELECT branch FROM dev_server_branches WHERE connection = ? AND port = ? AND branch != ?",
                    (connection, port, branch),
                ).fetchone()
                if holder:
                    raise ValueError(f"port {port} is already pinned to {holder[0]}")
            conn.execute("INSERT OR IGNORE INTO connections (name) VALUES (?)", (connection,))
            conn.execute(
                "INSERT INTO dev_server_branches (connection, branch, port) VALUES (?, ?, ?)"
                " ON CONFLICT(connection, branch) DO UPDATE SET port = excluded.port",
                (connection, branch, port),
            )

    def set_e2e_command(self, connection: str, command: str) -> None:
        with self.meta.write() as conn:
            conn.execute("INSERT OR IGNORE INTO connections (name) VALUES (?)", (connection,))
            conn.execute("INSERT OR IGNORE INTO dev_server_settings (connection) VALUES (?)", (connection,))
            conn.execute(
                "UPDATE dev_server_settings SET e2e_command = ? WHERE connection = ?", (command, connection),
            )

    def set_serve_command(self, connection: str, command: str) -> None:
        with self.meta.write() as conn:
            conn.execute("INSERT OR IGNORE INTO connections (name) VALUES (?)", (connection,))
            conn.execute("INSERT OR IGNORE INTO dev_server_settings (connection) VALUES (?)", (connection,))
            conn.execute(
                "UPDATE dev_server_settings SET serve_command = ? WHERE connection = ?", (command, connection),
            )

    # ---- the registry ----

    def all(self) -> list:
        with self.meta.read() as conn:
            if conn is None:
                return []
            rows = conn.execute(f"SELECT {', '.join(_SERVER_COLUMNS)} FROM dev_servers").fetchall()
        return [Server(*r) for r in rows]

    def get(self, worktree_path: str) -> Optional[Server]:
        return next((s for s in self.all() if s.worktree_path == worktree_path), None)

    def _put(self, server: Server) -> None:
        with self.meta.write() as conn:
            if server.connection:
                conn.execute("INSERT OR IGNORE INTO connections (name) VALUES (?)", (server.connection,))
            marks = ", ".join("?" for _ in _SERVER_COLUMNS)
            conn.execute(
                f"INSERT OR REPLACE INTO dev_servers ({', '.join(_SERVER_COLUMNS)}) VALUES ({marks})",
                [getattr(server, c) for c in _SERVER_COLUMNS],
            )

    def _set_status(self, server: Server, status: str, expect: Optional[str] = None) -> None:
        """Update one row's status - only if it still reads `expect`, when
        given, so a reconcile on the UI thread can't overwrite a newer state
        the start thread just wrote."""
        sql = "UPDATE dev_servers SET status = ? WHERE worktree_path = ?"
        params = [status, server.worktree_path]
        if expect is not None:
            sql += " AND status IS ?"
            params.append(expect)
        with self.meta.write() as conn:
            conn.execute(sql, params)
        server.status = status

    def _forget(self, worktree_path: str) -> None:
        with self.meta.write() as conn:
            conn.execute("DELETE FROM dev_servers WHERE worktree_path = ?", (worktree_path,))

    def reconcile(self) -> list:
        """Every server, its status brought up to date: a process killed
        outside dbman shows `exited`, a server that came up shows `running`.
        Cheap enough for every refresh - a signal-0 and a local connect per
        server."""
        servers = self.all()
        for s in servers:
            status = self.observe(s)
            if status != s.status:
                self._set_status(s, status, expect=s.status)
        return servers

    @staticmethod
    def observe(s: Server) -> Optional[str]:
        if s.status == INSTALLING:
            return INSTALLING if s.worktree_path in _installing else "exited"
        if s.status not in (STARTING, RUNNING):
            return s.status
        alive, code = group_alive(s.pid, s.pgid)
        if not alive:
            return _exited(code)
        return RUNNING if s.port and port_open(s.port) else STARTING

    # ---- lifecycle ----

    def pick_port(self, settings: Settings) -> int:
        active = {s.port: s for s in self.all() if self.observe(s) in ACTIVE}
        if settings.port:
            # Pinned: that port or nothing. Another port would be another
            # origin, without the data the pin exists to keep.
            holder = active.get(settings.port)
            if holder is not None:
                raise ValueError(f"port {settings.port} is taken by {holder.branch}'s server ({holder.status})")
            if not port_free(settings.port):
                raise ValueError(f"port {settings.port} is in use by something dbman didn't start")
            return settings.port
        for port in range(settings.port_base, settings.port_base + _PORT_SCAN):
            if port in settings.exclude_ports or port in settings.reserved_ports or port in active:
                continue
            if port_free(port):
                return port
        raise ValueError(f"no free port in {settings.port_base}-{settings.port_base + _PORT_SCAN - 1}")

    def start(self, target: Target, settings: Settings,
              on_change: Callable[[Server], None] = lambda s: None) -> Server:
        """Install if needed, spawn, wait until it answers HTTP. Blocking
        (run it off the UI thread); `on_change` is called after each status
        change so the caller can redraw. Returns the server in its final
        state: running, or exited / install failed / timed out."""
        if not settings.serve_command:
            raise ValueError("no serve command set for this connection")
        path = target.worktree_path
        existing = self.get(path)
        if existing and self.observe(existing) in ACTIVE:
            raise ValueError(f"already {existing.status} at {existing.url}")

        port = self.pick_port(settings)
        command = settings.serve_command.replace("{port}", str(port))
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        log_path = LOG_DIR / f"{_slug(target.connection)}-{_slug(target.branch)}.log"
        needs_install = bool(settings.install_command) and not os.path.isdir(os.path.join(path, "node_modules"))
        server = Server(
            worktree_path=path, connection=target.connection, branch=target.branch, port=port,
            pid=None, pgid=None, url=f"http://localhost:{port}", command=command,
            log_path=str(log_path), started_at=time.strftime("%Y-%m-%d %H:%M:%S"),
            status=INSTALLING if needs_install else STARTING,
        )
        # Registered before installing, so the port is held from now on.
        self._put(server)
        on_change(server)

        with open(log_path, "w") as log:
            if needs_install:
                log.write(f"$ {settings.install_command}\n")
                log.flush()
                _installing.add(path)
                try:
                    code = subprocess.run(
                        settings.install_command, shell=True, cwd=path,
                        stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                    ).returncode
                finally:
                    _installing.discard(path)
                if code != 0:
                    self._set_status(server, f"install failed ({code})")
                    on_change(server)
                    return server
            log.write(f"$ {command}\n")
            log.flush()
            proc = subprocess.Popen(
                command, shell=True, cwd=path, start_new_session=True,
                stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                env={**os.environ, "PORT": str(port)},
            )
        _children[proc.pid] = proc
        # A new session's leader is its own process group.
        server.pid = server.pgid = proc.pid
        server.status = STARTING
        self._put(server)
        on_change(server)

        deadline = time.monotonic() + settings.ready_timeout
        while time.monotonic() < deadline:
            if http_ready(port):
                self._set_status(server, RUNNING)
                on_change(server)
                return server
            alive, code = group_alive(server.pid, server.pgid)
            if not alive:
                self._set_status(server, _exited(code))
                on_change(server)
                return server
            time.sleep(0.5)
        # Up but not answering where it was told to (a port taken after all,
        # a command that ignores {port}): don't leave it running unseen.
        self._kill(server)
        self._set_status(server, "timed out")
        on_change(server)
        return server

    def _kill(self, server: Server) -> None:
        if not server.pgid:
            return
        try:
            os.killpg(server.pgid, signal.SIGTERM)
        except ProcessLookupError:
            return
        except PermissionError:
            return  # the group id was reused by someone else's processes
        deadline = time.monotonic() + STOP_GRACE_SECONDS
        while time.monotonic() < deadline:
            if not group_alive(server.pid, server.pgid)[0]:
                break
            time.sleep(0.1)
        else:
            try:
                os.killpg(server.pgid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        group_alive(server.pid, server.pgid)  # reap our child
        _children.pop(server.pid, None)

    def stop(self, worktree_path: str) -> Optional[Server]:
        """SIGTERM the process group, SIGKILL after STOP_GRACE_SECONDS, and
        drop the row. Blocking for up to that long. Returns what was
        stopped, or None if nothing was registered there."""
        server = self.get(worktree_path)
        if server is None:
            return None
        if server.status in (STARTING, RUNNING):
            self._kill(server)
        self._forget(worktree_path)
        return server


def run_install(path: str, command: str, log_path: Path) -> int:
    """Run an install command in a worktree, output to `log_path`. Blocking.
    Returns its exit code."""
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    with open(log_path, "w") as log:
        log.write(f"$ {command}\n")
        log.flush()
        return subprocess.run(
            command, shell=True, cwd=path,
            stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
        ).returncode


def install_log_path(connection: str, branch: str) -> Path:
    return LOG_DIR / f"{_slug(connection)}-{_slug(branch)}-install.log"


def file_tail(path, lines: int = 5) -> str:
    try:
        with open(path, errors="replace") as f:
            return "".join(f.readlines()[-lines:]).strip()
    except OSError:
        return ""


def log_tail(server: Server, lines: int = 200) -> str:
    if not server.log_path:
        return "(no log)"
    try:
        with open(server.log_path, errors="replace") as f:
            text = f.readlines()[-lines:]
    except OSError as e:
        return f"(can't read {server.log_path}: {e})"
    return "".join(text) or "(empty)"
