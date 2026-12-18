"""row_commands.py: templates, bindings, runs, the status column - and one
run through the app (palette action -> confirm -> status column)."""
import asyncio
import json
import os
import sqlite3
import tempfile
import time
import unittest
from functools import partial
from pathlib import Path

import row_commands
from meta_db import MetaDb
from providers.base import Column, RowKey
from providers.dbman_meta_provider import DbmanMetaProvider


class TemplateTest(unittest.TestCase):
    def test_placeholders_are_quoted(self):
        self.assertEqual(row_commands.render('gh pr checkout {row["#"]}', {"#": 34}), "gh pr checkout 34")
        hostile = "x'; rm -rf ~; echo '"
        rendered = row_commands.render("echo {row.title}", {"title": hostile})
        self.assertEqual(rendered, "echo " + __import__("shlex").quote(hostile))

    def test_other_braces_are_shell_text(self):
        self.assertEqual(row_commands.render("echo ${HOME} {a,b} {row.x}", {"x": "y"}), "echo ${HOME} {a,b} y")

    def test_values(self):
        self.assertEqual(row_commands.render("x {row.v}", {"v": None}), "x ''")
        self.assertEqual(row_commands.render("x {row.v}", {"v": [1, 2]}), "x '[1, 2]'")

    def test_placeholder_in_quotes_is_refused(self):
        for template in ('echo "{row.t}"', "echo '{row.t}'", "echo \"a {row.t} b\""):
            with self.assertRaisesRegex(ValueError, "inside quotes"):
                row_commands.check_template(template)
        # Closed quotes and escaped ones before it are fine.
        row_commands.check_template('echo "a" \\" {row.t}')

    def test_near_miss_is_refused(self):
        with self.assertRaisesRegex(ValueError, "can't read the placeholder"):
            row_commands.check_template("echo {row.my-col}")

    def test_columns_checked(self):
        with self.assertRaisesRegex(ValueError, "no column 'nope'"):
            row_commands.check_template("x {row.nope}", ["a", "b"])
        with self.assertRaisesRegex(ValueError, "no column 'nope'"):
            row_commands.render("x {row.nope}", {"a": 1})

    def test_cwd(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "sub dir").mkdir()
            base = Path(d)
            self.assertEqual(row_commands.resolve_cwd(None, {}, base), str(base))
            # Not shell: unquoted, quotes allowed, relative to the base.
            self.assertEqual(row_commands.resolve_cwd("{row.p}", {"p": "sub dir"}, base), str(base / "sub dir"))
            with self.assertRaisesRegex(ValueError, "no directory"):
                row_commands.resolve_cwd("missing", {}, base)

    def test_row_id(self):
        self.assertEqual(row_commands.row_id(RowKey({"_id": "d", "_rev": "2-x"})), "d")
        self.assertEqual(row_commands.row_id(RowKey("https://github.com/o/r/pull/3")), "https://github.com/o/r/pull/3")
        self.assertEqual(row_commands.row_id(RowKey(7)), "7")


class BindingTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_round_trip_and_approve(self):
        row_commands.add_binding("gh", "pull_requests", "checkout", 'gh pr checkout {row["#"]}', base_dir=self.base)
        b = row_commands.get_binding("gh", "pull_requests", "checkout", self.base)
        self.assertEqual(b.command, 'gh pr checkout {row["#"]}')
        self.assertFalse(b.approved)
        row_commands.approve("gh", "pull_requests", "checkout", b.command, self.base)
        self.assertTrue(row_commands.get_binding("gh", "pull_requests", "checkout", self.base).approved)
        with self.assertRaisesRegex(ValueError, "already exists"):
            row_commands.add_binding("gh", "pull_requests", "checkout", "x", base_dir=self.base)
        # Changing the template takes the approval away.
        with MetaDb(self.base).write() as conn:
            conn.execute("UPDATE row_commands SET command = 'gh pr view {row.title}'")
        self.assertFalse(row_commands.get_binding("gh", "pull_requests", "checkout", self.base).approved)

    def test_unnamed_rows_skipped(self):
        with MetaDb(self.base).write() as conn:
            conn.execute("INSERT INTO row_commands (connection) VALUES (NULL)")
        self.assertEqual(row_commands.read_bindings("gh", "pull_requests", self.base), [])

    def test_table_restored_in_an_existing_file(self):
        row_commands.add_binding("gh", "t", "x", "true", base_dir=self.base)
        conn = sqlite3.connect(self.base / "dbman.sqlite")
        conn.execute("DROP TABLE row_commands")
        conn.commit()
        conn.close()
        self.assertEqual(row_commands.read_bindings("gh", "t", self.base), [])
        row_commands.add_binding("gh", "t", "x", "true", base_dir=self.base)
        self.assertEqual(len(row_commands.read_bindings("gh", "t", self.base)), 1)

    def test_meta_provider_checks_edits(self):
        norm = DbmanMetaProvider._normalize_value
        self.assertEqual(norm("row_commands", "command", "  echo {row.a} "), "echo {row.a}")
        self.assertIsNone(norm("row_commands", "command", " "))
        with self.assertRaisesRegex(ValueError, "inside quotes"):
            norm("row_commands", "command", "echo '{row.a}'")
        self.assertEqual(norm("row_commands", "cwd", "'{row.a}'"), "'{row.a}'")
        self.assertEqual(norm("row_commands", "exclusive", "yes"), 1)
        self.assertEqual(norm("row_commands", "exclusive", ""), 0)
        with self.assertRaises(ValueError):
            norm("row_commands", "exclusive", "maybe")
        self.assertEqual(norm("row_commands", "status_column", "no"), 0)
        self.assertEqual(norm("row_commands", "status_column", "yes"), 1)
        self.assertIsNone(norm("row_commands", "status_column", " "))
        with self.assertRaisesRegex(ValueError, "status_column is yes or no"):
            norm("row_commands", "status_column", "sometimes")
        self.assertIn("approved_command", DbmanMetaProvider._read_only_columns("row_commands"))

    def test_status_column_setting(self):
        row_commands.add_binding("gh", "t", "shown", "true", base_dir=self.base)
        row_commands.add_binding("gh", "t", "launcher", "true", status_column=False, base_dir=self.base)
        with MetaDb(self.base).write() as conn:
            conn.execute("INSERT INTO row_commands (connection, item, name, command) VALUES ('gh', 't', 'blank', 'x')")
        flags = {b.name: b.status_column for b in row_commands.read_bindings("gh", "t", self.base)}
        self.assertEqual(flags, {"shown": True, "launcher": False, "blank": True})

    def test_open_on(self):
        self.assertEqual(row_commands.parse_open_on(" row, claude_session,, row "), ("row", "claude_session"))
        self.assertEqual(row_commands.parse_open_on(None), ())
        row_commands.add_binding("gh", "t", "none", None, open_on="row", base_dir=self.base)
        row_commands.add_binding("gh", "t", "first", "true", open_on="row ,title", base_dir=self.base)
        row_commands.add_binding("gh", "t", "second", "true", open_on="row", base_dir=self.base)
        bindings = row_commands.read_bindings("gh", "t", self.base)
        # In id order, skipping one without a command.
        self.assertEqual(row_commands.opener(bindings, "row").name, "first")
        self.assertEqual(row_commands.opener(bindings, "title").name, "first")
        self.assertIsNone(row_commands.opener(bindings, "other"))
        with MetaDb(self.base).read() as conn:
            stored = conn.execute("SELECT open_on FROM row_commands WHERE name = 'first'").fetchone()[0]
        self.assertEqual(stored, "row, title")
        norm = DbmanMetaProvider._normalize_value
        self.assertEqual(norm("row_commands", "open_on", " row ,session "), "row, session")
        self.assertIsNone(norm("row_commands", "open_on", " , "))

    def test_status_column_added_to_an_existing_table(self):
        # A row_commands table from before status_column existed.
        row_commands.add_binding("gh", "t", "x", "true", base_dir=self.base)
        conn = sqlite3.connect(self.base / "dbman.sqlite")
        conn.execute("ALTER TABLE row_commands DROP COLUMN status_column")
        conn.commit()
        conn.close()
        self.assertTrue(row_commands.get_binding("gh", "t", "x", self.base).status_column)
        with MetaDb(self.base).read() as conn:
            self.assertIn("status_column", {r[1] for r in conn.execute("PRAGMA table_info(row_commands)")})


