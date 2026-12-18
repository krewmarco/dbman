"""Row commands: run a shell command made from the cursor row, and watch it.

A computed column maps a row to a value; a row command maps a row to a
process, and its status comes back into the grid as a column. A binding is
a row in dbman.sqlite's `row_commands` table - (connection, item, name,
command, cwd, exclusive, status_column, approved_command) - edited by browsing that file,
like `computed_columns`.

- `command` is shell text with placeholders for the row's columns, in
  computed columns' spelling: `gh pr checkout {row["#"]}`, `open {row.path}`.
  Only `{row.<col>}` / `{row["<col>"]}` is a placeholder; any other brace
  (`${HOME}`, `{a,b}`) is shell text and left alone. Every value is
  `shlex.quote`d - rows from Notion or GitHub hold text anyone can write,
  so an unquoted value would let a PR title run commands here - and a
  placeholder inside quotes is refused, since quoting it again would break
  it. The whole row is also in $DBMAN_ROW (JSON), for a command that's
  really a script in dbman_plugins/.
- `cwd` is the directory it runs in (`~` expanded, relative to dbman's own
  cwd; placeholders allowed, unquoted since it's not shell). Default: dbman's
  cwd.
- `exclusive`: at most one run of this command at a time across the item's
  rows (e2e's one-suite-per-backend rule, as a setting).
- `status_column`: `no` leaves out the status column, for a launcher whose
  result is just a notify (blank or `yes` shows it).
- `open_on`: what `space` runs it from - `row` (row select mode) and/or
  column names (field mode on that column, and that field in form mode),
  comma-separated. Blank: only the palette. It wins over the provider's own
  row opener and field mode's whole-value viewer.
- `approved_command` is the template as last confirmed. A run whose template
  differs (the first run, or after an edit) shows the template and this
  row's command and asks first: dbman never runs a command nobody has seen.

Runs are jobs: they run to the end, live in this process only (like
e2e.py's), and quitting dbman stops any still going. Status: `running`,
then `ok`, `failed` or `stopped`. The process mechanics are processes.py's.
"""
import ast
import json
import os
import re
import shlex
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

import processes
from computed import _parse_arg
from meta_db import MetaDb
from providers.base import Column, ColumnOption

# Column.source for a row command's status column (see providers/base.py).
SOURCE = "process"

RUNNING, OK, FAILED, STOPPED = "running", "ok", "failed", "stopped"
STATUS_OPTIONS = (
    ColumnOption(RUNNING, "yellow"),
    ColumnOption(OK, "green"),
    ColumnOption(FAILED, "red"),
    ColumnOption(STOPPED, "dim"),
)

_PLACEHOLDER = re.compile(r"""\{(row(?:\.[A-Za-z_]\w*|\[(?:"[^"\\]*"|'[^'\\]*')\]))\}""")
# What a placeholder starts with: one that doesn't then parse ({row.my-col})
# is a mistake to report, not shell text to pass through.
_NEAR_MISS = re.compile(r"\{row[.\[]")


@dataclass(frozen=True)
class RowCommand:
    name: str
    command: Optional[str]
    cwd: Optional[str] = None
    exclusive: bool = False
    approved_command: Optional[str] = None
    # False: no status column (a launcher - the run's end is a notify).
    status_column: bool = True
    # What space runs it from: "row" and/or column names (parse_open_on).
    open_on: tuple = ()

    @property
    def approved(self) -> bool:
        return bool(self.command) and self.command == self.approved_command


# ---- templates ----

def _quote_state(text: str, end: int) -> Optional[str]:
    """The shell quote open at `end` in `text`: "'", '"', or None."""
    quote = None
    i = 0
    while i < end:
        ch = text[i]
        if quote == "'":
            if ch == "'":
                quote = None
        elif ch == "\\":
            i += 1  # escapes the next character, outside quotes and in "..."
        elif quote == '"':
            if ch == '"':
                quote = None
        elif ch in "'\"":
            quote = ch
        i += 1
    return quote


def placeholders(template: str, quoted_ok: bool = False) -> list[tuple[re.Match, str]]:
    """(match, column) for every placeholder. Raises ValueError for one
    inside shell quotes (unless `quoted_ok`, for cwd, which isn't shell)."""
    found = []
    starts = {m.start() for m in _PLACEHOLDER.finditer(template or "")}
    for m in _NEAR_MISS.finditer(template or ""):
        if m.start() not in starts:
            raise ValueError(f"can't read the placeholder at {template[m.start():m.start() + 20]!r}; "
                             'use {row.column} or {row["column name"]}')
    for m in _PLACEHOLDER.finditer(template or ""):
        if not quoted_ok and _quote_state(template, m.start()):
            raise ValueError(f"{m.group(0)} is inside quotes; leave it bare - dbman quotes every value itself")
        arg = _parse_arg(ast.parse(m.group(1), mode="eval").body)
        found.append((m, arg.column))
    return found


