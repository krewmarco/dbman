"""Turning a provider's page into the table dbman shows.

Two steps, kept apart because export wants only the first:

1. source_table: what the table *is* - the provider's columns, each stamped
   with where it came from (Column.source), plus dbman's computed columns.
   This is dbman's table schema, as opposed to the provider schema Schema
   mode (`m`) shows: the provider's columns only, as the backend declares
   them. Per-column facts about the dbman table (source, key, computed
   function) surface in ColumnMetadataTable (`e` in column mode).
2. arrange: how it's laid out - hidden/order from ViewSettings, then key
   columns pinned to the left.

Everything here is UI-side; no provider knows about computed columns or
sources.
"""
from dataclasses import replace
from typing import Optional

import computed
from view_settings import ViewSettings, apply_view_settings


def source_table(columns, rows, source: str, bindings) -> tuple[list, list, list[str]]:
    """(columns, rows, errors): the provider's columns stamped with
    `source` (the connection's name), then one column per computed binding.
    See computed.apply_computed for how a broken binding degrades."""
    columns = [c if c.source else replace(c, source=source) for c in columns]
    if not bindings:
        return columns, rows, []
    return computed.apply_computed(columns, rows, bindings)


def pinned_columns(columns) -> list:
    """The key columns, which stay at the left edge."""
    return [c for c in columns if c.primary_key and c.source != computed.SOURCE]


def arrange(columns, rows, settings: Optional[ViewSettings]) -> tuple[list, list, int]:
    """(display_columns, display_rows, pinned_count). Applies hidden/order,
    then moves visible key columns to the front, keeping their relative
    order. The first `pinned_count` columns are the pinned ones: the caller
    hands that to DataTable.fixed_columns, which keeps them on screen when
    scrolling sideways and paints them with the themed fixed-column style.

    A key column's saved order position is ignored while it's pinned. Hiding
    one (`z`) unpins it with it."""
    columns, rows = apply_view_settings(columns, rows, settings or ViewSettings())
    pinned = pinned_columns(columns)
    if not pinned:
        return columns, rows, 0
    rest = [c for c in columns if c not in pinned]
    ordered = pinned + rest
    indices = [columns.index(c) for c in ordered]
    rows = [[row[i] for i in indices] for row in rows]
    return ordered, rows, len(pinned)


def tree_depths(values: list, parents: list) -> list:
    """Each row's depth in the tree, judged from the row order: a row is a
    child only if its parent is on the path down to it (the parent, or an
    ancestor's later child, came above it with nothing unrelated between).
    Sorting by another column therefore flattens the tree rather than
    drawing it wrong."""
    depths, path = [], []  # path: (value, depth) from the root down
    for value, parent in zip(values, parents):
        depth = 0
        if parent:
            while path and path[-1][0] != parent:
                path.pop()
            depth = path[-1][1] + 1 if path else 0
        if not depth:
            path = []
        path.append((value, depth))
        depths.append(depth)
    return depths


def tree_prefixes(depths: list) -> list:
    """Box-drawing prefixes for rows at `depths` (depth-first order):
    `├─ ` / `└─ ` before a child, `│  ` under an ancestor with more
    children still to come."""
    n = len(depths)
    last = []
    for i, d in enumerate(depths):
        # The last child of its parent if the next row at this depth or
        # shallower is shallower (or there's none).
        j = i + 1
        while j < n and depths[j] > d:
            j += 1
        last.append(j == n or depths[j] < d)
    out, rails = [], []  # rails[k]: an ancestor at depth k+1 has more siblings
    for d, is_last in zip(depths, last):
        if d == 0:
            out.append("")
            rails = []
            continue
        rails = rails[:d - 1]
        out.append("".join("│  " if r else "   " for r in rails) + ("└─ " if is_last else "├─ "))
        rails.append(not is_last)
    return out


def indent_tree(columns, rows, display_columns, display_rows) -> list:
    """display_rows with each tree column's value (Column.tree_parent)
    prefixed by its place in the tree. Depths come from the full rows
    (`columns`/`rows`), since the parent column may be hidden; arrange
    reorders columns, never rows, so the two line up row for row."""
    out = display_rows
    names = [c.name for c in columns]
    for col in display_columns:
        if not col.tree_parent or col.tree_parent not in names:
            continue
        vi, pi = names.index(col.name), names.index(col.tree_parent)
        depths = tree_depths([r[vi] for r in rows], [r[pi] for r in rows])
        if not any(depths):
            continue
        di = display_columns.index(col)
        out = [list(r) for r in out] if out is display_rows else out
        for row, prefix in zip(out, tree_prefixes(depths)):
            if prefix and isinstance(row[di], str):
                row[di] = prefix + row[di]
    return out
