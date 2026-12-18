"""Actions over dbman's current table, run from the command palette
(ctrl+p) rather than a key of their own - things done now and then, where
the finite key namespace isn't worth spending.

An action is an `async` function taking a `TableContext`: async because
asking the user something mid-action is `await ctx.prompt(...)`, which
needs Textual's push_screen_wait and so a worker. TableContext is the
whole surface an action sees, so it's what a user-scriptable action API
would grow from - deliberately internal until a few more actions have
shaped it.
"""
import asyncio
import math
import random
from typing import Optional

import browser
import dev_servers
import e2e
import processes
import row_commands

PAGE_SIZE = 500


def parse_sample_size(text: str, total: int) -> tuple[Optional[int], Optional[str]]:
    """'10' or '10%' -> (rows to sample, None), else (None, error). A
    percentage rounds up, so 10% of 5 rows is 1, never 0."""
    text = text.strip()
    percent = text.endswith("%")
    number = text[:-1].strip() if percent else text
    try:
        value = float(number) if percent else int(number)
    except ValueError:
        return None, "Enter a row count (10) or a percentage (10%)"
    if value <= 0:
        return None, "The sample needs at least one row"
    if percent:
        if value > 100:
            return None, "A percentage can't be over 100%"
        return math.ceil(total * value / 100), None
    return int(value), None


def key_column(columns, rows) -> Optional[str]:
    """The column a sample is filtered on: one whose values tell every
    matching row apart, since the sample is stored as a filter on it. The
    provider's key column if it does (it nearly always will), else the
    first column that happens to (a CSV's `id`), else None."""
    def identifies_rows(index):
        values = [row[index] for row in rows]
        if any(v is None or v == "" or isinstance(v, (dict, list)) for v in values):
            return False
        return len({str(v) for v in values}) == len(values)

    ordered = sorted(range(len(columns)), key=lambda i: not columns[i].primary_key)
    for index in ordered:
        if identifies_rows(index):
            return columns[index].name
    return None


class TableContext:
    """The current table as an action sees it: what's loaded, every row
    the filters match, and the few things an action can do about it."""

    def __init__(self, app):
        self.app = app
        self.provider = app.provider
        self.item = app.current_item
        self.item_type = app.current_type
        self.filters = dict(app.filters)
        # Captured now: an action can outlive the cursor staying put (a dev
        # server takes a minute to come up).
        self.row_key = app.cursor_row_key()
        self.row_values = app.cursor_source_values()
        # The saved connection name - what dbman.sqlite's per-item config
        # (computed columns, row commands) is keyed by.
        self.connection = app.view_settings.connection

    def notify(self, message, severity="information", timeout=None):
        if timeout is None:
            self.app.notify(message, severity=severity)
        else:
            self.app.notify(message, severity=severity, timeout=timeout)

    def matching_rows(self, filters: dict) -> tuple[list, list]:
        """(columns, rows) of every row `filters` match, across all pages -
        not just the page on screen. Pages through the provider's own
        cursor, since page_size=None isn't "everything" on every backend
        (Mango _find and Notion's query both default to a page)."""
        provider = self.app.provider
        columns, rows, cursor = [], [], None
        while True:
            page = provider.get_page(self.item, self.item_type, filters, cursor=cursor, page_size=PAGE_SIZE)
            columns = page.columns
            rows.extend(page.rows)
            if not page.has_more or not page.next_cursor:
                return columns, rows
            cursor = page.next_cursor

    async def prompt(self, title: str, value: str, parse) -> Optional[object]:
        """Ask for one line of text. `parse(text)` returns (result, error);
        an error keeps the prompt open with what was typed. Returns the
        result, or None if cancelled."""
        from virtual_table import PromptScreen, RowEdit
        parsed = []

        def apply(text):
            result, error = parse(text)
            if error:
                return error
            parsed.append(result)
            return None

        accepted = await self.app.push_screen_wait(PromptScreen(RowEdit(title, value, apply)))
        return parsed[-1] if accepted and parsed else None

    def reload(self):
        """Redraw the table, if it's still the one this action started on
        and nothing is open over it. Safe from any thread."""
        def go():
            app = self.app
            if (app.provider is self.provider and app.current_item == self.item
                    and app.current_type == self.item_type and app.mode in ("view", "form")
                    and len(app.screen_stack) == 1):
                app.load_item(self.item, self.item_type)
        self._on_ui(go)

    def _on_ui(self, fn):
        import threading
        if threading.get_ident() == self.app._thread_id:
            fn()
        else:
            self.app.call_from_thread(fn)

    async def confirm(self, message: str, button_label: str) -> bool:
        return bool(await self.app.push_screen_wait(self.app.confirm_screen(message, button_label)))

    def show_text(self, title: str, text: str):
        self.app.show_text(title, text)

    def apply_filters(self, filters: dict, sample=None):
        self.app.filters = filters
        self.app.sample = sample
        self.app.reset_paging()
        self.app.load_item(self.item, self.item_type)


