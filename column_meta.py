"""The column-metadata virtual table: `e` on a selected column.

Completes the select-mode vocabulary. `e` already means "edit the selected
thing" - field mode edits the cell, row mode edits the row (or hands it to
the provider's own app); column mode was the one slot with nothing behind
it, so every column-level property had to claim a top-level key of its own
(`z` hide, `w` width, `o` sort). That namespace is finite and was filling
up; here, adding a property is adding a row.

Distinct from the *provider* schema, which is what Schema mode (`m`) shows:
the backend's own columns as it declares them. This is the column as part of
dbman's table - where its data comes from (Source: a connection's name, or
computed by dbman), whether it's the key, and dbman's own display settings
for it, persisted to dbman.sqlite via ViewSettingsStore.

A computed column's Name and Source are editable too: Source *is* its
expression, e.g. `bst.bst_url(row.ref, row.translation)` (see computed.py),
checked as it's typed against the plugin and the table's columns. A
provider column's Source is a fact - the connection it comes from.

Any column can declare References: the column in some saved connection's
table whose values it holds (relations.py). `e` picks it in three steps -
connection, table or view, column - and connects to the chosen connection
only once it's picked.

See PLANNING_space-vs-edit-keybinding.md, whose follow-on section proposed
exactly this slot for per-column configuration.
"""
from dataclasses import replace

from rich.text import Text

import computed
import relations
from cell_render import COMPUTED_GLYPH, KEY_GLYPH, REFERENCE_GLYPH
from providers.base import Column, ColumnOption
from view_settings import rename_column
from virtual_table import RowEdit, VirtualRow, VirtualTable

YES = Text("yes", style="green")
NO = Text("no", style="grey62")
NONE = Text("—", style="grey62")

# Fixed-choice settings edit like an enum column: `e` picks from these.
YES_NO = (ColumnOption("yes", "green"), ColumnOption("no", "gray"))
SORT_OPTIONS = (ColumnOption("ascending"), ColumnOption("descending"), ColumnOption("none"))
NO_REFERENCE = "(no reference)"


