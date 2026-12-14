"""A table pane: one open table's state and widgets.

dbman began with one table on screen, so everything about it - which item,
its mode and select mode, filters, sort, paging, the loaded rows, search,
the provider it reads from - lived directly on the App. A second live table
(a linked pane showing the row a reference points at) needs all of that
twice, so it lives here, one TablePane per pane, and DbMan.pane is the one
the keys act on.

The App's ~500 existing `self.current_item`-style references keep working
unchanged: `delegate_pane_state` gives DbMan a property per field below that
reads and writes `self.pane`. New code may use either spelling; code that
must target one particular pane (a timer or worker started in one pane that
may finish after focus moved to the other) should hold the TablePane and use
it directly, since `self.<field>` follows focus.

App-level state stays on the App: the workspace and the saved connection
name, the sidebar, the window title.
"""
from dataclasses import dataclass, field, fields
from typing import Any, Optional

# Widget roles, as the ContentSwitcher's child ids of the first pane. Other
# panes suffix them ("data-table-1"), since ids are app-global in Textual.
TABLE, FORM, SQL, DIAGRAM = "data-table", "form-view", "sql-view", "diagram-view"


@dataclass(eq=False)
class TablePane:
    index: int = 0

    # Where the rows come from. Per pane, because a linked pane may show
    # another connection's table.
    provider: Any = None
    view_settings: Any = None
    lookup_plugin: Any = None

    current_item: Optional[str] = None
    current_type: Optional[str] = None
    mode: str = "view"
    select_mode: str = "field"
    rows_editable: bool = False

    # The loaded page, keyed by the DataTable's row key string.
    row_keys: dict = field(default_factory=dict)
    raw_docs: dict = field(default_factory=dict)
    row_values: dict = field(default_factory=dict)
    # name -> provider Column for the page on screen. The DataTable only
    # carries column name strings, but action_edit_cell and
    # action_filter_column need the column's options/read_only, and
    # re-reading the schema is a network call for Notion.
    columns_by_name: dict = field(default_factory=dict)
    # Every column of dbman's table for the page on screen, hidden ones
    # included (columns_by_name has only the displayed ones) - what a new
    # computed column's name and expression are checked against.
    table_columns: list = field(default_factory=list)
    column_widths: dict = field(default_factory=dict)
    auto_column_widths: dict = field(default_factory=dict)
    fit_column_widths: dict = field(default_factory=dict)

    filters: dict = field(default_factory=dict)
    # A spot-check sample (table_actions.sample_rows): its picks live in
    # filters like any filter; this says which entry is the sample - see
    # DbMan.active_sample.
    sample: Any = None
    sort: list = field(default_factory=list)  # [(column, "asc" | "desc")], single-column for now

    # '/' search over the loaded page. search_cells is every matching cell
    # (what gets highlighted); search_matches is the subset the cursor
    # steps through, which differs by select mode.
    search_term: Optional[str] = None
    search_cells: list = field(default_factory=list)
    search_matches: list = field(default_factory=list)
    search_index: int = 0

    page_size: int = 500
    page_cursor: Any = None
    page_history: list = field(default_factory=list)
    page_has_more: bool = False
    _next_cursor: Any = None

    # Row-reorder batching (capabilities.reorder_row - see
    # DbMan.action_move_row): row_order/rendered_rows mirror the
    # DataTable's current row sequence so J/K can reorder it locally and
    # redraw instantly; the settled order is sent to provider.reorder_rows
    # in one batch call once the moves stop.
    row_order: list = field(default_factory=list)
    rendered_rows: dict = field(default_factory=dict)
    _row_order_dirty: bool = False
    _row_order_sync_target: Any = None
    _row_order_timer: Any = None

    # Set when form mode saves a field in place (form_commit), which
    # updates row_values but not the grid: leaving the form must then
    # reload rather than just swap back (see DbMan.action_toggle_mode).
    _form_saved: bool = False

    # Widgets, set when the pane is composed.
    switcher: Any = None
    table: Any = None
    form: Any = None
    sql: Any = None
    label: Any = None  # the one-line header shown above each pane when split

    def focus_target(self, diagram=None):
        """The widget showing in this pane, to focus."""
        role = self.role_of(self.switcher.current) if self.switcher else None
        return {TABLE: self.table, FORM: self.form, SQL: self.sql, DIAGRAM: diagram}.get(role) or self.table

    def wid(self, role: str) -> str:
        """This pane's widget id for a role (TABLE, FORM, ...)."""
        return role if self.index == 0 else f"{role}-{self.index}"

    def role_of(self, widget_id: Optional[str]) -> Optional[str]:
        """The role a ContentSwitcher child id plays in this pane, or None."""
        for role in (TABLE, FORM, SQL, DIAGRAM):
            if widget_id == self.wid(role):
                return role
        return None

    def owns(self, widget) -> bool:
        """Whether `widget` is inside this pane."""
        node = widget
        while node is not None:
            if node is self.switcher:
                return True
            node = node.parent
        return False


_NOT_STATE = {"index", "switcher", "table", "form", "sql", "label"}
PANE_STATE = tuple(f.name for f in fields(TablePane) if f.name not in _NOT_STATE)


def delegate_pane_state(cls):
    """Class decorator: a property on `cls` per PANE_STATE field, reading
    and writing `self.pane`."""
    for name in PANE_STATE:
        setattr(cls, name, property(
            lambda self, n=name: getattr(self.pane, n),
            lambda self, value, n=name: setattr(self.pane, n, value),
        ))
    return cls
