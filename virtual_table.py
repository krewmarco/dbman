"""Virtual tables: table-shaped UI over rows that don't come from a Provider.

dbman's premise is that everything is a table, so the fast, already-learned
vocabulary (row cursor, j/k, filter, an opener on the selected row) should
apply to things that aren't database rows at all - the option set of an enum
column, a column's own display settings, a plugin's config.

Deliberately *not* built on the `Provider` ABC. A Provider is ~25 methods of
schema reflection, cursor paging, capabilities and write paths; a list of 18
Notion select options needs none of it, and making every future virtual
table implement that surface would be a tax with no payer. The contract here
is five methods, only two of them required.

The keys follow the main table and PLANNING_space-vs-edit-keybinding.md's
split: `e` changes the selected row's value (edit_row), `space` is the
opener (open_row). What opening *means* is the table's business, and where
there's nothing to "see more truly" it's the row's natural quick action -
an option picker ticks the row, a yes/no setting flips, a sort cycles -
which is why open_row returns whether anything changed.
"""
import fnmatch
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, Callable, Optional

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.coordinate import Coordinate
from textual.screen import ModalScreen
from textual.widgets import Button, DataTable, Input, Label

from cell_render import option_text
from providers.base import Column


@dataclass
class RowEdit:
    """Returned by edit_row: how `e` changes the selected row, decided the
    way the main table's `e` decides for a column. With `options` it's a
    pick from them (an OptionPickerTable, like an enum column's cell);
    without, a one-line text box seeded with `value`.

    Either way the chosen text goes to `apply`, the on-edit hook, which
    interprets it ("fit", "45", "auto" are all one Width) and returns an
    error message to refuse it - the text box then stays open with what was
    typed - or None. A cancelled edit never calls it.

    `apply` may instead return another RowEdit: the next step of a chained
    edit, opened as soon as this one closes (a relation's target is picked
    as connection, then table, then column). Cancelling any step abandons
    the rest; earlier steps should only record their choice, not save."""
    title: str
    value: str
    apply: Callable[[str], Optional[str]]
    options: tuple = ()


@dataclass
class VirtualRow:
    """`key` is the row's stable identity - it survives filtering and
    re-rendering, and is what open_row is handed. `cells` are positionally
    aligned with columns() and may be plain values or Rich renderables."""
    key: Any
    cells: list


def cell_matches(value, term: str) -> bool:
    """Does one cell match the on-screen search term? See matches() for the
    semantics; this is the per-cell half, shared with dbman's table search
    ('/') so the two can't drift apart."""
    term = term.strip().lower()
    if not term:
        return True
    text = (value.plain if isinstance(value, Text) else str(value if value is not None else "")).lower()
    return fnmatch.fnmatch(text, f"*{term}*")


def matches(cells: list, term: str) -> bool:
    """Filter one row against the search box, case-insensitively, against
    the rendered text of every cell - so a term can hit any column without
    the user picking one first.

    The term is matched as a fragment with '*'/'?' acting as wildcards
    inside it, i.e. implicitly surrounded by '*'. So "13" finds
    "13. Auth & Collaboration" and so does "auth*", which is the useful
    reading of both in a search box.

    Note this is deliberately *looser* than the whole-string glob the main
    table's text filter box uses, where "*Timeline*" needs its own stars.
    That one builds a stored, re-applied query over rows the app may never
    have seen; this one narrows a short list already on screen, where making
    someone anchor a search they can see the results of is just friction."""
    if not term.strip():
        return True
    return any(cell_matches(cell, term) for cell in cells)


class VirtualTable(ABC):
    """Implement this, hand it to VirtualTableScreen. See OptionPickerTable."""

    title = "Table"
    # Shown under the title; a one-liner telling the user what space does here.
    hint = "space toggles · enter saves"
    # True when the opener writes through immediately rather than the screen
    # collecting a value to hand back on save. Such a table has nothing to
    # cancel - closing it can only report what already happened - so the
    # screen drops the Save/Clear buttons and dismisses result() however it
    # is closed, escape included.
    commits_immediately = False

    @abstractmethod
    def columns(self) -> list[Column]:
        ...

    @abstractmethod
    def rows(self) -> list[VirtualRow]:
        ...

    def open_row(self, key):
        """The opener - what `space` does to the selected row. Return True
        if the table's contents changed and it should be re-rendered."""
        return False

    def edit_row(self, key) -> Optional[RowEdit]:
        """What `e` does to the selected row; None means the row is
        read-only."""
        return None

    def clear(self) -> None:
        """What the Clear button does. No-op unless the table has a notion
        of being emptied (a picker's selection, say)."""

    def result(self):
        """The value the screen dismisses with on save."""
        return None


