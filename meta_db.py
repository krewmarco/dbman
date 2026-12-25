"""dbman's own configuration database: `<cwd>/dbman.sqlite`.

One SQLite file holds what used to be split across `dbman.json` (the
connection registry and last session, `workspace.py`) and `.dbman/<name>.json`
(per-item display settings, `view_settings.py`). It is also an ordinary
database - `./dbman dbman.sqlite` browses it like any other - which is why its
tables are *not* `_dbman_`-prefixed: the sidebar filters that prefix out, so
they'd hide themselves. See issue #22.

The stores never cache: every read goes to the file, and every write is one
short transaction. dbman can be browsing this very file through
SqlAlchemyProvider while the stores write to it, and an in-memory copy would
silently overwrite edits made in the grid the next time it saved.

Uses the stdlib `sqlite3` module rather than SQLAlchemy - this is dbman's
bookkeeping, not a provider, and doesn't need reflection or dialects.
"""
import json
import shutil
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Optional

DB_FILENAME = "dbman.sqlite"
LEGACY_WORKSPACE = "dbman.json"
LEGACY_SETTINGS_DIR = ".dbman"

SCHEMA_VERSION = 9
CONFIG_TABLES = (
    "connections", "sessions", "item_settings", "column_settings", "workspace", "csv_directories",
    "computed_columns", "dev_server_settings", "dev_servers", "dev_server_branches",
    "row_commands",
)