class ColumnMetadataTable(VirtualTable):
    """Rows are one column's properties. `e` sets the selected one - a pick
    for fixed choices, typed text for Width - and `space` is its quick
    action (see open_row).

    Writes straight through to the ViewSettingsStore on each change, rather
    than batching until save, so it behaves like the single-key actions it
    supersedes (`z`/`w`/`o` each persist immediately). result() reports
    whether anything changed so the caller knows to re-render the table.
    """

    hint = "e edits · space toggles or cycles · escape closes"
    commits_immediately = True

    # Rows the provider owns: facts about the column, not preferences.
    # Shown because they're the context for the editable rows below (a
    # Colored row only makes sense once you can see the column has options)
    # and because a read-only column is worth knowing before you try to edit.
    def __init__(self, column: Column, item_name: str, view_settings_store,
                 visible_column_count: int, auto_width=None, fit_width=None,
                 computed_expression=None, table_columns=(), relation=None, catalog=None):
        self.column = column
        # The expression behind a computed column, which is its Source.
        self.computed_expression = computed_expression
        # Every column of dbman's table (hidden included): what a Source
        # may reference and a new Name mustn't collide with.
        self.table_columns = list(table_columns)
        self.item_name = item_name
        self.store = view_settings_store
        self.settings = view_settings_store.get(item_name)
        self.visible_column_count = visible_column_count
        # What this column would be sized at with no override - shown next
        # to "auto" so there's a number to start from, which is the one
        # affordance the retired `w` dialog had that this didn't.
        self.auto_width = auto_width
        # The longest loaded value's width, for the same reason: "fit (87)"
        # says what typing `fit` would get you before you type it.
        self.fit_width = fit_width
        # This column's declared relation (relations.Relation), and where a
        # new one can point (relations.RelationCatalog; None: not offered).
        self.relation = relation
        self.catalog = catalog
        self.title = f"Column: {column.name}"
        self.changed = False
        self.error = None

    def columns(self) -> list[Column]:
        return [Column("Property", "text"), Column("Value", "text")]

    def _width_value(self):
        strategy = self._width_name()
        # auto and fit show the width they currently come to; a manual
        # width is already a number.
        number = {"auto": self.auto_width, "fit": self.fit_width}.get(strategy)
        if number is None:
            return Text(strategy)
        return Text.assemble(strategy, (f" ({number})", "grey62"))

    @property
    def is_computed(self):
        return self.column.source == computed.SOURCE

    def _source_value(self):
        if not self.is_computed:
            return Text(self.column.source or "?", style="grey62")
        if not self.computed_expression:
            return Text.assemble(f"{COMPUTED_GLYPH} ", ("no expression yet - e to set", "grey62"))
        return Text(f"{COMPUTED_GLYPH} {self.computed_expression}")

    def _references_value(self):
        if not self.relation:
            return NONE
        return Text(f"{REFERENCE_GLYPH} {self.relation.label()}")

    def _sort_value(self):
        name = self._sort_name()
        return NONE if name == "none" else Text(name)

    def rows(self) -> list[VirtualRow]:
        col = self.column
        if self.is_computed:
            # dbman's own column, so its name and source are its to change.
            rows = [
                VirtualRow("name", [Text("Name"), Text(col.name)]),
                VirtualRow("source", [Text("Source"), self._source_value()]),
            ]
        else:
            rows = [VirtualRow(None, [Text("Source", style="grey62"), self._source_value()])]
        if col.primary_key and not self.is_computed:
            rows.append(VirtualRow(None, [
                Text("Key", style="grey62"), Text(f"{KEY_GLYPH} primary key, pinned left", style="grey62"),
            ]))
        if self.catalog is not None or self.relation:
            rows.append(VirtualRow("references", [Text("References"), self._references_value()]))
        rows += [
            VirtualRow(None, [Text("Type", style="grey62"), Text(str(col.type_name), style="grey62")]),
            VirtualRow(None, [Text("Editable", style="grey62"), (NO if col.read_only else YES)]),
        ]
        if col.options:
            rows.append(VirtualRow(None, [
                Text("Options", style="grey62"), Text(str(len(col.options)), style="grey62"),
            ]))
        rows.append(VirtualRow("hidden", [Text("Hidden"), YES if col.name in self.settings.hidden else NO]))
        if col.options:
            # Only offered where it does something: colors come from an
            # option set, so a plain text column has nothing to turn off.
            rows.append(VirtualRow("colored", [
                Text("Colored"), NO if col.name in self.settings.no_color else YES,
            ]))
        rows.append(VirtualRow("width", [Text("Width"), self._width_value()]))
        rows.append(VirtualRow("sort", [Text("Sort"), self._sort_value()]))
        if self.error:
            rows.append(VirtualRow(None, [Text("!", style="red"), Text(self.error, style="red")]))
        return rows

    def _save(self):
        self.store.save(self.item_name, self.settings)
        self.changed = True

    # `space` is each row's quick action: flip a yes/no, cycle the sort,
    # swing Width between its two automatic strategies. `e` (edit_row)
    # sets any value outright, including the ones space can't reach - a
    # manual width.
    def open_row(self, key):
        self.error = None
        if key == "hidden":
            self.error = self._set_hidden(self.column.name not in self.settings.hidden)
        elif key == "colored":
            self._set_colored(self.column.name in self.settings.no_color)
        elif key == "sort":
            self._set_sort(self._SORT_CYCLE[self._sort_name()])
        elif key == "width":
            # auto <-> fit; a manual width goes back to auto.
            self._apply_width("fit" if self._width_name() == "auto" else "auto")
        # Anything else is a read-only fact or the error row: re-rendering
        # is still right, since it clears a stale error.
        return True

    def edit_row(self, key):
        self.error = None
        name = self.column.name
        if key == "source":
            return RowEdit(
                f"Source for {name}: module.func(row.column, ...) - see PLUGINS for functions",
                self.computed_expression or "", self._set_expression,
            )
        if key == "name":
            return RowEdit(f"Rename {name}", name, self._rename)
        if key == "references":
            return self._references_edit()
        if key == "hidden":
            return RowEdit(f"Hide {name}?", "yes" if name in self.settings.hidden else "no",
                           lambda v: self._set_hidden(v == "yes"), YES_NO)
        if key == "colored":
            return RowEdit(f"Color {name}'s options?", "no" if name in self.settings.no_color else "yes",
                           lambda v: self._set_colored(v == "yes"), YES_NO)
        if key == "sort":
            return RowEdit(f"Sort by {name}", self._sort_name(), self._set_sort, SORT_OPTIONS)
        if key == "width":
            auto = "" if self.auto_width is None else f" ({self.auto_width})"
            fit = "" if self.fit_width is None else f" ({self.fit_width})"
            return RowEdit(
                f"Width for {name}: auto{auto}, fit{fit}, or a number",
                self._width_name(), self._apply_width,
            )
        return None

    def _set_expression(self, text):
        """The Source on-edit hook. Checked before it's saved - parses, the
        function exists, the arguments fit it, the columns exist - so a
        mistake is refused here with the reason rather than turning every
        cell into #ERR. Blank clears it, leaving an empty column."""
        text = text.strip()
        if text:
            others = [c for c in self.table_columns if c != self.column.name]
            try:
                computed.compile_expression(text, columns=others)
            except ValueError as e:
                return str(e)
            text = str(computed.parse_expression(text))
        computed.set_expression(self.store.connection, self.item_name, self.column.name, text or None)
        self.computed_expression = text or None
        self.changed = True
        return None

    # ---- References: connection, then item, then column ----

    def _references_edit(self):
        if self.catalog is None:
            return None
        names = self.catalog.connections()
        options = tuple(ColumnOption(n) for n in names) + (ColumnOption(NO_REFERENCE, "gray"),)
        current = self.relation.target_connection if self.relation else NO_REFERENCE
        return RowEdit(f"{self.column.name} holds values from which connection?",
                       current, self._pick_connection, options)

    def _pick_connection(self, connection):
        if connection == NO_REFERENCE:
            if self.relation:
                relations.clear_relation(self.store.connection, self.item_name, self.column.name)
                self.relation = None
                self.changed = True
            return None
        try:
            items = self.catalog.items(connection)
        except ValueError as e:
            return str(e)
        if not items:
            return f"{connection} has no tables or views"
        current = (self.relation.target_item
                   if self.relation and self.relation.target_connection == connection else items[0][0])
        options = tuple(ColumnOption(i, "default" if t == "table" else "gray") for i, t in items)
        return RowEdit(f"Which table or view in {connection}? (views in gray)", current,
                       lambda item: self._pick_item(connection, item), options)

    def _pick_item(self, connection, item):
        try:
            cols = self.catalog.columns(connection, item)
        except ValueError as e:
            return str(e)
        if not cols:
            return f"{item} has no columns"
        same = self.relation and self.relation.target[:2] == (connection, item)
        current = self.relation.target_column if same else cols[0].name  # keys sort first
        options = tuple(ColumnOption(c.name, "yellow" if c.primary_key else "default") for c in cols)
        return RowEdit(f"Which column of {item} do {self.column.name}'s values match? (keys in yellow)",
                       current, lambda col: self._pick_column(connection, item, col), options)

    def _pick_column(self, connection, item, column):
        relation = relations.Relation(self.store.connection, self.item_name, self.column.name,
                                      connection, item, column)
        relations.set_relation(relation)
        self.relation = relation
        self.changed = True
        return None

    def _rename(self, text):
        old, new = self.column.name, text.strip()
        if not new:
            return "Name the column"
        if new == old:
            return None
        if new in self.table_columns:
            return f"There's already a column named '{new}'"
        try:
            computed.rename_binding(self.store.connection, self.item_name, old, new)
        except ValueError as e:
            return str(e)
        relations.rename_column(self.store.connection, self.item_name, old, new)
        rename_column(self.settings, old, new)
        self._save()
        self.table_columns = [new if c == old else c for c in self.table_columns]
        self.column = replace(self.column, name=new)
        self.title = f"Column: {new}"
        return None

    def _set_hidden(self, hide: bool):
        name = self.column.name
        if not hide:
            if name in self.settings.hidden:
                self.settings.hidden.remove(name)
        elif name not in self.settings.hidden:
            # Same guard as action_hide_column: a table with every column
            # hidden has no cursor to un-hide them from.
            if self.visible_column_count <= 1:
                return "Cannot hide the last visible column"
            self.settings.hidden.append(name)
        self._save()
        return None

    def _set_colored(self, colored: bool):
        name = self.column.name
        if colored and name in self.settings.no_color:
            self.settings.no_color.remove(name)
        elif not colored and name not in self.settings.no_color:
            self.settings.no_color.append(name)
        self._save()
        return None

    def _width_name(self):
        name = self.column.name
        if name in self.settings.widths:
            return str(self.settings.widths[name])
        return "fit" if name in self.settings.fit else "auto"

    def _apply_width(self, text):
        """The Width on-edit hook: one of three strategies, by what was
        typed. `auto` (or blank) sizes to the average value, capped;
        `fit` to the longest value, uncapped; a number is that width. Each
        replaces the others."""
        text = text.strip().lower()
        name = self.column.name
        if text in ("", "auto", "fit"):
            self.settings.widths.pop(name, None)
            if text == "fit":
                if name not in self.settings.fit:
                    self.settings.fit.append(name)
            elif name in self.settings.fit:
                self.settings.fit.remove(name)
        else:
            try:
                value = int(text)
            except ValueError:
                return f"'{text}' isn't auto, fit, or a number"
            if value < 1:
                return "Width must be at least 1"
            self.settings.widths[name] = value
            if name in self.settings.fit:
                self.settings.fit.remove(name)
        self._save()
        return None

    # Sort is a property of the table (one column at a time), so setting
    # it here also clears it off whichever column held it.
    _SORT_CYCLE = {"none": "ascending", "ascending": "descending", "descending": "none"}

    def _sort_name(self):
        if self.settings.sort_column != self.column.name:
            return "none"
        return "descending" if self.settings.sort_direction == "desc" else "ascending"

    def _set_sort(self, value):
        if value == "none":
            if self.settings.sort_column == self.column.name:
                self.settings.sort_column, self.settings.sort_direction = None, None
        else:
            direction = "desc" if value == "descending" else "asc"
            self.settings.sort_column, self.settings.sort_direction = self.column.name, direction
        self._save()
        return None

    def result(self):
        return self.changed