class OptionPickerTable(VirtualTable):
    """Pick from an enum column's declared option set (Column.options).

    One table serves both arities. In single mode, toggling a row clears the
    others - so `select`/`status` editing, `multi_select` editing, and
    filtering any of them are the same screen rather than three.

    Selections live here, in a set keyed by option name, rather than being
    read back off the widget at save time. That's what makes filtering safe:
    narrowing the view to "auth*" can't drop a tick made under "13", which
    is exactly what a widget-owned selection would have done."""

    def __init__(self, title, options, selected, multi: bool, allow_none: bool = True):
        self.title = title
        self.options = list(options)
        self.multi = multi
        self.allow_none = allow_none and not multi
        names = {o.name for o in self.options}
        self.selected = {s for s in selected if s in names}
        # A Value column only earns its place when some option's value
        # actually differs from its display name (a relational FK lookup's
        # (display, key) pairs). For Notion's options the name *is* the
        # value, and a column repeating Name on every row is pure noise.
        self._show_value = any(getattr(o, "value", o.name) != o.name for o in self.options)
        self.hint = (
            "space toggles · f filters · enter saves"
            if multi else
            "space picks · f filters · enter saves"
        )

    NONE_KEY = "\x00none"

    def columns(self) -> list[Column]:
        cols = [Column("Sel", "bool"), Column("Name", "text")]
        if self._show_value:
            cols.append(Column("Value", "text"))
        return cols

    def rows(self) -> list[VirtualRow]:
        out = []
        for opt in self.options:
            cells = [
                "✓" if opt.name in self.selected else "",
                option_text(opt.name, getattr(opt, "color", None)),
            ]
            if self._show_value:
                cells.append(str(getattr(opt, "value", opt.name)))
            out.append(VirtualRow(opt.name, cells))
        if self.allow_none:
            cells = ["✓" if not self.selected else "", Text("(none)", style="italic dim")]
            if self._show_value:
                cells.append("")
            out.append(VirtualRow(self.NONE_KEY, cells))
        return out

    def open_row(self, key) -> bool:
        if key == self.NONE_KEY:
            self.selected.clear()
        elif self.multi:
            self.selected.symmetric_difference_update({key})
        else:
            # Always select, never toggle off. Re-picking used to clear the
            # value, which made space-to-confirm on the already-selected
            # option silently empty the property - on Notion, a real write.
            # The (none) row is the way to empty a single-select, and it's
            # right there.
            self.selected = {key}
        return True

    def clear(self) -> None:
        self.selected.clear()

    def result(self):
        if self.multi:
            return [o.name for o in self.options if o.name in self.selected]
        return next((o.name for o in self.options if o.name in self.selected), "")