# The whole schema, and the one place it lives. Browsing dbman.sqlite shows
# the same DDL in SQL mode ('m'), and these foreign keys are what the
# diagram draws.
#
# Every column in `connections` has a default (or is nullable) so the table
# can take a blank row from 'a' once it's browsable, like any SQLite table
# (see SqlAlchemyProvider.add_row). That's why `name` is a nullable UNIQUE
# rather than the primary key: a blank row has no name yet, and SQLite lets
# any number of rows share a NULL under UNIQUE. Unnamed rows are skipped by
# WorkspaceStore until one is given. A UNIQUE column is a valid foreign-key
# target, so children still reference the *name* - which is what makes a
# rename cascade (ON UPDATE CASCADE) rather than needing to be propagated
# by hand.
CONNECTIONS_DDL = """
CREATE TABLE IF NOT EXISTS connections (
    id INTEGER PRIMARY KEY,
    name TEXT UNIQUE,
    url TEXT,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
    last_used_at TEXT,
    notes TEXT
);
"""
CHILD_DDL = """
-- Separate from `connections` so the on-quit session save never rewrites
-- the row a user edits by hand.
CREATE TABLE IF NOT EXISTS sessions (
    connection TEXT PRIMARY KEY
        REFERENCES connections (name) ON DELETE CASCADE ON UPDATE CASCADE,
    item_name TEXT,
    item_type TEXT,
    mode TEXT,
    select_mode TEXT,
    cursor_row INTEGER,
    cursor_column INTEGER
);
-- One row per table/view that has any saved settings: the parent of its
-- column_settings, so deleting it (or its connection) takes those along.
CREATE TABLE IF NOT EXISTS item_settings (
    connection TEXT NOT NULL
        REFERENCES connections (name) ON DELETE CASCADE ON UPDATE CASCADE,
    item TEXT NOT NULL,
    sort_column TEXT,
    sort_direction TEXT,
    PRIMARY KEY (connection, item)
);
-- One row per column: the relational form of ViewSettings' parallel
-- hidden/widths/order/no_color/fit collections. `position` is the column's
-- index in the saved order, NULL when it has no explicit place. `fit`
-- sizes the column to its longest loaded value, recomputed on every load
-- (so a fixed `width` and `fit` are never both set).
CREATE TABLE IF NOT EXISTS column_settings (
    connection TEXT NOT NULL,
    item TEXT NOT NULL,
    column_name TEXT NOT NULL,
    hidden INTEGER NOT NULL DEFAULT 0,
    width INTEGER,
    position INTEGER,
    no_color INTEGER NOT NULL DEFAULT 0,
    fit INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (connection, item, column_name),
    FOREIGN KEY (connection, item)
        REFERENCES item_settings (connection, item) ON DELETE CASCADE ON UPDATE CASCADE
);
-- Exactly one row. A typed column rather than a key/value table so the
-- last-used connection is a real relation: a rename follows it, and
-- deleting that connection clears it instead of leaving a dangling name.
-- browser / browser_window (v8) say how urls are opened, and
-- browser_window_id is the Chrome window dbman owns (see browser.py).
CREATE TABLE IF NOT EXISTS workspace (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    last_connection TEXT
        REFERENCES connections (name) ON DELETE SET NULL ON UPDATE CASCADE,
    browser TEXT,
    browser_window TEXT,
    browser_window_id TEXT
);
-- The directories a csv:// connection shows the .csv files of (v4). dbman
-- config, edited by browsing this file - so, like `connections`, every
-- column may be NULL and `a` can add a blank row to fill in; CsvProvider
-- skips rows without a path. `connection` must name a saved connection
-- (the foreign key), and DbmanMetaProvider checks each `path` exists. `id`
-- order is display order.
CREATE TABLE IF NOT EXISTS csv_directories (
    id INTEGER PRIMARY KEY,
    connection TEXT
        REFERENCES connections (name) ON DELETE CASCADE ON UPDATE CASCADE,
    path TEXT,
    UNIQUE (connection, path)
);
-- Columns dbman computes rather than reads (v5): `expression` (named
-- `function` before v6) is a call like bst.bst_url(row.ref, row.translation)
-- of a function in <cwd>/dbman_plugins/, shown read-only under `column_name`
-- (see computed.py). Every column may be NULL so `a` adds a blank row; a row
-- without a column name is skipped, one without an expression shows empty,
-- and DbmanMetaProvider checks `expression` parses and imports.
CREATE TABLE IF NOT EXISTS computed_columns (
    id INTEGER PRIMARY KEY,
    connection TEXT
        REFERENCES connections (name) ON DELETE CASCADE ON UPDATE CASCADE,
    item TEXT,
    column_name TEXT,
    expression TEXT,
    UNIQUE (connection, item, column_name)
);
-- Shell commands run from a row (see row_commands.py): `command` is a
-- template like gh pr checkout {row["#"]}, each value shell-quoted; `cwd`
-- where it runs (default: dbman's cwd); `exclusive` 1 for one run at a time
-- across the item's rows. `approved_command` is the template as last
-- confirmed - a different one asks before it runs. `status_column` 0 leaves
-- out the run-status column (a launcher, whose result is a notify anyway);
-- NULL or 1 shows it. `open_on` lists what space runs it from: `row`
-- and/or column names, comma-separated. Every column may be NULL
-- so `a` adds a blank row. A new table needs no schema version: every open
-- creates a missing config table (_restore_tables), so it can't collide
-- with a numbered upgrade made on another branch.
CREATE TABLE IF NOT EXISTS row_commands (
    id INTEGER PRIMARY KEY,
    connection TEXT
        REFERENCES connections (name) ON DELETE CASCADE ON UPDATE CASCADE,
    item TEXT,
    name TEXT,
    command TEXT,
    cwd TEXT,
    exclusive INTEGER,
    approved_command TEXT,
    status_column INTEGER,
    open_on TEXT,
    UNIQUE (connection, item, name)
);
-- How a connection's dev servers are run (v7, see dev_servers.py). An
-- empty serve_command turns them off; "{port}" in it is the picked port
-- (also passed as $PORT). exclude_ports is a comma-separated list.
CREATE TABLE IF NOT EXISTS dev_server_settings (
    connection TEXT PRIMARY KEY
        REFERENCES connections (name) ON DELETE CASCADE ON UPDATE CASCADE,
    serve_command TEXT,
    install_command TEXT,
    port_base INTEGER DEFAULT 5174,
    exclude_ports TEXT DEFAULT '5173',
    open_path TEXT,
    ready_timeout INTEGER DEFAULT 60,
    -- The branch's end-to-end tests, run in its worktree against its dev
    -- server (url in $PW_BASE_URL and {url}). Empty: asked for, pre-filled
    -- with a guess, the first time. (An ADDED_COLUMNS column.)
    e2e_command TEXT
);
-- Per-branch overrides of dev_server_settings (v9). `port` pins the
-- branch to one port - used exactly or not at all, since a browser's
-- stored data belongs to its origin - and keeps it out of every other
-- branch's pick. An empty `serve_command` falls back to the connection's.
-- Every column may be NULL so `a` adds a blank row to fill in.
CREATE TABLE IF NOT EXISTS dev_server_branches (
    id INTEGER PRIMARY KEY,
    connection TEXT
        REFERENCES connections (name) ON DELETE CASCADE ON UPDATE CASCADE,
    branch TEXT,
    port INTEGER,
    serve_command TEXT,
    UNIQUE (connection, branch)
);
-- Every dev server dbman started, one per worktree (v7). Maintained by
-- dev_servers.py, so read-only when browsed. Deleting a connection keeps
-- its rows (SET NULL): forgetting a server that's still running would
-- leave a process nobody can see.
CREATE TABLE IF NOT EXISTS dev_servers (
    worktree_path TEXT PRIMARY KEY,
    connection TEXT
        REFERENCES connections (name) ON DELETE SET NULL ON UPDATE CASCADE,
    branch TEXT,
    port INTEGER,
    pid INTEGER,
    pgid INTEGER,
    url TEXT,
    command TEXT,
    log_path TEXT,
    started_at TEXT,
    status TEXT
);
"""
# Orphaned settings exist in the wild (a `.dbman/<uuid>.json` written before
# --name existed, or a connection since removed). Rather than drop them to
# satisfy the foreign keys, they get a url-less `connections` row: visible
# (and deletable, cascading) when browsing, ignored by the `c` switcher since
# there's nothing to connect to, and adopted if a connection of that name is
# later saved.