def _wait_status(run, timeout=10):
    deadline = time.monotonic() + timeout
    while run.active and time.monotonic() < deadline:
        time.sleep(0.05)


class RunTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        row_commands._runs.clear()

    def tearDown(self):
        row_commands.stop_all()
        row_commands._runs.clear()
        self.tmp.cleanup()

    def _start(self, command, row="1", values=None, exclusive=False, name="job"):
        binding = row_commands.RowCommand(name, command, exclusive=exclusive)
        return row_commands.start("c", "t", binding, row, values or {"a": "x y"}, self.base)

    def test_ok_with_row_in_env_and_log(self):
        run = self._start('echo {row.a}; echo "$DBMAN_ITEM"; printf %s "$DBMAN_ROW" > row.json')
        self.assertEqual(row_commands.wait(run).status, row_commands.OK)
        log = run.log_path.read_text()
        self.assertIn("$ echo 'x y'", log)
        self.assertIn("x y\nt\n", log)
        self.assertEqual(json.loads((self.base / "row.json").read_text()), {"a": "x y"})

    def test_failed(self):
        run = self._start("exit 4")
        row_commands.wait(run)
        self.assertEqual((run.status, run.code), (row_commands.FAILED, 4))

    def test_one_run_per_row_and_exclusive(self):
        run = self._start("sleep 30", exclusive=True)
        with self.assertRaisesRegex(ValueError, "already running on this row"):
            self._start("sleep 30", exclusive=True)
        with self.assertRaisesRegex(ValueError, "one at a time"):
            self._start("sleep 30", row="2", exclusive=True)
        other = self._start("sleep 30", row="2", name="other")  # another command: fine
        row_commands.stop(run, grace=1)
        row_commands.wait(run)
        self.assertEqual(run.status, row_commands.STOPPED)
        self._start("true", row="2", exclusive=True)  # free again
        row_commands.stop(other, grace=1)

    def test_status_column(self):
        run = self._start("true", row="https://x/1")
        row_commands.wait(run)
        columns = [Column("#", "number")]
        rows = [(1,), (2,)]
        keys = [RowKey("https://x/1"), RowKey("https://x/2")]
        cols, out, errors = row_commands.apply_status(
            columns, rows, keys, [row_commands.RowCommand("job", "true"), row_commands.RowCommand("#", "x")], "c", "t")
        self.assertEqual([c.name for c in cols], ["#", "job"])
        self.assertEqual(cols[1].source, row_commands.SOURCE)
        self.assertTrue(cols[1].read_only)
        self.assertEqual(out, [(1, "ok"), (2, None)])
        self.assertEqual(len(errors), 1)  # "#" clashes
        # status_column off: no column, and a clashing name isn't an error
        # since nothing would be added.
        cols, out, errors = row_commands.apply_status(
            columns, rows, keys, [row_commands.RowCommand("job", "true", status_column=False),
                                  row_commands.RowCommand("#", "x", status_column=False)], "c", "t")
        self.assertEqual(([c.name for c in cols], out, errors), (["#"], rows, []))