async def sample_rows(ctx: TableContext):
    """Spot-check: narrow the table to a random N (or N%) of the rows the
    current filters match. The picks are stored as a filter on the key
    column, so the sample stays put while its records are edited - a
    random ORDER BY would reshuffle on every reload. Running it again on a
    sampled table draws a fresh sample from the same filters."""
    active = ctx.app.active_sample()
    base_filters = dict(ctx.filters)
    if active:
        base_filters.pop(active["column"], None)
    try:
        columns, rows = ctx.matching_rows(base_filters)
    except Exception as e:
        ctx.notify(f"Sample failed: {e}", severity="error")
        return
    if not rows:
        ctx.notify("No rows match the current filters", severity="error")
        return
    column = key_column(columns, rows)
    if column is None:
        ctx.notify("No column tells these rows apart, so a sample can't be filtered on", severity="error")
        return
    total = len(rows)
    size = await ctx.prompt(
        f"Sample how many of {total} rows? (a count, or a percentage like 10%)",
        str(active["size"]) if active else "10",
        lambda text: parse_sample_size(text, total),
    )
    if size is None:
        return
    size = min(size, total)
    index = [c.name for c in columns].index(column)
    picks = [str(row[index]) for row in random.sample(rows, size)]
    ctx.apply_filters(
        {**base_filters, column: picks},
        sample={"column": column, "ids": picks, "size": size, "total": total},
    )
    ctx.notify(f"Showing a random {size} of {total} rows (filtered on '{column}'; F clears)")


# ---- dev servers (issue #29; dev_servers.py does the work) ----

def _target(ctx: TableContext):
    """The cursor row's dev_servers.Target, or None after saying why."""
    if ctx.row_key is None or ctx.row_key.value is None:
        ctx.notify("No row selected", severity="error")
        return None
    try:
        return ctx.provider.dev_server_target(ctx.item, ctx.item_type, ctx.row_key)
    except Exception as e:
        ctx.notify(str(e), severity="error")
        return None


async def _new_worktree(ctx: TableContext, title: str, install: bool) -> Optional[str]:
    """Ask where, create the cursor row's worktree, optionally install.
    Returns the path, or None (cancelled, or failed and said why)."""
    branch = ctx.row_key.value
    provider = ctx.provider
    path = await ctx.prompt(
        title, provider.suggest_worktree_path(branch),
        lambda text: (text.strip(), None) if text.strip() else (None, "Enter a folder"),
    )
    if path is None:
        return None
    try:
        path = await asyncio.to_thread(provider.create_worktree, branch, path)
    except Exception as e:
        ctx.notify(f"Can't create the worktree: {e}", severity="error")
        return None
    ctx.reload()
    ctx.notify(f"{branch} → {path}")
    if install:
        settings = provider.dev_servers.settings(provider.connection_name, branch)
        if settings.install_command:
            log_path = dev_servers.install_log_path(provider.connection_name, branch)
            ctx.notify(f"Running {settings.install_command} in {branch}...")
            code = await asyncio.to_thread(dev_servers.run_install, path, settings.install_command, log_path)
            if code:
                ctx.notify(f"{settings.install_command} failed ({code}), see {log_path}\n"
                           f"{processes.file_tail(log_path)}", severity="error")
            else:
                ctx.notify(f"{branch}: {settings.install_command} done")
    return path