class MetaDb:
    """Opens `<base_dir>/dbman.sqlite` on demand. Reads against a file that
    doesn't exist yet return nothing rather than creating it, so a bare
    `dbman` in an empty directory still leaves no trace; the first write
    creates it."""

    def __init__(self, base_dir: Optional[Path] = None):
        self.base_dir = base_dir or Path.cwd()
        self.path = self.base_dir / DB_FILENAME
        migrate_legacy(self.base_dir)

    @contextmanager
    def read(self):
        """Yields a connection, or None when the file doesn't exist yet. An
        existing file is brought up to the current schema first, so a read
        never sees an older table shape."""
        if not self.path.exists():
            yield None
            return
        conn = _open_initialized(self.path)
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def write(self):
        """One transaction: committed on a clean exit, rolled back if the
        body raises. Creates the file (and schema) on first use."""
        conn = _open_initialized(self.path)
        try:
            with _transaction(conn):
                yield conn
        finally:
            conn.close()


@contextmanager
def _transaction(conn: sqlite3.Connection):
    # Explicit, because connections run in autocommit mode (see
    # _open_initialized) and sqlite3's implicit transactions don't cover DDL.
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")


def _execute_ddl(conn: sqlite3.Connection, ddl: str) -> None:
    """Run a multi-statement DDL string inside the caller's transaction.
    Not `executescript`, which commits any open transaction before it runs
    and so would split a schema build or upgrade into separately-committed
    halves."""
    statement = ""
    for line in ddl.splitlines(keepends=True):
        statement += line
        if sqlite3.complete_statement(statement):
            conn.execute(statement)
            statement = ""


def _open_initialized(path: Path) -> sqlite3.Connection:
    """A connection with the schema current and foreign keys enforced.
    SQLite ignores foreign keys unless each connection opts in, and the
    pragma is a no-op inside a transaction - hence autocommit mode and
    setting it only after any schema work."""
    conn = sqlite3.connect(path, timeout=5, isolation_level=None)
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version == 0:
        with _transaction(conn):
            _execute_ddl(conn, CONNECTIONS_DDL + CHILD_DDL)
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
    else:
        # Each step brings the file up one version; v1's rebuild lands on
        # the current schema directly (it recreates every child table from
        # CHILD_DDL).
        if version == 1:
            _upgrade_v1(conn)
        if version == 2:
            _upgrade_v2(conn)
            version = 3
        if version == 3:
            _upgrade_v3(conn)
            version = 4
        if version == 4:
            _upgrade_v4(conn)
            version = 5
        if version == 5:
            _upgrade_v5(conn)
            version = 6
        if version == 6:
            _upgrade_v6(conn)
            version = 7
        if version == 7:
            _upgrade_v7(conn)
            version = 8
        if version == 8:
            _upgrade_v8(conn)
        if _missing_tables(conn):
            _restore_tables(conn)
        _restore_columns(conn)
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