def check_template(template: str, columns: Optional[list[str]] = None, quoted_ok: bool = False) -> None:
    """Raises ValueError if `template` can't be rendered: a placeholder in
    quotes, or (given `columns`) one naming a column that isn't there."""
    for _, column in placeholders(template, quoted_ok):
        if columns is not None and column not in columns:
            raise ValueError(f"no column {column!r}; columns are {', '.join(columns)}")


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        return json.dumps(value, default=str)
    return str(value)


def render(template: str, row: dict, quote: bool = True) -> str:
    """The template with each placeholder replaced by that column's value,
    shell-quoted unless `quote` is False (cwd). Raises ValueError for a
    column the row doesn't have."""
    out, last = [], 0
    for m, column in placeholders(template, quoted_ok=not quote):
        if column not in row:
            raise ValueError(f"no column {column!r} in this row")
        value = _text(row[column])
        out.append(template[last:m.start()])
        out.append(shlex.quote(value) if quote else value)
        last = m.end()
    out.append(template[last:])
    return "".join(out)


def resolve_cwd(template: Optional[str], row: dict, base_dir: Optional[Path] = None) -> str:
    base = base_dir or Path.cwd()
    if not (template or "").strip():
        return str(base)
    path = Path(os.path.expanduser(render(template.strip(), row, quote=False)))
    path = path if path.is_absolute() else base / path
    if not path.is_dir():
        raise ValueError(f"no directory {path}")
    return str(path)


def row_id(row_key) -> str:
    """A run's row identity, from the provider's RowKey (or its value).
    CouchDB's {"_id", "_rev"} keeps only _id, since _rev changes on every
    edit and the row would lose its status with it."""
    value = getattr(row_key, "value", row_key)
    if isinstance(value, dict):
        if "_id" in value:
            return str(value["_id"])
        return json.dumps(value, sort_keys=True, default=str)
    return str(value)


# ---- bindings (dbman.sqlite's row_commands) ----

_SELECT = ("SELECT name, command, cwd, exclusive, approved_command, status_column, open_on FROM row_commands"
           " WHERE connection = ? AND item = ? AND name IS NOT NULL AND name != ''")


def parse_open_on(text: Optional[str]) -> tuple:
    """`open_on` as a tuple: "row, claude_session" -> ("row", "claude_session")."""
    return tuple(dict.fromkeys(p.strip() for p in (text or "").split(",") if p.strip()))


def _from_row(r) -> RowCommand:
    name, command, cwd, exclusive, approved, status_column, open_on = r
    return RowCommand(name, (command or "").strip() or None, (cwd or "").strip() or None,
                      bool(exclusive), approved, status_column is None or bool(status_column),
                      parse_open_on(open_on))


def opener(bindings: list, target: str) -> Optional[RowCommand]:
    """The binding `space` runs for `target` ("row", or a column name): the
    first, in id order, with a command and `target` in its open_on."""
    return next((b for b in bindings if b.command and target in b.open_on), None)


def read_bindings(connection: str, item: str, base_dir: Optional[Path] = None) -> list[RowCommand]:
    """One table/view's commands, in id order. A row without a name (a
    fresh `a` row when browsing dbman.sqlite) is skipped; one without a
    command still gets its status column, but can't run."""
    try:
        with MetaDb(base_dir).read() as conn:
            if conn is None:
                return []
            rows = conn.execute(_SELECT + " ORDER BY id", (connection, item)).fetchall()
    except sqlite3.Error:
        return []
    return [_from_row(r) for r in rows]


def get_binding(connection: str, item: str, name: str, base_dir: Optional[Path] = None) -> Optional[RowCommand]:
    return next((b for b in read_bindings(connection, item, base_dir) if b.name == name), None)


def add_binding(connection: str, item: str, name: str, command: Optional[str] = None,
                cwd: Optional[str] = None, exclusive: bool = False, status_column: bool = True,
                base_dir: Optional[Path] = None, open_on: Optional[str] = None) -> None:
    if command:
        check_template(command)
    with MetaDb(base_dir).write() as conn:
        conn.execute("INSERT OR IGNORE INTO connections (name) VALUES (?)", (connection,))
        try:
            conn.execute(
                "INSERT INTO row_commands (connection, item, name, command, cwd, exclusive, status_column, open_on)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (connection, item, name, command, cwd, int(exclusive), int(status_column),
                 ", ".join(parse_open_on(open_on)) or None),
            )
        except sqlite3.IntegrityError:
            raise ValueError(f"a row command named {name!r} already exists") from None