async def create_worktree(ctx: TableContext):
    """A worktree for the cursor row's branch, then its install command."""
    if ctx.row_key is None or ctx.row_key.value is None:
        ctx.notify("No row selected", severity="error")
        return
    branch = ctx.row_key.value
    if not ctx.provider.can_create_worktree(branch):
        ctx.notify(f"{branch} already has a worktree", severity="error")
        return
    await _new_worktree(ctx, f"New worktree for {branch}:", install=True)


async def start_dev_server(ctx: TableContext):
    """Start the cursor row's dev server on a free port. The first time on
    a connection, the serve command is asked for (seeded with a guess) and
    saved - dbman never runs a command nobody has seen. A row without a
    worktree is offered one first."""
    await _start_server(ctx)


async def _start_server(ctx: TableContext):
    """start_dev_server's body. Returns the server if it came up running,
    else None (cancelled, refused, or failed - each already said why)."""
    if (ctx.row_key is not None and ctx.row_key.value is not None
            and hasattr(ctx.provider, "can_create_worktree")
            and ctx.provider.can_create_worktree(ctx.row_key.value)):
        # No install here: start runs it when node_modules is missing, and
        # shows it as the server's `installing` status.
        made = await _new_worktree(
            ctx, f"{ctx.row_key.value} has no worktree. Create one at (esc cancels):", install=False)
        if made is None:
            return
    target = _target(ctx)
    if target is None:
        return
    servers = ctx.provider.dev_servers
    settings = servers.settings(target.connection, target.branch)
    if not settings.serve_command:
        root = getattr(ctx.provider, "root", target.worktree_path)
        command = await ctx.prompt(
            f"Serve command for '{target.connection}' ({{port}} is the picked port; saved in dbman.sqlite)",
            dev_servers.guess_commands(root)[1],
            lambda text: (text.strip(), None) if text.strip() else (None, "Enter a command"),
        )
        if command is None:
            return None
        servers.set_serve_command(target.connection, command)
        settings = servers.settings(target.connection, target.branch)

    ctx.notify(f"Starting {target.branch}...")
    try:
        server = await asyncio.to_thread(servers.start, target, settings, lambda s: ctx.reload())
    except Exception as e:
        ctx.notify(f"Can't start: {e}", severity="error")
        return None
    if server.status == dev_servers.RUNNING:
        url = dev_servers.open_url(server.url, settings.open_path)
        ctx.notify(f"{target.connection} · {target.branch} → {url}")
        return server
    tail = dev_servers.log_tail(server, 5).strip()
    ctx.notify(f"{target.branch}: {server.status}\n{tail}", severity="error")
    return None


# ---- e2e runs (e2e.py does the work) ----

# connection -> the extra arguments last used, offered again next time.
_last_e2e_args: dict = {}


def _keep_blank(text: str) -> tuple:
    """For a prompt where blank is a real answer: wrapped in a list, so
    it isn't mistaken for a cancel."""
    return [text.strip()], None