# Plain nullable columns added to an existing table, as (table, column,
# type). These need no schema version: every open adds whichever are missing
# (_restore_columns), the way _restore_tables brings back a missing table.
# So their order against numbered upgrades made on other branches can't
# matter - a numbered step is only needed for what ALTER TABLE ADD COLUMN
# can't do (a rename, a foreign key, a NOT NULL without a default). Each is
# also in the CREATE TABLE above, for a fresh file.
ADDED_COLUMNS = (
    ("dev_server_settings", "e2e_command", "TEXT"),
    ("row_commands", "status_column", "INTEGER"),
    ("row_commands", "open_on", "TEXT"),
)


def _restore_columns(conn: sqlite3.Connection) -> None:
    by_table: dict = {}
    for table, column, sql_type in ADDED_COLUMNS:
        by_table.setdefault(table, []).append((column, sql_type))
    for table, wanted in by_table.items():
        present = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        missing = [(c, t) for c, t in wanted if c not in present]
        if present and missing:  # a missing table is _restore_tables' to rebuild
            with _transaction(conn):
                # Again under the write lock: another dbman may have just
                # added them, and a second ADD COLUMN would fail.
                present = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
                for column, sql_type in wanted:
                    if column not in present:
                        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {sql_type}")


def _missing_tables(conn: sqlite3.Connection) -> set[str]:
    present = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    return set(CONFIG_TABLES) - present


def _restore_tables(conn: sqlite3.Connection) -> None:
    """Recreate any config table that's gone missing - dropped by hand in
    another tool, since DbmanMetaProvider refuses it in dbman - rather than
    let every store call fail with "no such table" while user_version still
    says the schema is current. Surviving child rows whose connection went
    with a dropped `connections` table get a url-less parent, the same
    orphan policy as the legacy import."""
    with _transaction(conn):
        _execute_ddl(conn, CONNECTIONS_DDL + CHILD_DDL)
        conn.execute(
            "INSERT OR IGNORE INTO connections (name)"
            " SELECT connection FROM sessions UNION SELECT connection FROM item_settings"
            " UNION SELECT last_connection FROM workspace WHERE last_connection IS NOT NULL"
        )
        conn.execute(
            "INSERT OR IGNORE INTO item_settings (connection, item)"
            " SELECT DISTINCT connection, item FROM column_settings"
        )


def is_config_db(path: Path) -> bool:
    """Whether `path` is a dbman config database - by name *and* contents,
    so an unrelated file that happens to be called dbman.sqlite is browsed
    as the ordinary database it is. Read-only probe: never creates or
    upgrades anything."""
    if path.name != DB_FILENAME or not path.is_file():
        return False
    try:
        conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
        try:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            present = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        finally:
            conn.close()
    except sqlite3.Error:
        return False
    # Any one config table is enough, not all five: a config db missing a
    # dropped table is exactly what DbmanMetaProvider exists to recover.
    return version >= 1 and bool(present & set(CONFIG_TABLES))


def sqlite_url_path(db_url: str) -> Path:
    """The file a `sqlite:///...` URL names, the way SQLAlchemy reads it:
    everything after the third slash, so `sqlite:////abs/x.db` is
    `/abs/x.db`. Not `urlsplit(...).path`, which keeps a doubled leading
    slash (`//abs/x.db`) that breaks a SQLite `file:` URI built from it."""
    return Path(db_url[len("sqlite:///"):].split("?", 1)[0])


def ensure_schema(path: Path) -> None:
    """Bring an existing config database up to the current schema: upgrade
    an older version, or recreate missing tables."""
    _open_initialized(path).close()