class VirtualTableScreen(ModalScreen):
    """Render a VirtualTable modally with dbman's own table vocabulary.

    Row-select by default, because the row is the unit a virtual table deals
    in - there's no cell to edit. j/k mirror the app's navigation; they need
    an explicit binding here because Textual's ModalScreen doesn't fall
    through to App-level bindings at all (see ConnectionSwitcherScreen, which
    hit the same thing). `f` focuses the filter box, matching the main app's
    filter key, and enter/escape from it hands focus back to the table so
    j/k/space stay immediate."""

    BINDINGS = [
        Binding("j", "cursor_down", "Down", show=False),
        Binding("k", "cursor_up", "Up", show=False),
        Binding("space", "open_row", "Open", show=False),
        Binding("e", "edit_row", "Edit", show=False),
        Binding("f", "focus_filter", "Filter", show=False),
        # '/' is the app's search key, and in a modal list the two verbs
        # collapse: there's one list, entirely on screen, so narrowing it
        # *is* finding in it. The filter/search split exists in the main
        # table because filtering there costs a provider round trip and
        # changes which rows exist; neither is true here.
        Binding("slash", "focus_filter", "Search", show=False),
        Binding("escape", "cancel", "Cancel", show=False),
    ]

    CSS = """
    VirtualTableScreen {
        background: rgba(0, 0, 0, 0.5);
        align: center middle;
    }
    #vt-dialog {
        background: $panel;
        border: thick $primary;
        padding: 1 2;
        width: 64;
        height: auto;
        max-height: 80%;
    }
    #vt-title { text-style: bold; }
    #vt-hint { color: $text-muted; margin-bottom: 1; }
    #vt-filter { margin-bottom: 1; }
    #vt-table { height: auto; max-height: 18; }
    #vt-buttons { align: right middle; margin-top: 1; }
    #vt-buttons Button { margin-left: 1; }
    """

    def __init__(self, table: VirtualTable, edit_key=None):
        super().__init__()
        self.table = table
        # Open straight into editing this row, as if `e` were pressed on it:
        # a just-added computed column's next step is always its Source.
        self.edit_key = edit_key
        self._keys: list = []  # visible row keys, positionally aligned with the DataTable

    def compose(self) -> ComposeResult:
        with Vertical(id="vt-dialog"):
            yield Label(self.table.title, id="vt-title")
            yield Label(self.table.hint, id="vt-hint")
            # Hidden until `f`, like the main table's filter: an always-on
            # box is a permanent row of chrome for something most visits to
            # this screen never use, and it makes the list start lower.
            filter_box = Input(placeholder="Filter (try 'auth*' or '13')", id="vt-filter")
            filter_box.display = False
            yield filter_box
            yield DataTable(id="vt-table", cursor_type="row")
            with Horizontal(id="vt-buttons"):
                if self.table.commits_immediately:
                    yield Button("Close", variant="primary", id="vt-cancel")
                else:
                    yield Button("Cancel", id="vt-cancel")
                    yield Button("Clear", variant="warning", id="vt-clear")
                    yield Button("Save", variant="success", id="vt-save")

    def on_mount(self):
        self._populate(keep_key=self.edit_key)
        self.query_one("#vt-table", DataTable).focus()
        if self.edit_key is not None and self.edit_key in self._keys:
            self.call_after_refresh(self.action_edit_row)

    def _populate(self, keep_key=None):
        """Rebuild the DataTable from the VirtualTable, honouring the filter
        box and keeping the cursor on `keep_key` if it's still visible.

        Named _populate, not _render: Widget._render is Textual's own
        internal "turn render() into a Visual" hook, and shadowing it on a
        Screen makes the whole screen render as None - which surfaces a long
        way from the cause, as an AttributeError on NoneType.render_strips
        deep inside the styles cache."""
        table = self.query_one("#vt-table", DataTable)
        term = self.query_one("#vt-filter", Input).value
        table.clear(columns=True)
        for col in self.table.columns():
            table.add_column(col.name, key=col.name, width=3 if col.type_name == "bool" else None)
        self._keys = []
        for row in self.table.rows():
            if not matches(row.cells, term):
                continue
            table.add_row(*row.cells, key=str(len(self._keys)))
            self._keys.append(row.key)
        # Read-only rows all have key None, so None names no row.
        if keep_key is not None and keep_key in self._keys:
            table.cursor_coordinate = Coordinate(self._keys.index(keep_key), 0)

    def _selected_key(self):
        table = self.query_one("#vt-table", DataTable)
        index = table.cursor_coordinate.row
        return self._keys[index] if 0 <= index < len(self._keys) else None

    def action_cursor_down(self):
        self.query_one("#vt-table", DataTable).action_cursor_down()

    def action_cursor_up(self):
        self.query_one("#vt-table", DataTable).action_cursor_up()

    def action_open_row(self):
        key = self._selected_key()
        if key is None:
            return
        if self.table.open_row(key):
            self._populate(keep_key=key)

    def action_edit_row(self):
        key = self._selected_key()
        edit = self.table.edit_row(key) if key is not None else None
        if edit is None:
            self.notify("This row is read-only", severity="warning")
            return
        self._run_edit(edit, key)

    def _run_edit(self, edit: RowEdit, key):
        if not edit.options:
            def typed(outcome):
                if isinstance(outcome, RowEdit):
                    self._run_edit(outcome, key)
                elif outcome:
                    self._populate(keep_key=key)
            self.app.push_screen(PromptScreen(edit), typed)
            return

        def picked(value):
            # None is a cancel; "" can't happen without a (none) row.
            if not value:
                return
            outcome = edit.apply(value)
            if isinstance(outcome, RowEdit):
                self._run_edit(outcome, key)
                return
            if outcome:
                self.notify(outcome, severity="error")
            self._populate(keep_key=key)
        picker = OptionPickerTable(edit.title, edit.options, [edit.value], multi=False, allow_none=False)
        self.app.push_screen(VirtualTableScreen(picker), picked)

    def action_focus_filter(self):
        box = self.query_one("#vt-filter", Input)
        box.display = True
        box.focus()

    def _hide_filter_if_empty(self):
        """Leaving an empty box puts the chrome away again; a box with a
        term in it stays visible, since it's explaining the shortened list."""
        box = self.query_one("#vt-filter", Input)
        if not box.value.strip():
            box.display = False

    def action_cancel(self):
        box = self.query_one("#vt-filter", Input)
        if box.has_focus:
            # Escape in the filter box backs out of filtering, not out of
            # the whole screen - losing a half-made selection to a stray
            # escape would be a nasty way to learn the difference.
            box.value = ""
            box.display = False
            self.query_one("#vt-table", DataTable).focus()
            return
        self.dismiss(self.table.result() if self.table.commits_immediately else None)

    def on_input_changed(self, event: Input.Changed) -> None:
        self._populate(keep_key=self._selected_key())

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self._hide_filter_if_empty()
        self.query_one("#vt-table", DataTable).focus()

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        if self.table.commits_immediately:
            # Nothing to commit - the work is already done - and enter
            # neither edits nor opens: changing a value takes `e`, and its
            # quick action takes space, as in the main table. Closing on it
            # would make the row cursor feel like a trapdoor.
            return
        # Enter on a row saves, matching the main app's "enter commits" feel.
        self.dismiss(self.table.result())

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "vt-save":
            self.dismiss(self.table.result())
        elif event.button.id == "vt-clear":
            self.table.clear()
            self.dismiss(self.table.result())
        else:
            # Through action_cancel, not a bare dismiss(None): on a
            # commits_immediately table the work is already done, and
            # dismissing None told the caller nothing changed - so the
            # settings were written and the display never refreshed.
            # Escape went through action_cancel and worked; the Close
            # button didn't, which is a confusing way for it to differ.
            self.action_cancel()

    def key_escape(self) -> None:
        self.action_cancel()