async def run_e2e(ctx: TableContext):
    """Run the connection's e2e command in the cursor row's worktree,
    against the row's own dev server (started first if it isn't running).
    The command is asked for and saved the first time, like the serve
    command; each run can add arguments (a test file, --grep ...)."""
    provider = ctx.provider
    connection = provider.connection_name
    busy = e2e.active_for(connection)
    if busy:
        ctx.notify(f"An e2e run is already going on {busy.branch} - one at a time, since every "
                   "branch's server shares the same backend", severity="error")
        return
    if ctx.row_key is None or ctx.row_key.value is None:
        ctx.notify("No row selected", severity="error")
        return
    branch = ctx.row_key.value

    server = None
    try:
        target = provider.dev_server_target(ctx.item, ctx.item_type, ctx.row_key)
        current = provider.dev_servers.get(target.worktree_path)
        if current and provider.dev_servers.observe(current) == dev_servers.RUNNING:
            server = current
    except ValueError:
        pass  # no worktree yet: _start_server offers one
    if server is None:
        server = await _start_server(ctx)
        if server is None:
            return
        target = provider.dev_server_target(ctx.item, ctx.item_type, ctx.row_key)

    servers = provider.dev_servers
    settings = servers.settings(connection, branch)
    command = settings.e2e_command
    if not command:
        command = await ctx.prompt(
            f"E2E command for '{connection}' (runs in the worktree; the server's url is in "
            "$PW_BASE_URL and {url}; saved in dbman.sqlite)",
            e2e.guess_command(getattr(provider, "root", target.worktree_path)),
            lambda text: (text.strip(), None) if text.strip() else (None, "Enter a command"),
        )
        if command is None:
            return
        servers.set_e2e_command(connection, command)
    answer = await ctx.prompt(
        f"Run `{command}` on {branch} against {server.url} - extra arguments? (blank: the whole suite)",
        _last_e2e_args.get(connection, ""), _keep_blank,
    )
    if answer is None:
        return
    extra = answer[0]
    _last_e2e_args[connection] = extra
    try:
        run = e2e.start(connection, branch, target.worktree_path, command, server.url, extra)
    except Exception as e:
        ctx.notify(f"Can't run e2e: {e}", severity="error")
        return
    ctx.reload()
    ctx.notify(f"e2e running on {branch} (show e2e log to follow it)")
    await asyncio.to_thread(e2e.wait, run)
    ctx.reload()
    if run.status.startswith("passed"):
        ctx.notify(f"{branch} e2e: {run.status}")
    elif run.status != "stopped":
        ctx.notify(f"{branch} e2e: {run.status}\n{e2e.result_tail(run)}", severity="error", timeout=15)


def _e2e_run(ctx: TableContext):
    branch = ctx.row_key.value if ctx.row_key else None
    try:
        path = ctx.provider.dev_server_target(ctx.item, ctx.item_type, ctx.row_key).worktree_path
    except Exception:
        path = None
    run = e2e.get(path) if path else None
    if run is None:
        ctx.notify(f"{branch or 'This row'} has no e2e run", severity="error")
    return run


async def stop_e2e(ctx: TableContext):
    run = _e2e_run(ctx)
    if run is None:
        return
    if not run.active:
        ctx.notify(f"{run.branch}'s e2e run already ended: {run.status}", severity="error")
        return
    await asyncio.to_thread(e2e.stop, run)
    ctx.notify(f"Stopped {run.branch}'s e2e run")


async def show_e2e_log(ctx: TableContext):
    run = _e2e_run(ctx)
    if run is None:
        return
    ctx.show_text(f"{run.branch} e2e · {run.status} · {run.log_path}",
                  processes.file_tail(run.log_path, 300) or "(empty)")


def parse_port(text: str) -> tuple:
    """For a prompt: a port, or blank for none. (value, error); the value
    is a list so a blank (unpin) isn't mistaken for a cancel."""
    text = text.strip()
    if not text:
        return [None], None
    if not text.isdigit() or not 0 < int(text) < 65536:
        return None, "Enter a port (1-65535), or leave it blank to unpin"
    return [int(text)], None


async def pin_dev_server_port(ctx: TableContext):
    """Always run the cursor row's branch on one port - for a browser
    holding data for that origin, or a port something else (a tailnet
    proxy) points at. Saved in dbman.sqlite's dev_server_branches."""
    target = _target(ctx)
    if target is None:
        return
    servers = ctx.provider.dev_servers
    current = servers.settings(target.connection, target.branch).port
    answer = await ctx.prompt(
        f"Port for {target.branch}'s dev server (blank: pick a free one each time)",
        str(current or ""), parse_port,
    )
    if answer is None:
        return
    port = answer[0]
    try:
        servers.set_branch_port(target.connection, target.branch, port)
    except Exception as e:
        ctx.notify(f"Can't pin: {e}", severity="error")
        return
    running = servers.get(target.worktree_path)
    restart = " (restart its server to move it)" if running and running.active and running.port != port else ""
    ctx.notify(f"{target.branch} → port {port}{restart}" if port else f"{target.branch} unpinned{restart}")