def _upgrade_v1(conn: sqlite3.Connection) -> None:
    """v1 had the same tables with no foreign keys, and `workspace` as
    key/value rows. SQLite can't add a foreign key to an existing table, so
    the four child tables are rebuilt: renamed aside, recreated from
    CHILD_DDL, copied back, dropped. `connections` is unchanged.

    Foreign keys stay off for the rebuild (the default for a fresh
    connection) and are checked once at the end, inside the transaction, so
    a violation rolls the whole upgrade back rather than leaving it half
    done."""
    children = ("sessions", "item_settings", "column_settings", "workspace")
    with _transaction(conn):
        for t in children:
            conn.execute(f"ALTER TABLE {t} RENAME TO v1_{t}")
        _execute_ddl(conn, CHILD_DDL)
        # Orphans get a url-less parent row (see the note under CHILD_DDL),
        # and every column_settings group gets its item_settings parent,
        # which v1 only wrote when a sort was set.
        conn.execute(
            "INSERT OR IGNORE INTO connections (name)"
            " SELECT connection FROM v1_sessions UNION SELECT connection FROM v1_item_settings"
            " UNION SELECT connection FROM v1_column_settings"
        )
        conn.execute("INSERT INTO sessions SELECT * FROM v1_sessions")
        conn.execute("INSERT INTO item_settings SELECT * FROM v1_item_settings")
        conn.execute(
            "INSERT OR IGNORE INTO item_settings (connection, item)"
            " SELECT DISTINCT connection, item FROM v1_column_settings"
        )
        # Named columns, not SELECT *: CHILD_DDL's column_settings has
        # since grown columns v1 never had (`fit`, v3), left at default.
        conn.execute(
            "INSERT INTO column_settings (connection, item, column_name, hidden, width, position, no_color)"
            " SELECT connection, item, column_name, hidden, width, position, no_color FROM v1_column_settings"
        )
        conn.execute(
            "INSERT INTO workspace (id, last_connection)"
            " SELECT 1, value FROM v1_workspace WHERE key = 'last_connection'"
            " AND value IN (SELECT name FROM connections)"
        )
        for t in children:
            conn.execute(f"DROP TABLE v1_{t}")
        violations = conn.execute("PRAGMA foreign_key_check").fetchall()
        if violations:
            raise sqlite3.IntegrityError(f"dbman.sqlite upgrade left foreign key violations: {violations}")
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")


def _upgrade_v2(conn: sqlite3.Connection) -> None:
    """v3 adds column_settings.fit. A plain ADD COLUMN - no foreign key
    involved, so no rebuild. Skipped if the table is gone (_restore_tables
    recreates it from CHILD_DDL, `fit` included) or already has it."""
    with _transaction(conn):
        columns = {row[1] for row in conn.execute("PRAGMA table_info(column_settings)")}
        if columns and "fit" not in columns:
            conn.execute("ALTER TABLE column_settings ADD COLUMN fit INTEGER NOT NULL DEFAULT 0")
        conn.execute("PRAGMA user_version = 3")


def _upgrade_v3(conn: sqlite3.Connection) -> None:
    """v4 adds csv_directories. CHILD_DDL's CREATE TABLE IF NOT EXISTS
    creates exactly the missing table and leaves the rest alone."""
    with _transaction(conn):
        _execute_ddl(conn, CHILD_DDL)
        conn.execute("PRAGMA user_version = 4")


def _upgrade_v4(conn: sqlite3.Connection) -> None:
    """v5 adds computed_columns, the same way v4 added csv_directories."""
    with _transaction(conn):
        _execute_ddl(conn, CHILD_DDL)
        conn.execute("PRAGMA user_version = 5")


def _upgrade_v5(conn: sqlite3.Connection) -> None:
    """v6 renames computed_columns.function to `expression`, since it now
    holds a call with arguments, and respells "module:func" as
    "module.func". A file that went through _upgrade_v4 already has the new
    column from CHILD_DDL, so the rename is skipped there."""
    with _transaction(conn):
        columns = {row[1] for row in conn.execute("PRAGMA table_info(computed_columns)")}
        if "function" in columns:
            conn.execute("ALTER TABLE computed_columns RENAME COLUMN function TO expression")
            conn.execute(
                "UPDATE computed_columns SET expression = replace(expression, ':', '.')"
                " WHERE expression LIKE '%:%' AND expression NOT LIKE '%(%'"
            )
        conn.execute("PRAGMA user_version = 6")


def _upgrade_v6(conn: sqlite3.Connection) -> None:
    """v7 adds dev_server_settings and dev_servers, the same way v4 added
    csv_directories."""
    with _transaction(conn):
        _execute_ddl(conn, CHILD_DDL)
        conn.execute("PRAGMA user_version = 7")


_V8_WORKSPACE_COLUMNS = ("browser", "browser_window", "browser_window_id")