def approve(connection: str, item: str, name: str, command: str, base_dir: Optional[Path] = None) -> None:
    with MetaDb(base_dir).write() as conn:
        conn.execute(
            "UPDATE row_commands SET approved_command = ? WHERE connection = ? AND item = ? AND name = ?",
            (command, connection, item, name),
        )


# ---- runs ----

@dataclass
class Run:
    connection: str
    item: str
    name: str
    row: str  # row_id
    command: str  # rendered
    cwd: str
    log_path: Path
    proc: Any = None
    status: str = RUNNING
    code: Optional[int] = None
    stopped: bool = False
    started: float = field(default_factory=time.time)

    @property
    def active(self) -> bool:
        return self.status == RUNNING


# (connection, item, name, row_id) -> its latest Run, running or finished.
_runs: dict = {}
_lock = threading.Lock()


def get(connection: str, item: str, name: str, row: str) -> Optional[Run]:
    return _runs.get((connection, item, name, row))


def active_run(connection: str, item: str, name: str) -> Optional[Run]:
    return next((r for (c, i, n, _), r in _runs.items() if (c, i, n) == (connection, item, name) and r.active),
                None)


def start(connection: str, item: str, binding: RowCommand, row: str, values: dict,
          base_dir: Optional[Path] = None) -> Run:
    """Render the binding for this row and spawn it; returns at once
    (`wait` blocks until it ends). Raises ValueError when it can't run:
    no command, a bad template or cwd, already running on this row, or
    another row's run of an exclusive command still going."""
    if not binding.command:
        raise ValueError(f"row command {binding.name!r} has no command")
    command = render(binding.command, values)
    cwd = resolve_cwd(binding.cwd, values, base_dir)
    key = (connection, item, binding.name, row)
    with _lock:
        current = _runs.get(key)
        if current is not None and current.active:
            raise ValueError(f"{binding.name} is already running on this row")
        if binding.exclusive:
            busy = active_run(connection, item, binding.name)
            if busy is not None:
                raise ValueError(f"{binding.name} is already running on {busy.row} - one at a time")
        log_path = processes.log_path(connection, f"{item}-{binding.name}-{row}")
        run = Run(connection, item, binding.name, row, command, cwd, log_path)
        env = {
            "DBMAN_ROW": json.dumps(values, default=str),
            "DBMAN_CONNECTION": connection,
            "DBMAN_ITEM": item,
        }
        with processes.open_log(log_path) as log:
            run.proc = processes.spawn(command, cwd, log, env=env)
        _runs[key] = run
        return run


def wait(run: Run) -> Run:
    """Block until the run ends; sets and returns its final status."""
    run.code = processes.wait(run.proc)
    run.status = STOPPED if run.stopped else (OK if run.code == 0 else FAILED)
    return run


def stop(run: Run, grace: float = processes.STOP_GRACE_SECONDS) -> None:
    if not run.active or run.proc is None:
        return
    run.stopped = True
    processes.kill_group(run.proc.pid, run.proc.pid, grace)


def stop_all() -> None:
    """On quit: nothing is left running unwatched."""
    for run in list(_runs.values()):
        stop(run, grace=2)


# ---- the status columns ----

def apply_status(columns: list[Column], rows: list, row_keys: list, bindings: list[RowCommand],
                 connection: str, item: str) -> tuple[list[Column], list, list[str]]:
    """Append one read-only status column per binding that wants one
    (`status_column`): the latest run's status for each row, empty if it
    never ran here. Returns (columns, rows, errors); a name clashing with
    another column is skipped."""
    errors: list[str] = []
    taken = {c.name for c in columns}
    shown = []
    for b in bindings:
        if not b.status_column:
            continue
        if b.name in taken:
            errors.append(f"row command {b.name!r} clashes with a column of that name; no status column")
            continue
        taken.add(b.name)
        shown.append(b)
    if not shown:
        return columns, rows, errors
    ids = [row_id(k) for k in row_keys] if row_keys else [None] * len(rows)
    out_rows = []
    for row, rid in zip(rows, ids):
        statuses = []
        for b in shown:
            run = _runs.get((connection, item, b.name, rid)) if rid is not None else None
            statuses.append(run.status if run else None)
        out_rows.append(tuple(row) + tuple(statuses))
    new_columns = list(columns) + [
        Column(name=b.name, type_name="TEXT", read_only=True, source=SOURCE, options=STATUS_OPTIONS)
        for b in shown
    ]
    return new_columns, out_rows, errors
