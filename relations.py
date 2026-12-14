"""Declared relationships between columns, possibly across connections.

A relation says `column` of `item` (in `connection`) holds values of
`target_column` of `target_item` (in `target_connection`): a branch's `pr`
pointing at a GitHub `pull_requests` row, say. Neither side's schema can
declare that - the two live in different backends - so dbman owns it, one
row per column in dbman.sqlite's `relations` table. Set with the References
row of ColumnMetadataTable (`e` in column mode), or by browsing dbman.sqlite.

This module only stores and describes them; the grid marks a referencing
column's header (Column.references). What a relation is *for* - following
a reference to its row in a linked pane, drawing it in the diagram - is
built on top of this.
"""
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from meta_db import MetaDb

ARROW = "→"


@dataclass(frozen=True)
class Relation:
    connection: str
    item: str
    column: str
    target_connection: str
    target_item: str
    target_column: str

    @property
    def target(self) -> tuple:
        return (self.target_connection, self.target_item, self.target_column)

    def label(self) -> str:
        """`github › pull_requests › number`, the connection left out when
        it's this one's own."""
        parts = [self.target_item, self.target_column]
        if self.target_connection != self.connection:
            parts.insert(0, self.target_connection)
        return " › ".join(parts)


def read_relations(connection: str, item: str, base_dir: Optional[Path] = None) -> dict:
    """column name -> Relation for one table/view. Incomplete rows (a fresh
    `a` row when browsing dbman.sqlite) are skipped."""
    with MetaDb(base_dir).read() as conn:
        if conn is None:
            return {}
        try:
            rows = conn.execute(
                "SELECT column_name, target_connection, target_item, target_column FROM relations"
                " WHERE connection = ? AND item = ?"
                " AND column_name != '' AND target_connection != ''"
                " AND target_item != '' AND target_column != ''",
                (connection, item),
            ).fetchall()
        except sqlite3.OperationalError:
            return {}  # a file written by an older dbman, not yet upgraded
    return {col: Relation(connection, item, col, tc, ti, tcol) for col, tc, ti, tcol in rows}


def set_relation(relation: Relation, base_dir: Optional[Path] = None) -> None:
    with MetaDb(base_dir).write() as conn:
        for name in {relation.connection, relation.target_connection}:
            conn.execute("INSERT OR IGNORE INTO connections (name) VALUES (?)", (name,))
        conn.execute(
            "INSERT INTO relations (connection, item, column_name, target_connection, target_item, target_column)"
            " VALUES (?, ?, ?, ?, ?, ?)"
            " ON CONFLICT (connection, item, column_name) DO UPDATE SET"
            " target_connection = excluded.target_connection, target_item = excluded.target_item,"
            " target_column = excluded.target_column",
            (relation.connection, relation.item, relation.column, *relation.target),
        )


def clear_relation(connection: str, item: str, column: str, base_dir: Optional[Path] = None) -> None:
    with MetaDb(base_dir).write() as conn:
        conn.execute(
            "DELETE FROM relations WHERE connection = ? AND item = ? AND column_name = ?",
            (connection, item, column),
        )


def rename_column(connection: str, item: str, old: str, new: str, base_dir: Optional[Path] = None) -> None:
    """Carry a column's relation (as the referencing side) to its new name,
    and keep relations pointing at it pointing at it."""
    with MetaDb(base_dir).write() as conn:
        conn.execute(
            "UPDATE relations SET column_name = ? WHERE connection = ? AND item = ? AND column_name = ?",
            (new, connection, item, old),
        )
        conn.execute(
            "UPDATE relations SET target_column = ?"
            " WHERE target_connection = ? AND target_item = ? AND target_column = ?",
            (new, connection, item, old),
        )


class RelationCatalog:
    """What a relation can point at: every saved connection's tables, views
    and columns. Connecting to another connection is real work (a network
    round trip for GitHub or Notion), so it happens only when that
    connection is picked, and each provider is kept for reuse.

    `urls` is name -> url (WorkspaceStore.connection_urls); `connect` makes
    a provider from (url, name), i.e. providers.create_provider; `providers`
    seeds the cache - the current connection's own provider, at least."""

    def __init__(self, urls: dict, connect: Callable, providers: Optional[dict] = None):
        self.urls = dict(urls)
        self.connect = connect
        self.providers = providers if providers is not None else {}

    def connections(self) -> list:
        names = list(self.urls)
        names += [n for n in self.providers if n not in self.urls]
        return names

    def provider(self, name: str):
        """The connection's provider; raises ValueError with a readable
        reason if it can't connect."""
        if name not in self.providers:
            url = self.urls.get(name)
            if not url:
                raise ValueError(f"no saved connection named {name!r}")
            try:
                self.providers[name] = self.connect(url, name)
            except Exception as e:
                raise ValueError(f"couldn't connect to {name}: {_first_line(e)}") from None
        return self.providers[name]

    def items(self, name: str) -> list:
        """[(item, item_type)]: tables, then views."""
        p = self.provider(name)
        try:
            return [(t, "table") for t in p.list_tables()] + [(v, "view") for v in p.list_views()]
        except Exception as e:  # a lazily connecting provider fails here, not above
            raise ValueError(f"couldn't list {name}'s tables: {_first_line(e)}") from None

    def columns(self, name: str, item: str) -> list:
        """The item's provider columns, key columns first."""
        p = self.provider(name)
        item_type = dict(self.items(name)).get(item)
        if item_type is None:
            raise ValueError(f"{name} has no table or view named {item!r}")
        try:
            cols = p.get_schema(item, item_type)
        except Exception as e:
            raise ValueError(f"couldn't read {item}'s columns: {_first_line(e)}") from None
        return sorted(cols, key=lambda c: not c.primary_key)


def _first_line(error: Exception) -> str:
    """Driver errors run to SQL echoes and doc links; a notify wants the
    first line."""
    text = str(error).strip()
    return text.splitlines()[0] if text else type(error).__name__
