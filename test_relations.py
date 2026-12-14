"""Tests for relations.py and the References row of column_meta.py.

    venv/bin/python3 -m unittest test_relations

Works in a temp dir (dbman.sqlite is per-cwd), with two throwaway SQLite
databases as the connections a relation points between.
"""
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

import relations
import table_model
from cell_render import header_text
from column_meta import NO_REFERENCE, ColumnMetadataTable
from meta_db import MetaDb
from providers import create_provider
from providers.base import Column
from view_settings import ViewSettingsStore
from virtual_table import RowEdit
from workspace import WorkspaceStore


class TempCwd(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_cwd = os.getcwd()
        os.chdir(self.tmp.name)
        self.base = Path(self.tmp.name)

    def tearDown(self):
        os.chdir(self.old_cwd)
        self.tmp.cleanup()


class StoreTest(TempCwd):

    def rel(self, column="pr", target_column="number"):
        return relations.Relation("work", "work", column, "gh", "pull_requests", target_column)

    def test_set_update_clear(self):
        relations.set_relation(self.rel())
        self.assertEqual(relations.read_relations("work", "work"), {"pr": self.rel()})
        relations.set_relation(self.rel(target_column="url"))  # one per column: replaces
        self.assertEqual(relations.read_relations("work", "work")["pr"].target_column, "url")
        relations.clear_relation("work", "work", "pr")
        self.assertEqual(relations.read_relations("work", "work"), {})

    def test_rename_carries_both_ends(self):
        relations.set_relation(self.rel())
        relations.set_relation(relations.Relation("gh", "pull_requests", "number", "work", "work", "pr"))
        relations.rename_column("work", "work", "pr", "pr_number")
        self.assertEqual(set(relations.read_relations("work", "work")), {"pr_number"})
        back = relations.read_relations("gh", "pull_requests")["number"]
        self.assertEqual(back.target_column, "pr_number")

    def test_connection_rename_cascades(self):
        relations.set_relation(self.rel())
        with MetaDb(self.base).write() as conn:
            conn.execute("UPDATE connections SET name = 'github' WHERE name = 'gh'")
        self.assertEqual(relations.read_relations("work", "work")["pr"].target_connection, "github")

    def test_label(self):
        self.assertEqual(self.rel().label(), "gh › pull_requests › number")
        same = relations.Relation("gh", "a", "x", "gh", "b", "id")
        self.assertEqual(same.label(), "b › id")

    def test_added_to_an_existing_file_without_a_version_bump(self):
        """A dbman.sqlite from before relations (any version) gets the
        table on open, through the missing-table path."""
        relations.set_relation(self.rel())
        path = self.base / "dbman.sqlite"
        with sqlite3.connect(path) as conn:
            conn.execute("DROP TABLE relations")
        self.assertEqual(relations.read_relations("work", "work"), {})  # read: recreated, empty
        relations.set_relation(self.rel())
        self.assertIn("pr", relations.read_relations("work", "work"))


class CatalogAndChainTest(TempCwd):
    """Two SQLite connections: `shop` (orders.customer_id) and `crm`
    (customers.id), saved in the workspace like real ones."""

    def setUp(self):
        super().setUp()
        for name, ddl in (("shop", "CREATE TABLE orders (id INTEGER PRIMARY KEY, customer_id INTEGER)"),
                          ("crm", "CREATE TABLE customers (id INTEGER PRIMARY KEY, name TEXT);"
                                  "CREATE VIEW vips AS SELECT * FROM customers")):
            with sqlite3.connect(self.base / f"{name}.db") as conn:
                conn.executescript(ddl)
        self.ws = WorkspaceStore(self.base)
        for name in ("shop", "crm"):
            self.ws.upsert_connection(name, str(self.base / f"{name}.db"))
        self.shop = create_provider(self.ws.connection_urls()["shop"], "shop")
        self.catalog = relations.RelationCatalog(self.ws.connection_urls(), create_provider, {"shop": self.shop})
        self.opened = []

    def tearDown(self):
        for p in self.catalog.providers.values():
            p.engine.dispose()
        super().tearDown()

    def table(self, relation=None):
        column = Column("customer_id", "INTEGER", source="shop")
        return ColumnMetadataTable(column, "orders", ViewSettingsStore("shop", self.base), 2,
                                   relation=relation, catalog=self.catalog)

    def test_catalog(self):
        self.assertEqual(self.catalog.connections(), ["shop", "crm"])
        self.assertEqual(self.catalog.items("crm"), [("customers", "table"), ("vips", "view")])
        self.assertEqual([c.name for c in self.catalog.columns("crm", "customers")], ["id", "name"])
        with self.assertRaises(ValueError):
            self.catalog.items("nope")

    def test_three_step_pick(self):
        t = self.table()
        self.assertIn("references", [r.key for r in t.rows()])
        step1 = t.edit_row("references")
        self.assertEqual(step1.value, NO_REFERENCE)
        self.assertEqual([o.name for o in step1.options], ["shop", "crm", NO_REFERENCE])
        step2 = step1.apply("crm")
        self.assertIsInstance(step2, RowEdit)
        self.assertEqual([o.name for o in step2.options], ["customers", "vips"])
        step3 = step2.apply("customers")
        self.assertEqual(step3.value, "id")  # the key is offered first
        self.assertIsNone(step3.apply("id"))
        self.assertTrue(t.result())
        saved = relations.read_relations("shop", "orders")["customer_id"]
        self.assertEqual(saved.target, ("crm", "customers", "id"))
        # Reopened, each step starts on what's saved, and it can be removed.
        t2 = self.table(saved)
        first = t2.edit_row("references")
        self.assertEqual(first.value, "crm")
        self.assertEqual(first.apply("crm").value, "customers")
        self.assertIsNone(first.apply(NO_REFERENCE))
        self.assertEqual(relations.read_relations("shop", "orders"), {})

    def test_a_bad_connection_is_refused_not_raised(self):
        self.catalog.urls["broken"] = "postgresql://nobody@127.0.0.1:1/x"
        error = self.table().edit_row("references").apply("broken")
        self.assertIsInstance(error, str)
        self.assertIn("broken", error)

    def test_cancelled_midway_saves_nothing(self):
        self.table().edit_row("references").apply("crm")  # then escape
        self.assertEqual(relations.read_relations("shop", "orders"), {})


class HeaderTest(unittest.TestCase):

    def test_source_table_stamps_and_marks(self):
        rel = relations.Relation("shop", "orders", "customer_id", "crm", "customers", "id")
        cols, _, _ = table_model.source_table(
            [Column("id", "INTEGER", primary_key=True), Column("customer_id", "INTEGER")],
            [], "shop", [], {"customer_id": rel},
        )
        self.assertEqual(cols[1].references, ("crm", "customers", "id"))
        self.assertIsNone(cols[0].references)
        self.assertEqual(header_text(cols[1]), "🔗 customer_id")
        self.assertEqual(header_text(cols[0]), "🔑 id")


if __name__ == "__main__":
    unittest.main()