def _upgrade_v7(conn: sqlite3.Connection) -> None:
    """v8 adds the browser settings to `workspace` (see browser.py). Plain
    nullable columns, so ALTER TABLE is enough - no rebuild."""
    with _transaction(conn):
        present = {row[1] for row in conn.execute("PRAGMA table_info(workspace)")}
        for column in _V8_WORKSPACE_COLUMNS:
            if column not in present:
                conn.execute(f"ALTER TABLE workspace ADD COLUMN {column} TEXT")
        conn.execute("PRAGMA user_version = 8")


def _upgrade_v8(conn: sqlite3.Connection) -> None:
    """v9 adds dev_server_branches, the same way v4 added csv_directories."""
    with _transaction(conn):
        _execute_ddl(conn, CHILD_DDL)
        conn.execute("PRAGMA user_version = 9")


def migrate_legacy(base_dir: Path) -> bool:
    """Import `dbman.json` and `.dbman/*.json` into a new `dbman.sqlite`,
    then rename them with a `.bak` suffix. Runs only when `dbman.sqlite`
    doesn't exist yet and there's something to import; returns whether it
    did.

    Built in a temp file and moved into place with one rename, so a crash
    mid-import leaves no half-built database - the next run starts over. The
    legacy files are renamed only after that, so a crash in between leaves
    them in place but ignored (dbman.sqlite exists), never lost."""
    target = base_dir / DB_FILENAME
    workspace_json = base_dir / LEGACY_WORKSPACE
    settings_dir = base_dir / LEGACY_SETTINGS_DIR
    if target.exists():
        return False
    if not workspace_json.is_file() and not settings_dir.is_dir():
        return False

    tmp = base_dir / (DB_FILENAME + ".migrating")
    tmp.unlink(missing_ok=True)
    conn = _open_initialized(tmp)
    try:
        with _transaction(conn):
            _import_workspace(conn, _read_json(workspace_json))
            if settings_dir.is_dir():
                for f in sorted(settings_dir.glob("*.json")):
                    _import_settings(conn, f.stem, _read_json(f))
    finally:
        conn.close()
    tmp.replace(target)

    for legacy in (workspace_json, settings_dir):
        if legacy.exists():
            legacy.rename(_free_backup_path(legacy))
    return True


def _read_json(path: Path) -> dict:
    # Same forgiveness as the JSON stores had: a missing or corrupt file
    # reads as empty rather than blocking startup.
    try:
        loaded = json.loads(path.read_text())
        return loaded if isinstance(loaded, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _free_backup_path(path: Path) -> Path:
    """`<path>.bak`, or `<path>.bak.2`, ... if an earlier migration's
    backup is already there - never overwrite a backup."""
    candidate = path.with_name(path.name + ".bak")
    n = 2
    while candidate.exists():
        candidate = path.with_name(f"{path.name}.bak.{n}")
        n += 1
    return candidate


def _import_workspace(conn: sqlite3.Connection, data: dict) -> None:
    connections = data.get("connections") or {}
    for name, entry in connections.items():
        if not isinstance(entry, dict):
            continue
        conn.execute("INSERT INTO connections (name, url) VALUES (?, ?)", (name, entry.get("url", "")))
        session = entry.get("session")
        if isinstance(session, dict):
            conn.execute(
                "INSERT INTO sessions (connection, item_name, item_type, mode, select_mode,"
                " cursor_row, cursor_column) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (name, session.get("item_name"), session.get("item_type"), session.get("mode"),
                 session.get("select_mode"), session.get("cursor_row"), session.get("cursor_column")),
            )
    last = data.get("last_connection")
    if last in connections:
        conn.execute("INSERT INTO workspace (id, last_connection) VALUES (1, ?)", (last,))


def _import_settings(conn: sqlite3.Connection, connection: str, data: dict) -> None:
    # Local import: view_settings imports this module.
    from view_settings import ViewSettings, write_view_settings
    for item, raw in data.items():
        if not isinstance(raw, dict):
            continue
        settings = ViewSettings(
            hidden=list(raw.get("hidden", [])),
            widths=dict(raw.get("widths", {})),
            order=list(raw.get("order", [])),
            no_color=list(raw.get("no_color", [])),
            sort_column=raw.get("sort_column"),
            sort_direction=raw.get("sort_direction"),
        )
        write_view_settings(conn, connection, item, settings)
