"""Schema 6: every entry can be delegated to an AI agent."""

import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from protas import db
from protas.store import Store
from tests.support import at_version_3, at_version_5

DATA = (
    "SELECT id, kind, title, date, note, parent_id, created_at FROM workspaces ORDER BY id",
    "SELECT id, workspace_id, project_id, parent_id, text, done, done_at, "
    "origin_id, position, created_at, priority, estimate FROM tasks ORDER BY id",
    "SELECT * FROM carries ORDER BY origin_id, workspace_id",
    "SELECT * FROM events ORDER BY id",
    "SELECT * FROM recurrences ORDER BY id",
)

TASK_COLUMNS = ["agent", "agent_state", "result", "dir"]


class SchemaV6Test(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.db = self.dir / "protas.db"

    def query(self, sql, path=None):
        conn = sqlite3.connect(str(path or self.db))
        try:
            return conn.execute(sql).fetchall()
        finally:
            conn.close()

    def columns(self, table, path=None):
        return [row[1] for row in self.query(f"PRAGMA table_info({table})", path)]

    def version(self, path=None):
        return self.query("SELECT value FROM meta WHERE key = 'schema_version'", path)

    def build_version_5(self):
        with at_version_5():
            store = Store(path=self.db)
            day = store.open_day("2026-01-05")
            store.set_note(day.id, "una nota")
            first = store.add_task("Comprar pan", day.id, priority=1, estimate=30)
            store.add_task("Pan integral", day.id, parent_id=first.id)
            project = store.promote(store.add_task("Mudanza", day.id).id)
            store.add_task("Cajas", project.id)
            store.set_done(first.id)
            store.close()

    def test_a_new_database_is_version_6_and_has_the_columns_at_the_end(self):
        Store(path=self.db).close()

        self.assertEqual(self.version(), [("6",)])
        self.assertEqual(self.columns("tasks")[-4:], TASK_COLUMNS)
        self.assertEqual(self.columns("workspaces")[-1], "dir")
        self.assertEqual([p.name for p in self.dir.iterdir()], ["protas.db"])

    def test_a_version_5_database_is_updated_and_keeps_every_row(self):
        self.build_version_5()
        self.assertEqual(self.version(), [("5",)])
        self.assertNotIn("agent", self.columns("tasks"))
        before = [self.query(sql) for sql in DATA]
        notices = []

        Store(path=self.db, notify=notices.append).close()

        self.assertEqual(self.version(), [("6",)])
        self.assertEqual(self.columns("tasks")[-4:], TASK_COLUMNS)
        self.assertEqual(self.columns("workspaces")[-1], "dir")
        self.assertEqual([self.query(sql) for sql in DATA], before)
        self.assertEqual(
            self.query(
                "SELECT count(*) FROM tasks WHERE agent IS NOT NULL OR agent_state IS NOT NULL "
                "OR result IS NOT NULL OR dir IS NOT NULL"
            ),
            [(0,)],
        )
        self.assertEqual(self.query("SELECT count(*) FROM workspaces WHERE dir IS NOT NULL"), [(0,)])

        copy = self.dir / "protas.db.v5.bak"
        self.assertTrue(copy.is_file())
        self.assertEqual(self.version(copy), [("5",)])
        self.assertNotIn("agent", self.columns("tasks", copy))
        self.assertEqual(len(notices), 1)
        self.assertIn("from version 5 to 6", notices[0])
        self.assertIn(str(copy), notices[0])

    def shape(self, path):
        conn = sqlite3.connect(str(path))
        try:
            return {
                table: (
                    conn.execute(f"PRAGMA table_info({table})").fetchall(),
                    conn.execute(f"PRAGMA index_list({table})").fetchall(),
                    conn.execute(f"PRAGMA foreign_key_list({table})").fetchall(),
                )
                for table in ("tasks", "workspaces")
            }
        finally:
            conn.close()

    def test_a_migrated_database_has_the_shape_of_a_new_one(self):
        self.build_version_5()
        Store(path=self.db).close()
        fresh = self.dir / "fresh.db"
        Store(path=fresh).close()

        self.assertEqual(self.shape(self.db), self.shape(fresh))
        for path in (self.db, fresh):
            conn = sqlite3.connect(str(path))
            try:
                with self.subTest(path=path.name), self.assertRaises(sqlite3.IntegrityError):
                    conn.execute("UPDATE tasks SET agent_state = 'bogus'")
                    conn.execute(
                        "INSERT INTO tasks (workspace_id, text, done, position, created_at, "
                        "agent_state) VALUES (1, 'x', 0, 0, 'now', 'bogus')"
                    )
            finally:
                conn.close()

    def test_a_version_3_database_reaches_version_6_in_one_open(self):
        with at_version_3():
            store = Store(path=self.db)
            day = store.open_day("2026-01-05")
            store.add_task("Tarea vieja", day.id)
            store.close()

        Store(path=self.db).close()

        self.assertEqual(self.version(), [("6",)])
        self.assertEqual(self.query("SELECT text FROM tasks"), [("Tarea vieja",)])
        self.assertEqual(self.columns("tasks")[-4:], TASK_COLUMNS)

    def test_the_state_refuses_values_outside_the_agreed_ones(self):
        Store(path=self.db).close()
        conn = sqlite3.connect(str(self.db))
        conn.execute("INSERT INTO workspaces (kind, title, date, note, created_at) "
                     "VALUES ('day', '2026-01-05', '2026-01-05', '', 'now')")
        conn.execute(
            "INSERT INTO tasks (workspace_id, text, done, position, created_at) "
            "VALUES (1, 'Algo', 0, 0, 'now')"
        )
        conn.commit()
        try:
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("UPDATE tasks SET agent_state = 'hecha'")
            conn.rollback()
            for state in ("pending", "claimed", "done", "review"):
                conn.execute("UPDATE tasks SET agent_state = ?", (state,))
            conn.commit()
        finally:
            conn.close()

    def test_the_step_leaves_a_version_5_database_untouched_when_it_fails(self):
        self.build_version_5()
        before = [self.query(sql) for sql in DATA]

        def broken(conn):
            db._add_delegation(conn)
            raise RuntimeError("disk on fire")

        with mock.patch.dict(db.MIGRATIONS, {5: broken}):
            with self.assertRaises(db.MigrationError):
                Store(path=self.db)

        self.assertEqual(self.version(), [("5",)])
        self.assertNotIn("agent", self.columns("tasks"))
        self.assertNotIn("dir", self.columns("workspaces"))
        self.assertEqual([self.query(sql) for sql in DATA], before)


if __name__ == "__main__":
    unittest.main()
