"""protas as an MCP server: what an agent can read and report over stdio."""

import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from protas import mcp
from protas.models import today
from protas.store import Store

from tests.support import child_env

REPO_ROOT = Path(__file__).resolve().parent.parent


def request(method, params=None, id=1):
    message = {"jsonrpc": "2.0", "id": id, "method": method}
    if params is not None:
        message["params"] = params
    return message


class McpTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = Store(path=self.root / "protas.db")
        self.addCleanup(self.store.close)
        self.day = self.store.ensure_day("2026-12-01")
        self.work = self.root / "work"
        self.work.mkdir()

    def exchange(self, *messages):
        """Send lines to the server; return every line it wrote, parsed."""
        lines = [m if isinstance(m, str) else json.dumps(m) for m in messages]
        out = io.StringIO()
        mcp.serve(self.store, io.StringIO("\n".join(lines) + "\n"), out)
        return [json.loads(line) for line in out.getvalue().splitlines()]

    def call(self, name, **arguments):
        (reply,) = self.exchange(
            request("tools/call", {"name": name, "arguments": arguments})
        )
        result = reply["result"]
        return result, json.loads(result["content"][0]["text"])

    def failure(self, name, **arguments):
        (reply,) = self.exchange(
            request("tools/call", {"name": name, "arguments": arguments})
        )
        result = reply["result"]
        self.assertTrue(result["isError"])
        return result["content"][0]["text"]

    # --- protocol ---------------------------------------------------------

    def test_initialize_names_protas_and_its_tools_capability(self):
        (reply,) = self.exchange(
            request("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                   "clientInfo": {"name": "test", "version": "1"}})
        )

        result = reply["result"]
        self.assertEqual(reply["id"], 1)
        self.assertEqual(result["protocolVersion"], "2025-06-18")
        self.assertIn("tools", result["capabilities"])
        self.assertEqual(result["serverInfo"]["name"], "protas")
        self.assertIn("instructions", result)

    def test_an_unknown_protocol_version_gets_the_latest_one(self):
        (reply,) = self.exchange(request("initialize", {"protocolVersion": "1999-01-01"}))

        self.assertEqual(reply["result"]["protocolVersion"], mcp.PROTOCOL_VERSIONS[0])

    def test_notifications_get_no_answer(self):
        replies = self.exchange(
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            request("ping", id=7),
        )

        self.assertEqual(replies, [{"jsonrpc": "2.0", "id": 7, "result": {}}])

    def test_the_tools_are_the_five_of_the_design_and_nothing_else(self):
        (reply,) = self.exchange(request("tools/list"))

        names = [tool["name"] for tool in reply["result"]["tools"]]
        self.assertEqual(
            names,
            ["list_agent_tasks", "get_task", "claim_task", "complete_task", "flag_for_review"],
        )
        for tool in reply["result"]["tools"]:
            self.assertEqual(tool["inputSchema"]["type"], "object")
            self.assertTrue(tool["description"])

    def test_broken_input_gets_an_error_and_the_server_keeps_going(self):
        replies = self.exchange("{not json", "[]", '{"jsonrpc": "2.0", "id": 2}', request("ping", id=3))

        self.assertEqual(replies[0]["error"]["code"], -32700)
        self.assertIsNone(replies[0]["id"])
        self.assertEqual(replies[1]["error"]["code"], -32600)
        self.assertEqual(replies[2]["error"]["code"], -32600)
        self.assertEqual(replies[2]["id"], 2)
        self.assertEqual(replies[3], {"jsonrpc": "2.0", "id": 3, "result": {}})

    def test_an_unknown_method_or_tool_is_a_protocol_error(self):
        replies = self.exchange(
            request("resources/list", id=1),
            request("tools/call", {"name": "delete_task", "arguments": {"id": 1}}, id=2),
        )

        self.assertEqual(replies[0]["error"]["code"], -32601)
        self.assertEqual(replies[1]["error"]["code"], -32602)

    def test_a_batch_gets_one_answer_with_every_reply(self):
        (replies,) = self.exchange([request("ping", id=1), request("ping", id=2)])

        self.assertEqual([reply["id"] for reply in replies], [1, 2])

    # --- list_agent_tasks -------------------------------------------------

    def test_list_gives_the_delegated_tasks_the_person_has_not_closed(self):
        self.store.add_task("Sin agente", self.day.id)
        task = self.store.add_task(
            "Revisar los PR", self.day.id, agent="claude", dir=str(self.work),
            priority=1, estimate=30,
        )
        closed = self.store.add_task("Ya cerrada", self.day.id, agent="claude")
        self.store.set_done(closed.id, True)

        result, data = self.call("list_agent_tasks", day="2026-12-01")

        self.assertFalse(result.get("isError", False))
        self.assertEqual(data["day"], "2026-12-01")
        self.assertEqual(
            data["tasks"],
            [
                {
                    "id": task.id,
                    "text": "Revisar los PR",
                    "agent": "claude",
                    "state": "pending",
                    "priority": "alta",
                    "estimate_minutes": 30,
                    "dir": str(self.work),
                    "result": None,
                    "project": None,
                }
            ],
        )

    def test_list_keeps_every_state_and_filters_by_agent(self):
        first = self.store.add_task("Uno", self.day.id, agent="claude")
        second = self.store.add_task("Dos", self.day.id, agent="Codex")
        self.store.claim_task(first.id)
        self.store.complete_task(first.id, "Listo")

        _, everyone = self.call("list_agent_tasks", day="2026-12-01")
        _, codex = self.call("list_agent_tasks", day="2026-12-01", agent="codex")

        self.assertEqual(
            [(t["id"], t["state"]) for t in everyone["tasks"]],
            [(first.id, "done"), (second.id, "pending")],
        )
        self.assertEqual([t["id"] for t in codex["tasks"]], [second.id])

    def test_list_reaches_the_tasks_of_the_projects_on_the_agenda(self):
        project = self.store.create_project("protas")
        self.store.set_project_dir(project.id, str(self.work))
        self.store.add_mention(project.id, self.day.id)
        inside = self.store.add_task("Publicar", project.id, agent="claude")
        self.store.add_task("Escribir", project.id)

        _, data = self.call("list_agent_tasks", day="2026-12-01")

        self.assertEqual([t["id"] for t in data["tasks"]], [inside.id])
        self.assertEqual(data["tasks"][0]["project"], "protas")
        self.assertEqual(data["tasks"][0]["dir"], str(self.work))

    def test_list_defaults_to_today_and_never_creates_the_day(self):
        # The fixture's day may be today; this one starts empty.
        self.store = Store(path=self.root / "empty.db")
        self.addCleanup(self.store.close)

        _, data = self.call("list_agent_tasks")

        self.assertEqual(data, {"day": today(), "tasks": []})
        self.assertIsNone(self.store.day(today()))

    def test_list_refuses_a_bad_day(self):
        self.assertIn("YYYY-MM-DD", self.failure("list_agent_tasks", day="mañana"))

    # --- get_task ---------------------------------------------------------

    def test_get_task_carries_the_note_of_its_day(self):
        self.store.set_note(self.day.id, "Hoy toca protas")
        task = self.store.add_task("Revisar los PR", self.day.id, agent="claude")

        _, data = self.call("get_task", id=task.id)

        self.assertEqual(data["id"], task.id)
        self.assertEqual(data["text"], "Revisar los PR")
        self.assertEqual(data["day"], {"date": "2026-12-01", "note": "Hoy toca protas"})
        self.assertIsNone(data["project"])

    def test_get_task_of_a_project_carries_its_title_and_note(self):
        project = self.store.create_project("protas")
        self.store.set_note(project.id, "Paquete de Omarchy")
        task = self.store.add_task("Publicar", project.id, agent="claude")

        _, data = self.call("get_task", id=task.id)

        self.assertEqual(
            data["project"], {"id": project.id, "title": "protas", "note": "Paquete de Omarchy"}
        )
        self.assertIsNone(data["day"])
        self.assertNotIn("subtasks", data)

    def test_get_task_refuses_a_task_that_was_not_delegated(self):
        task = self.store.add_task("Privada", self.day.id)

        self.assertIn("no está delegada", self.failure("get_task", id=task.id))
        self.assertIn("no existe", self.failure("get_task", id=999))

    def test_an_id_must_be_a_number(self):
        self.assertIn("id", self.failure("get_task", id="12"))
        self.assertIn("id", self.failure("claim_task"))

    # --- state changes ----------------------------------------------------

    def test_claim_then_complete_leaves_it_waiting_for_the_person(self):
        task = self.store.add_task("Revisar los PR", self.day.id, agent="claude")

        _, claimed = self.call("claim_task", id=task.id)
        _, done = self.call("complete_task", id=task.id, result="Revisados 3 PR")

        self.assertEqual(claimed["state"], "claimed")
        self.assertEqual(done["state"], "done")
        self.assertEqual(done["result"], "Revisados 3 PR")
        stored = self.store.task(task.id)
        self.assertFalse(stored.done)
        self.assertEqual(stored.agent_state, "done")

    def test_a_second_claim_fails(self):
        task = self.store.add_task("Revisar los PR", self.day.id, agent="claude")
        self.call("claim_task", id=task.id)

        self.assertIn("ya fue tomada", self.failure("claim_task", id=task.id))

    def test_flag_for_review_keeps_the_reason(self):
        task = self.store.add_task("Revisar los PR", self.day.id, agent="claude")

        _, data = self.call("flag_for_review", id=task.id, reason="Falta el token de GitHub")

        self.assertEqual(data["state"], "review")
        self.assertEqual(self.store.task(task.id).result, "Falta el token de GitHub")

    def test_an_empty_result_or_reason_is_refused_and_writes_nothing(self):
        task = self.store.add_task("Revisar los PR", self.day.id, agent="claude")

        self.failure("complete_task", id=task.id, result="  ")
        self.failure("flag_for_review", id=task.id)

        self.assertEqual(self.store.task(task.id).agent_state, "pending")

    def test_a_task_that_was_not_delegated_cannot_be_changed(self):
        task = self.store.add_task("Privada", self.day.id)

        for name, extra in (("claim_task", {}), ("complete_task", {"result": "x"}),
                            ("flag_for_review", {"reason": "x"})):
            self.assertIn("no está delegada", self.failure(name, id=task.id, **extra))
        self.assertIsNone(self.store.task(task.id).agent_state)


    # --- found by the independent verification ----------------------------

    def day_count(self):
        return self.store.conn.execute(
            "SELECT COUNT(*) FROM workspaces WHERE kind = 'day'"
        ).fetchone()[0]

    def test_a_claim_on_a_project_never_on_the_agenda_creates_no_day(self):
        project = self.store.create_project("Sin agenda")
        task = self.store.add_task("Hacer", project.id, agent="claude")
        self.store.conn.execute("DELETE FROM workspaces WHERE kind = 'day'")
        self.store.conn.commit()

        self.call("claim_task", id=task.id)
        self.call("flag_for_review", id=task.id, reason="falta algo")
        self.store.set_agent(task.id, "codex")
        self.call("complete_task", id=task.id, result="ok")

        self.assertEqual(self.day_count(), 0)
        dates = {entry.date for entry in self.store.history(project.id).entries
                 if entry.kind.startswith("agent_")}
        self.assertEqual(dates, {today()})

    def test_get_task_never_shows_entries_that_were_not_delegated(self):
        project = self.store.create_project("protas")
        parent = self.store.add_task("Secreta", project.id)
        child = self.store.add_task("Hija", project.id, parent_id=parent.id, agent="claude")
        self.store.add_task("Nieta privada", project.id, parent_id=child.id)

        (reply,) = self.exchange(
            request("tools/call", {"name": "get_task", "arguments": {"id": child.id}})
        )

        text = json.dumps(reply, ensure_ascii=False)
        self.assertNotIn("Secreta", text)
        self.assertNotIn("Nieta privada", text)
        self.assertIn("Hija", text)

    def test_reads_never_write(self):
        task = self.store.add_task("Algo", self.day.id, agent="claude")
        project = self.store.create_project("protas")
        inside = self.store.add_task("Dentro", project.id, agent="claude")
        before = list(self.store.conn.iterdump())

        self.exchange(
            request("tools/call", {"name": "list_agent_tasks", "arguments": {}}, id=1),
            request("tools/call", {"name": "list_agent_tasks",
                                   "arguments": {"day": "2031-01-01"}}, id=2),
            request("tools/call", {"name": "get_task", "arguments": {"id": task.id}}, id=3),
            request("tools/call", {"name": "get_task", "arguments": {"id": inside.id}}, id=4),
        )

        self.assertEqual(list(self.store.conn.iterdump()), before)

    def test_a_task_the_person_closed_cannot_be_rewritten(self):
        task = self.store.add_task("Algo", self.day.id, agent="claude")
        self.store.flag_for_review(task.id, "Falta el token")
        self.store.set_done(task.id, True)

        self.assertIn("ya la cerró", self.failure("complete_task", id=task.id, result="otra"))
        self.assertIn("ya la cerró", self.failure("flag_for_review", id=task.id, reason="otra"))
        self.assertIn("ya la cerró", self.failure("claim_task", id=task.id))
        stored = self.store.task(task.id)
        self.assertEqual((stored.agent_state, stored.result), ("review", "Falta el token"))

    def test_a_busy_database_is_a_tool_error_that_leaves_no_open_transaction(self):
        import sqlite3

        task = self.store.add_task("Algo", self.day.id, agent="claude")

        def half_written(task_id):
            self.store.conn.execute(
                "UPDATE tasks SET agent_state = 'claimed' WHERE id = ?", (task_id,)
            )
            raise sqlite3.OperationalError("database is locked")

        self.store.claim_task = half_written

        self.assertIn("intenta de nuevo", self.failure("claim_task", id=task.id))
        self.assertFalse(self.store.conn.in_transaction)
        self.assertEqual(self.store.task(task.id).agent_state, "pending")

    def test_a_report_already_made_cannot_be_rewritten_through_mcp(self):
        task = self.store.add_task("Algo", self.day.id, agent="claude")
        self.call("complete_task", id=task.id, result="Primera")

        self.assertIn("espera a la persona",
                      self.failure("complete_task", id=task.id, result="Otra"))
        self.assertEqual(self.store.task(task.id).result, "Primera")

    def test_a_huge_id_is_a_task_that_does_not_exist(self):
        self.assertIn("no existe", self.failure("get_task", id=2 ** 70))
        self.assertIn("no existe", self.failure("claim_task", id=-(2 ** 70)))

    def test_a_line_with_a_byte_order_mark_is_read(self):
        replies = self.exchange("\ufeff" + json.dumps(request("ping", id=5)))

        self.assertEqual(replies, [{"jsonrpc": "2.0", "id": 5, "result": {}}])

    def test_get_task_of_a_project_on_the_agenda_carries_that_day(self):
        project = self.store.create_project("protas")
        self.store.add_mention(project.id, self.day.id)
        self.store.set_note(self.day.id, "Hoy toca protas")
        task = self.store.add_task("Publicar", project.id, agent="claude")
        before = list(self.store.conn.iterdump())

        _, data = self.call("get_task", id=task.id)

        self.assertEqual(data["day"], {"date": "2026-12-01", "note": "Hoy toca protas"})
        self.assertEqual(data["project"]["title"], "protas")
        self.assertEqual(list(self.store.conn.iterdump()), before)

    def test_a_request_id_must_be_a_string_or_an_integer(self):
        replies = self.exchange(
            *[{"jsonrpc": "2.0", "id": bad, "method": "ping"}
              for bad in ({"a": 1}, [1], True, 1.5, None)],
            {"jsonrpc": "2.0", "id": "a", "method": "ping"},
        )

        self.assertEqual([r.get("error", {}).get("code") for r in replies[:5]], [-32600] * 5)
        self.assertEqual(replies[5], {"jsonrpc": "2.0", "id": "a", "result": {}})


class McpCommandTest(unittest.TestCase):
    """``protas mcp`` as an agent starts it: a process on stdio."""

    def test_the_command_speaks_only_json_rpc_on_stdout(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "protas.db"
            store = Store(path=db)
            day = store.ensure_day(today())
            task = store.add_task("Revisar los PR", day.id, agent="claude")
            store.close()

            messages = [
                request("initialize", {"protocolVersion": "2025-06-18"}, id=1),
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                request("tools/call", {"name": "list_agent_tasks", "arguments": {}}, id=2),
                request("tools/call", {"name": "claim_task", "arguments": {"id": task.id}}, id=3),
            ]
            proc = subprocess.run(
                [sys.executable, "-m", "protas", "--db", str(db), "mcp"],
                input="".join(json.dumps(m) + "\n" for m in messages),
                capture_output=True,
                text=True,
                encoding="utf-8",
                env=child_env(PYTHONPATH=str(REPO_ROOT)),
                cwd=tmp,
                timeout=30,
            )

            self.assertEqual(proc.returncode, 0, proc.stderr)
            replies = [json.loads(line) for line in proc.stdout.splitlines()]
            self.assertEqual([reply["id"] for reply in replies], [1, 2, 3])
            listed = json.loads(replies[1]["result"]["content"][0]["text"])
            self.assertEqual([t["text"] for t in listed["tasks"]], ["Revisar los PR"])
            self.assertEqual(
                json.loads(replies[2]["result"]["content"][0]["text"])["state"], "claimed"
            )

    def test_invalid_utf8_gets_an_error_and_the_session_continues(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = (
                b'{"jsonrpc":"2.0","id":1,"method":"ping"}\n'
                b"\xff\xfe\n"
                b'{"jsonrpc":"2.0","id":2,"method":"ping"}\n'
            )
            proc = subprocess.run(
                [sys.executable, "-m", "protas", "--db", str(Path(tmp) / "p.db"), "mcp"],
                input=data,
                capture_output=True,
                env=child_env(PYTHONPATH=str(REPO_ROOT)),
                cwd=tmp,
                timeout=30,
            )

            self.assertEqual(proc.returncode, 0, proc.stderr)
            replies = [json.loads(line) for line in proc.stdout.decode().splitlines()]
            self.assertEqual([r["id"] for r in replies], [1, None, 2])
            self.assertEqual(replies[1]["error"]["code"], -32700)


if __name__ == "__main__":
    unittest.main()
