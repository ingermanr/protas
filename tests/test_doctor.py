"""Tests for `protas version` and `protas doctor`.

Both answer questions about the installation without changing it: neither
creates, migrates nor writes the database.
"""

import contextlib
import hashlib
import io
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import protas
from protas import cli
from protas.store import Store
from tests.support import pin_version_3


class DoctorCase(unittest.TestCase):
    def setUp(self):
        pin_version_3(self)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Path(self.tmp.name) / "protas.db"

    def create(self):
        store = Store(path=self.db)
        day = store.open_day("2026-01-05")
        store.add_task("Tarea de siempre", day.id)
        store.close()

    def raw(self, *statements):
        conn = sqlite3.connect(str(self.db))
        for statement in statements:
            conn.execute(statement)
        conn.commit()
        conn.close()

    def run_cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["--db", str(self.db), *args])
        return code, out.getvalue(), err.getvalue()

    def names(self):
        return sorted(path.name for path in Path(self.tmp.name).iterdir())

    def digest(self):
        return hashlib.sha256(self.db.read_bytes()).hexdigest()


class VersionTest(DoctorCase):
    def test_it_prints_the_application_and_the_schema(self):
        code, out, err = self.run_cli("version")

        self.assertEqual(code, 0)
        self.assertEqual(out, f"protas {protas.__version__} (schema 3)\n")
        self.assertEqual(err, "")

    def test_it_does_not_open_the_database(self):
        self.run_cli("version")
        self.assertEqual(self.names(), [])

        self.create()
        self.raw("UPDATE meta SET value = '9' WHERE key = 'schema_version'")
        before = self.digest()
        self.assertEqual(self.run_cli("version")[0], 0)
        self.assertEqual(self.digest(), before)


class Terminal(io.StringIO):
    """Captured output that says it is a terminal, as a person's would."""

    def isatty(self):
        return True


TURQUOISE = "\033[38;2;115;218;202m"


class VersionCardTest(DoctorCase):
    """In a terminal, `protas version` presents the tool with its logo."""

    def setUp(self):
        super().setUp()
        self.config = Path(self.tmp.name) / "config"
        env = {"XDG_CONFIG_HOME": str(self.config), "TERM": "xterm-256color"}
        patcher = mock.patch.dict("os.environ", env)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("NO_COLOR", None)

    def run_in_terminal(self, *args):
        out, err = Terminal(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["--db", str(self.db), *args])
        return code, out.getvalue(), err.getvalue()

    def plain(self, text):
        return text.replace(TURQUOISE, "").replace("\033[0m", "")

    def test_it_shows_the_logo_next_to_the_version_schema_and_database(self):
        code, out, err = self.run_in_terminal("version")

        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        lines = self.plain(out).splitlines()
        self.assertEqual(len(lines), 9)
        self.assertTrue(lines[0].startswith("█" * 20))
        self.assertTrue(lines[-1].startswith("█" * 20))
        card = self.plain(out)
        self.assertIn(f"protas {protas.__version__}", card)
        self.assertIn("schema    3", card)
        self.assertIn(f"database  {self.db}", card)
        self.assertIn("github.com/ingermanr/protas", card)

    def test_the_logo_is_drawn_in_the_turquoise_of_the_logo(self):
        _, out, _ = self.run_in_terminal("version")
        self.assertIn(TURQUOISE + "█", out)
        self.assertTrue(out.splitlines()[0].startswith(TURQUOISE))

    def test_no_color_draws_the_same_card_without_escapes(self):
        with mock.patch.dict("os.environ", {"NO_COLOR": "1"}):
            _, out, _ = self.run_in_terminal("version")
        self.assertNotIn("\033[", out)
        self.assertTrue(out.startswith("█" * 20))

    def test_a_dumb_terminal_gets_no_escapes(self):
        with mock.patch.dict("os.environ", {"TERM": "dumb"}):
            _, out, _ = self.run_in_terminal("version")
        self.assertNotIn("\033[", out)

    def test_it_says_whether_the_omarchy_panel_is_installed(self):
        _, out, _ = self.run_in_terminal("version")
        self.assertIn("panel     not installed", self.plain(out))

        (self.config / "omarchy" / "plugins" / "io.github.ingermanr.protas").mkdir(parents=True)
        _, out, _ = self.run_in_terminal("version")
        self.assertIn("panel     installed", self.plain(out))

    def test_the_card_does_not_open_the_database(self):
        self.run_in_terminal("version")
        self.assertEqual(self.names(), ["config"] if self.config.exists() else [])
        self.assertFalse(self.db.exists())

    def test_outside_a_terminal_the_single_line_stays(self):
        code, out, _ = self.run_cli("version")
        self.assertEqual(code, 0)
        self.assertEqual(out, f"protas {protas.__version__} (schema 3)\n")