async def stop_dev_server(ctx: TableContext):
    target = _target(ctx)
    if target is None:
        return
    try:
        server = await asyncio.to_thread(ctx.provider.dev_servers.stop, target.worktree_path)
    except Exception as e:
        ctx.notify(f"Can't stop: {e}", severity="error")
        return
    if server is None:
        ctx.notify(f"{target.branch} has no dev server", severity="error")
        return
    ctx.reload()
    ctx.notify(f"Stopped {target.branch} ({server.url})")


async def show_server_log(ctx: TableContext):
    target = _target(ctx)
    if target is None:
        return
    server = ctx.provider.dev_servers.get(target.worktree_path)
    if server is None:
        ctx.notify(f"{target.branch} has no dev server", severity="error")
        return
    ctx.show_text(f"{target.branch} · {server.status} · {server.log_path}", dev_servers.log_tail(server))


async def open_pr(ctx: TableContext):
    branch = ctx.row_key.value if ctx.row_key else None
    url = ctx.provider.pr_url(branch) if branch else None
    if not url:
        ctx.notify(f"{branch or 'This row'} has no PR", severity="error")
        return
    try:
        browser.open_url(url)
    except Exception as e:
        ctx.notify(f"Could not open in browser: {e}", severity="error")
        return
    ctx.notify("Opened PR in browser")


# ---- row commands (row_commands.py) ----

def _row_command_target(ctx: TableContext, name: str):
    """(binding, row_id), or None after saying why not."""
    binding = row_commands.get_binding(ctx.connection, ctx.item, name)
    if binding is None or not binding.command:
        ctx.notify(f"Row command {name!r} is gone or has no command", severity="error")
        return None
    if ctx.row_key is None or ctx.row_key.value is None or ctx.row_values is None:
        ctx.notify("No row selected", severity="error")
        return None
    return binding, row_commands.row_id(ctx.row_key)


async def run_row_command(ctx: TableContext, name: str):
    """Run a row command for the cursor row: render it, ask first if the
    template hasn't been approved (or changed since), spawn it, and report
    how it ended. The status column follows along."""
    target = _row_command_target(ctx, name)
    if target is None:
        return
    binding, row = target
    try:
        rendered = row_commands.render(binding.command, ctx.row_values)
        cwd = row_commands.resolve_cwd(binding.cwd, ctx.row_values)
    except ValueError as e:
        ctx.notify(f"Can't run {name}: {e}", severity="error")
        return
    if not binding.approved:
        ok = await ctx.confirm(
            f"Run this command? It runs again without asking until it's changed.\n\n"
            f"template:  {binding.command}\nthis row:  {rendered}\nin:        {cwd}",
            "Run",
        )
        if not ok:
            return
        row_commands.approve(ctx.connection, ctx.item, name, binding.command)
    try:
        run = row_commands.start(ctx.connection, ctx.item, binding, row, ctx.row_values)
    except Exception as e:
        ctx.notify(f"Can't run {name}: {e}", severity="error")
        return
    ctx.reload()
    ctx.notify(f"{name}: $ {run.command}")
    await asyncio.to_thread(row_commands.wait, run)
    ctx.reload()
    if run.status == row_commands.OK:
        ctx.notify(f"{name}: ok\n{processes.file_tail(run.log_path, 3)}")
    elif run.status == row_commands.FAILED:
        ctx.notify(f"{name}: failed ({run.code})\n{processes.file_tail(run.log_path, 8)}",
                   severity="error", timeout=15)


def _latest_run(ctx: TableContext, name: str):
    if ctx.row_key is None or ctx.row_key.value is None:
        return None
    return row_commands.get(ctx.connection, ctx.item, name, row_commands.row_id(ctx.row_key))


async def stop_row_command(ctx: TableContext, name: str):
    run = _latest_run(ctx, name)
    if run is None or not run.active:
        ctx.notify(f"No {name} run going on this row", severity="error")
        return
    await asyncio.to_thread(row_commands.stop, run)
    ctx.reload()
    ctx.notify(f"Stopped {name}")


async def show_row_command_log(ctx: TableContext, name: str):
    run = _latest_run(ctx, name)
    if run is None:
        ctx.notify(f"{name} hasn't run on this row", severity="error")
        return
    ctx.show_text(f"{name} · {run.status} · {run.log_path}", processes.log_tail(run.log_path, 300))