class AppTest(unittest.TestCase):
    """The whole path through dbman: palette action -> confirm -> status."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.cwd = os.getcwd()
        os.chdir(self.base)
        row_commands._runs.clear()
        conn = sqlite3.connect(self.base / "plants.sqlite")
        conn.execute("CREATE TABLE plants (name TEXT, secret TEXT)")
        conn.execute("INSERT INTO plants VALUES ('tomato', 'it''s red')")
        conn.commit()
        conn.close()

    def tearDown(self):
        row_commands.stop_all()
        row_commands._runs.clear()
        os.chdir(self.cwd)
        self.tmp.cleanup()

    def test_run_from_the_app(self):
        import dbman
        import table_actions
        from view_settings import ViewSettings, ViewSettingsStore

        url = f"sqlite:///{self.base / 'plants.sqlite'}"
        app = dbman.DbMan(url, workspace_name="plants")
        row_commands.add_binding("plants", "plants", "show", "printf '%s|%s' {row.name} {row.secret} > out.txt")
        # A hidden column is still rendered: templates see every column.
        ViewSettingsStore("plants").save("plants", ViewSettings(hidden=["secret"]))

        async def go():
            async with app.run_test() as pilot:
                await pilot.pause()
                app.load_item("plants", "table")
                await pilot.pause()
                self.assertIn("show", app.columns_by_name)
                app._run_table_action(partial(table_actions.run_row_command, name="show"))
                await pilot.pause()
                # Unapproved: asks first, showing this row's command.
                screen = app.screen
                self.assertIsInstance(screen, dbman.ConfirmScreen)
                self.assertIn("printf '%s|%s' tomato 'it'\"'\"'s red'", screen.message)
                await pilot.click("#ok-confirm")
                for _ in range(100):
                    await pilot.pause(0.05)
                    if app.row_values and next(iter(app.row_values.values())).get("show") == "ok":
                        break
                self.assertEqual(next(iter(app.row_values.values()))["show"], "ok")
                self.assertTrue(row_commands.get_binding("plants", "plants", "show").approved)
                self.assertEqual((self.base / "out.txt").read_text(), "tomato|it's red")

        asyncio.run(go())

    def test_space_runs_open_on(self):
        import dbman
        from textual.coordinate import Coordinate

        url = f"sqlite:///{self.base / 'plants.sqlite'}"
        app = dbman.DbMan(url, workspace_name="plants")
        command = "printf '%s' {row.name} >> out.txt"
        row_commands.add_binding("plants", "plants", "show", command, status_column=False, open_on="row, name")
        row_commands.approve("plants", "plants", "show", command)
        out = self.base / "out.txt"

        async def wait_for(text):
            for _ in range(100):
                await pilot_ref[0].pause(0.05)
                if out.exists() and out.read_text() == text:
                    return
            self.fail(f"out.txt is {out.read_text() if out.exists() else None!r}, not {text!r}")

        pilot_ref = []

        async def go():
            async with app.run_test() as pilot:
                pilot_ref.append(pilot)
                await pilot.pause()
                app.load_item("plants", "table")
                await pilot.pause()
                grid = app.query_one("#data-table")
                grid.focus()
                await pilot.pause()
                names = [c.key.value for c in grid.ordered_columns]
                # Field mode on a listed column: runs it.
                grid.cursor_coordinate = Coordinate(0, names.index("name"))
                self.assertTrue(app.check_action("open_row", ()))
                app.action_open_row()
                await wait_for("tomato")
                # Field mode on another column: still the cell viewer.
                grid.cursor_coordinate = Coordinate(0, names.index("secret"))
                app.action_open_row()
                await pilot.pause()
                self.assertIsInstance(app.screen, dbman.CellViewerScreen)
                app.pop_screen()
                await pilot.pause()
                # Row mode: "row" is listed, so space runs it, though a
                # plain SQLite table's rows open nowhere.
                app.select_mode = "row"
                grid.cursor_type = "row"
                self.assertTrue(app.check_action("open_row", ()))
                app.action_open_row()
                await wait_for("tomatotomato")

        asyncio.run(go())


if __name__ == "__main__":
    unittest.main()
