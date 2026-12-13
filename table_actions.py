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

    def notify(self, message, severity="information"):
        self.app.notify(message, severity=severity)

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


async def start_dev_server(ctx: TableContext):
    """Start the cursor row's dev server on a free port. The first time on
    a connection, the serve command is asked for (seeded with a guess) and
    saved - dbman never runs a command nobody has seen."""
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
            return
        servers.set_serve_command(target.connection, command)
        settings = servers.settings(target.connection, target.branch)

    ctx.notify(f"Starting {target.branch}...")
    try:
        server = await asyncio.to_thread(servers.start, target, settings, lambda s: ctx.reload())
    except Exception as e:
        ctx.notify(f"Can't start: {e}", severity="error")
        return
    if server.status == dev_servers.RUNNING:
        url = dev_servers.open_url(server.url, settings.open_path)
        ctx.notify(f"{target.connection} · {target.branch} → {url}")
    else:
        tail = dev_servers.log_tail(server, 5).strip()
        ctx.notify(f"{target.branch}: {server.status}\n{tail}", severity="error")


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