class PromptScreen(ModalScreen):
    """One-line input for a text RowEdit. Local to this module rather than
    reusing dbman's EditCellScreen, which would make virtual_table import
    dbman and close an import cycle. Dismisses True once `apply` accepts
    the text; a refusal stays open with the error, so the typing isn't
    lost."""

    CSS = """
    PromptScreen { background: rgba(0, 0, 0, 0.3); align: center middle; }
    #prompt-dialog {
        background: $panel; border: thick $primary;
        padding: 1 2; width: 60%; min-width: 50; max-width: 110; height: auto;
    }
    #prompt-title { text-style: bold; margin-bottom: 1; }
    """

    def __init__(self, prompt: RowEdit):
        super().__init__()
        self.prompt = prompt

    def compose(self) -> ComposeResult:
        with Vertical(id="prompt-dialog"):
            yield Label(self.prompt.title, id="prompt-title")
            yield Input(value=self.prompt.value, id="prompt-input")

    def on_mount(self):
        self.query_one(Input).focus()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        outcome = self.prompt.apply(event.value)
        if isinstance(outcome, RowEdit):
            self.dismiss(outcome)  # the next step of a chained edit
            return
        if outcome:
            self.notify(outcome, severity="error")
            return
        self.dismiss(True)

    def key_escape(self) -> None:
        self.dismiss(False)