class DoctorTest(DoctorCase):
    def test_a_healthy_database(self):
        self.create()
        before = self.digest()

        code, out, err = self.run_cli("doctor")

        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        self.assertEqual(
            out.splitlines(),
            [
                f"database:     {self.db}",
                "schema:       version 3, up to date",
                "integrity:    ok",
                "search index: ok",
                "copies:       none",
            ],
        )
        self.assertEqual(self.digest(), before)
        self.assertEqual(self.names(), ["protas.db"])

    def test_the_copies_kept_next_to_the_database_are_listed(self):
        self.create()
        for name in ("protas.db.v3.bak", "protas.db.before-workspaces.bak", "other.db.v3.bak"):
            (Path(self.tmp.name) / name).write_text("copy")

        code, out, _ = self.run_cli("doctor")

        self.assertEqual(code, 0)
        self.assertIn(
            "copies:       protas.db.before-workspaces.bak, protas.db.v3.bak\n", out
        )

    def test_a_database_that_does_not_exist_yet_is_not_created(self):
        code, out, err = self.run_cli("doctor")

        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        self.assertEqual(
            out.splitlines(),
            [f"database:     {self.db}", "              not created yet"],
        )
        self.assertEqual(self.names(), [])

    def test_a_database_from_a_newer_protas_is_a_problem(self):
        self.create()
        self.raw("UPDATE meta SET value = '5' WHERE key = 'schema_version'")
        before = self.digest()

        code, out, _ = self.run_cli("doctor")

        self.assertEqual(code, 1)
        self.assertIn(
            "schema:       version 5, newer than this protas (3): update protas to open it\n",
            out,
        )
        self.assertEqual(self.digest(), before)

    def test_a_version_that_cannot_be_read_is_a_problem(self):
        self.create()
        self.raw("UPDATE meta SET value = 'three' WHERE key = 'schema_version'")

        code, out, _ = self.run_cli("doctor")

        self.assertEqual(code, 1)
        self.assertIn("schema:       version 'three' cannot be read\n", out)

    def test_an_older_database_is_reported_and_not_updated(self):
        self.create()
        before = self.digest()

        with mock.patch.multiple("protas.db", MIGRATIONS={3: lambda conn: None}, SCHEMA_VERSION=4):
            code, out, _ = self.run_cli("doctor")

        self.assertEqual(code, 0)
        self.assertIn(
            "schema:       version 3, it will be updated to 4 when protas opens it\n", out
        )
        self.assertEqual(self.digest(), before)
        self.assertEqual(self.names(), ["protas.db"])

    def test_a_database_from_before_the_workspaces_is_not_migrated(self):
        legacy = sqlite3.connect(str(self.db))
        legacy.executescript(
            "CREATE TABLE days (id INTEGER PRIMARY KEY, date TEXT NOT NULL UNIQUE);"
            "CREATE TABLE tasks (id INTEGER PRIMARY KEY, day_id INTEGER NOT NULL, text TEXT);"
            "INSERT INTO days (date) VALUES ('2026-01-05');"
        )
        legacy.close()
        before = self.digest()

        code, out, _ = self.run_cli("doctor")

        self.assertEqual(code, 0)
        self.assertIn(
            "schema:       from before the workspaces, "
            "it will be migrated when protas opens it\n",
            out,
        )
        self.assertEqual(self.digest(), before)
        self.assertEqual(self.names(), ["protas.db"])

    def test_a_file_that_is_not_a_database_is_a_problem(self):
        self.db.write_text("this is not a database, it is a long enough line of text\n" * 40)
        before = self.digest()

        code, out, _ = self.run_cli("doctor")

        self.assertEqual(code, 1)
        self.assertEqual(
            out.splitlines(),
            [f"database:     {self.db}", "              not a SQLite database"],
        )
        self.assertEqual(self.digest(), before)

    def test_a_broken_reference_is_a_problem(self):
        self.create()
        self.raw(
            "INSERT INTO tasks (workspace_id, text, position, created_at) "
            "VALUES (999, 'Huerfana', 0, '2026-01-05T10:00:00')"
        )

        code, out, _ = self.run_cli("doctor")

        self.assertEqual(code, 1)
        self.assertIn("integrity:    1 broken reference (tasks)\n", out)

    def test_an_index_out_of_date_is_reported_and_heals_on_open(self):
        self.create()
        self.raw(
            "DROP TRIGGER tasks_fts_insert",
            "INSERT INTO tasks (workspace_id, text, position, created_at) "
            "SELECT id, 'Sin indexar', 5, '2026-01-05T10:00:00' FROM workspaces LIMIT 1",
        )
        before = self.digest()

        code, out, _ = self.run_cli("doctor")

        self.assertEqual(code, 0)
        self.assertIn(
            "search index: out of date, it is rebuilt when protas opens the database\n", out
        )
        self.assertEqual(self.digest(), before)

    def test_a_sqlite_without_fts5_has_no_index_to_check(self):
        with mock.patch("protas.db.fts5_available", return_value=False), mock.patch(
            "protas.store.fts5_available", return_value=False
        ):
            self.create()
            code, out, _ = self.run_cli("doctor")
            self.assertEqual(code, 0)
            self.assertIn("search index: not available in this SQLite\n", out)

        code, out, _ = self.run_cli("doctor")
        self.assertEqual(code, 0)
        self.assertIn(
            "search index: missing, it is built when protas opens the database\n", out
        )


if __name__ == "__main__":
    unittest.main()
