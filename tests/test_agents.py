"""Delegating entries to AI agents: recipient, state, result and directory."""

import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path

from protas import cli
from protas.store import Store


class StoreDelegationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = Store(path=self.root / "protas.db")
        self.addCleanup(self.store.close)
        self.day = self.store.open_day("2026-12-01")
        self.work = self.root / "work"
        self.work.mkdir()

    def test_assigning_an_agent_leaves_the_task_pending_for_it(self):
        task = self.store.add_task("Revisar los PR", self.day.id, agent="claude")

        self.assertEqual(task.agent, "claude")
        self.assertEqual(task.agent_state, "pending")
        self.assertIsNone(task.result)

    def test_the_agent_is_a_free_word_and_trimmed(self):
        task = self.store.add_task("Algo", self.day.id)

        task = self.store.set_agent(task.id, "  mi-agente-local  ")

        self.assertEqual(task.agent, "mi-agente-local")
        self.assertEqual(task.agent_state, "pending")

    def test_an_empty_agent_clears_the_delegation_and_keeps_the_result(self):
        task = self.store.add_task("Algo", self.day.id, agent="claude")
        self.store.claim_task(task.id)
        self.store.complete_task(task.id, "Listo, ver PR #3")

        task = self.store.set_agent(task.id, "")

        self.assertIsNone(task.agent)
        self.assertIsNone(task.agent_state)
        self.assertEqual(task.result, "Listo, ver PR #3")

    def test_a_task_is_claimed_once(self):
        task = self.store.add_task("Algo", self.day.id, agent="claude")

        self.assertEqual(self.store.claim_task(task.id).agent_state, "claimed")
        with self.assertRaisesRegex(ValueError, "ya fue tomada"):
            self.store.claim_task(task.id)

    def test_only_a_delegated_task_can_be_claimed(self):
        task = self.store.add_task("Algo", self.day.id)

        with self.assertRaisesRegex(ValueError, "no está delegada"):
            self.store.claim_task(task.id)

    def test_an_agent_finished_task_is_not_completed(self):
        task = self.store.add_task("Algo", self.day.id, agent="claude")
        self.store.claim_task(task.id)

        task = self.store.complete_task(task.id, "Hecho")

        self.assertEqual(task.agent_state, "done")
        self.assertEqual(task.result, "Hecho")
        self.assertFalse(task.done)
        self.assertEqual(self.store.counts(self.day.id)["done"], 0)

    def test_a_confirmed_task_no_longer_says_it_waits_for_confirmation(self):
        task = self.store.add_task("Algo", self.day.id, agent="claude")
        self.store.claim_task(task.id)
        self.store.complete_task(task.id, "Hecho")
        self.assertEqual(self.store.task(task.id).details, "@claude hecha sin confirmar")

        task = self.store.set_done(task.id, True)

        self.assertEqual(task.details, "@claude")

    def test_a_task_can_be_flagged_for_review_with_its_reason(self):
        task = self.store.add_task("Algo", self.day.id, agent="claude")

        task = self.store.flag_for_review(task.id, "Necesito la clave del servidor")

        self.assertEqual(task.agent_state, "review")
        self.assertEqual(task.result, "Necesito la clave del servidor")

    def test_the_directory_is_stored_absolute(self):
        task = self.store.add_task("Algo", self.day.id, dir=str(self.work))

        self.assertEqual(task.dir, str(self.work.resolve()))
        self.assertEqual(self.store.effective_dir(task), str(self.work.resolve()))

    def test_the_root_and_a_missing_directory_are_refused(self):
        task = self.store.add_task("Algo", self.day.id)

        with self.assertRaisesRegex(ValueError, "la raíz"):
            self.store.set_dir(task.id, "/")
        with self.assertRaisesRegex(ValueError, "no es un directorio"):
            self.store.set_dir(task.id, str(self.root / "no-existe"))
        self.assertIsNone(self.store.task(task.id).dir)

    def test_a_task_inherits_the_directory_of_its_project(self):
        project = self.store.promote(self.store.add_task("Mudanza", self.day.id).id)
        self.store.set_project_dir(project.id, str(self.work))
        inner = self.store.add_task("Cajas", project.id)
        mention = [t for t in self.store.tasks_of(self.day.id) if t.is_mention][0]

        self.assertIsNone(inner.dir)
        self.assertEqual(self.store.effective_dir(inner), str(self.work.resolve()))
        self.assertEqual(self.store.effective_dir(mention), str(self.work.resolve()))

    def test_the_task_directory_wins_over_the_project_one(self):
        project = self.store.promote(self.store.add_task("Mudanza", self.day.id).id)
        self.store.set_project_dir(project.id, str(self.work))
        other = self.root / "other"
        other.mkdir()
        inner = self.store.add_task("Cajas", project.id, dir=str(other))

        self.assertEqual(self.store.effective_dir(inner), str(other.resolve()))

    def test_without_any_directory_there_is_none(self):
        task = self.store.add_task("Algo", self.day.id, agent="claude")

        self.assertIsNone(self.store.effective_dir(task))

    def test_the_agents_already_used_are_suggested(self):
        self.store.add_task("Uno", self.day.id, agent="codex")
        self.store.add_task("Dos", self.day.id, agent="claude")
        self.store.add_task("Tres", self.day.id, agent="claude")

        self.assertEqual(self.store.agents_used(), ["claude", "codex"])


class CarryDelegationTest(unittest.TestCase):
    """Delegated entries travel to the next day like any other."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = Store(path=self.root / "protas.db")
        self.addCleanup(self.store.close)
        self.day = self.store.ensure_day("2026-12-01")

    def carried(self):
        self.store.rollover("2026-12-02")
        return self.store.tasks_of(self.store.ensure_day("2026-12-02").id)

    def delegated(self, text, state=None, result=None):
        task = self.store.add_task(text, self.day.id, agent="claude", dir=str(self.root))
        if state in ("claimed", "done"):
            self.store.claim_task(task.id)
        if state == "done":
            self.store.complete_task(task.id, result)
        if state == "review":
            self.store.flag_for_review(task.id, result)
        return task

    def test_the_agent_directory_and_result_travel_with_the_task(self):
        self.delegated("Terminada por el agente", "done", "Ver PR #4")

        [task] = self.carried()

        self.assertEqual(task.agent, "claude")
        self.assertEqual(task.dir, str(self.root.resolve()))
        self.assertEqual(task.result, "Ver PR #4")

    def test_each_state_travels_and_a_claimed_one_goes_back_to_pending(self):
        self.delegated("Pendiente")
        self.delegated("Tomada", "claimed")
        self.delegated("Sin confirmar", "done", "Hecho")
        self.delegated("En revisión", "review", "Falta una clave")

        states = {task.text: task.agent_state for task in self.carried()}

        self.assertEqual(
            states,
            {
                "Pendiente": "pending",
                "Tomada": "pending",
                "Sin confirmar": "done",
                "En revisión": "review",
            },
        )

    def test_a_task_the_person_confirmed_does_not_travel(self):
        task = self.delegated("Confirmada", "done", "Hecho")
        self.store.set_done(task.id, True)

        self.assertEqual(self.carried(), [])

    def test_a_task_without_delegation_travels_without_it(self):
        self.store.add_task("Mía", self.day.id)

        [task] = self.carried()

        self.assertIsNone(task.agent)
        self.assertIsNone(task.agent_state)
        self.assertIsNone(task.result)
        self.assertIsNone(task.dir)


class CliDelegationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db = str(self.root / "protas.db")
        self.work = self.root / "work"
        self.work.mkdir()

    def run_cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["--db", self.db, *args])
        return code, out.getvalue(), err.getvalue()

    def add(self, text, *extra):
        code, out, err = self.run_cli("add", text, "--date", "2026-12-01", *extra)
        self.assertEqual(code, 0, err)
        return int(out)

    def entries(self, *extra):
        code, out, err = self.run_cli("list", "--date", "2026-12-01", "--json", *extra)
        self.assertEqual(code, 0, err)
        return json.loads(out)["entries"]

    def test_add_with_an_agent_marks_the_task(self):
        task_id = self.add("Revisar los PR abiertos de protas", "--agent", "claude")

        _, out, _ = self.run_cli("list", "--date", "2026-12-01")
        self.assertEqual(out, f"{task_id} [ ] Revisar los PR abiertos de protas  (@claude)\n")

    def test_set_changes_and_clears_the_agent(self):
        task_id = self.add("Algo", "--agent", "claude")

        self.assertEqual(self.run_cli("set", str(task_id), "--agent", "codex")[0], 0)
        self.assertEqual(self.entries()[0]["agent"], "codex")

        self.assertEqual(self.run_cli("set", str(task_id), "--agent", "")[0], 0)
        entry = self.entries()[0]
        self.assertIsNone(entry["agent"])
        self.assertIsNone(entry["agent_state"])

    def test_list_agent_shows_only_the_delegated_tasks(self):
        first = self.add("Para claude", "--agent", "claude")
        second = self.add("Para codex", "--agent", "codex")
        self.add("Mía")

        self.assertEqual([e["id"] for e in self.entries("--agent")], [first, second])
        self.assertEqual([e["id"] for e in self.entries("--agent", "claude")], [first])

        _, out, _ = self.run_cli("list", "--date", "2026-12-01", "--agent", "codex")
        self.assertEqual(out, f"{second} [ ] Para codex  (@codex)\n")

    def test_the_json_carries_the_delegation(self):
        task_id = self.add("Algo", "--agent", "claude", "--dir", str(self.work))

        entry = self.entries()[0]

        self.assertEqual(entry["id"], task_id)
        self.assertEqual(entry["agent"], "claude")
        self.assertEqual(entry["agent_state"], "pending")
        self.assertIsNone(entry["result"])
        self.assertEqual(entry["dir"], str(self.work.resolve()))

    def test_the_project_directory_is_read_and_written_with_dir(self):
        task_id = self.add("Mudanza")
        _, out, _ = self.run_cli("promote", str(task_id))
        project_id = out.split()[0]

        self.assertEqual(self.run_cli("dir", str(self.work), "--project", project_id)[0], 0)
        self.assertEqual(
            self.run_cli("dir", "--project", project_id)[1], f"{self.work.resolve()}\n"
        )
        code, out, err = self.run_cli("add", "Cajas", "--project", project_id, "--agent", "claude")
        self.assertEqual(code, 0, err)
        _, listing, _ = self.run_cli("list", "--project", project_id, "--json")
        self.assertEqual(json.loads(listing)["entries"][0]["dir"], str(self.work.resolve()))

        self.assertEqual(self.run_cli("dir", "", "--project", project_id)[0], 0)
        self.assertEqual(self.run_cli("dir", "--project", project_id)[1], "\n")

    def test_dir_needs_a_project(self):
        code, out, err = self.run_cli("dir", str(self.work))

        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("--project", err)

    def test_a_refused_directory_writes_nothing(self):
        code, _, err = self.run_cli(
            "add", "Peligrosa", "--date", "2026-12-01", "--agent", "claude", "--dir", "/"
        )
        self.assertEqual(code, 1)
        self.assertIn("la raíz", err)
        self.assertEqual(self.entries(), [])

        task_id = self.add("Algo")
        code, _, err = self.run_cli("set", str(task_id), "--dir", str(self.root / "nada"))
        self.assertEqual(code, 1)
        self.assertIn("no es un directorio", err)
        self.assertIsNone(self.entries()[0]["dir"])

    def test_a_refused_directory_with_other_options_writes_none_of_them(self):
        task_id = self.add("Algo")
        before = self.entries()

        code, _, err = self.run_cli(
            "set", str(task_id), "--priority", "alta", "--agent", "z", "--dir", "/"
        )

        self.assertEqual(code, 1)
        self.assertIn("la raíz", err)
        self.assertEqual(self.entries(), before)

    def test_set_names_every_option_when_nothing_changes(self):
        task_id = self.add("Algo")

        code, out, err = self.run_cli("set", str(task_id))

        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("--agent", err)
        self.assertIn("--dir", err)

    def test_a_relative_directory_is_taken_from_where_the_command_runs(self):
        previous = os.getcwd()
        os.chdir(self.root)
        try:
            task_id = self.add("Algo", "--dir", "work")
        finally:
            os.chdir(previous)

        self.assertEqual(self.entries()[0]["id"], task_id)
        self.assertEqual(self.entries()[0]["dir"], str(self.work.resolve()))



class DelegationHistoryTest(unittest.TestCase):
    """Every change of a delegation is a line of the story."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db = str(self.root / "protas.db")
        self.store = Store(path=self.db)
        self.addCleanup(self.store.close)
        self.day = self.store.ensure_day("2026-12-01")
        self.project = self.store.create_project("protas")

    def story(self):
        return [
            (entry.kind, entry.text)
            for entry in self.store.history(self.project.id).entries
            if entry.kind.startswith("agent_")
        ]

    def test_each_state_change_of_a_project_task_is_recorded(self):
        task = self.store.add_task("Revisar los PR", self.project.id, agent="claude")
        self.store.claim_task(task.id)
        self.store.flag_for_review(task.id, "Falta el token")
        self.store.set_agent(task.id, "codex")
        self.store.claim_task(task.id)
        self.store.complete_task(task.id, "Listo")
        self.store.set_agent(task.id, "")

        # Events of the same second are ordered by kind in the history, so
        # only what was recorded is compared here.
        self.assertCountEqual(
            self.story(),
            [
                ("agent_assigned", "claude: Revisar los PR"),
                ("agent_claimed", "claude: Revisar los PR"),
                ("agent_review", "claude: Revisar los PR"),
                ("agent_assigned", "codex: Revisar los PR"),
                ("agent_claimed", "codex: Revisar los PR"),
                ("agent_done", "codex: Revisar los PR"),
                ("agent_removed", "codex: Revisar los PR"),
            ],
        )

    def test_setting_the_same_agent_again_or_clearing_none_records_nothing(self):
        task = self.store.add_task("Revisar los PR", self.project.id, agent="claude")
        self.store.set_agent(task.id, "claude")
        other = self.store.add_task("Otra", self.project.id)
        self.store.set_agent(other.id, "")

        self.assertEqual(self.story(), [("agent_assigned", "claude: Revisar los PR")])

    def test_a_mention_cannot_be_delegated_and_records_nothing(self):
        mention = self.store.add_mention(self.project.id, self.day.id)

        with self.assertRaisesRegex(ValueError, "un proyecto no se delega"):
            self.store.set_agent(mention.id, "claude")

        self.assertEqual(self.story(), [])
        self.assertIsNone(self.store.task(mention.id).agent)

    def test_the_history_command_tells_who_did_what(self):
        task = self.store.add_task("Revisar los PR", self.project.id, agent="claude")
        self.store.claim_task(task.id)
        self.store.complete_task(task.id, "Listo")
        self.store.close()

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli.main(["--db", self.db, "history", str(self.project.id)])

        self.assertEqual(code, 0)
        self.assertIn('delegada a claude "Revisar los PR"', out.getvalue())
        self.assertIn('claude tomó "Revisar los PR"', out.getvalue())
        self.assertIn('claude terminó "Revisar los PR", falta confirmar', out.getvalue())

    def test_the_words_of_every_agent_event(self):
        from protas.models import HistoryEntry, describe_event

        def said(kind):
            return describe_event(HistoryEntry("2026-12-01", kind, "claude: Algo", ""))

        self.assertEqual(said("agent_assigned"), 'delegada a claude "Algo"')
        self.assertEqual(said("agent_removed"), 'quitada a claude "Algo"')
        self.assertEqual(said("agent_claimed"), 'claude tomó "Algo"')
        self.assertEqual(said("agent_done"), 'claude terminó "Algo", falta confirmar')
        self.assertEqual(said("agent_review"), 'claude pide revisión de "Algo"')

    def test_agent_events_do_not_make_a_day_active_in_the_stats(self):
        task = self.store.add_task("Revisar", self.day.id, agent="claude")
        before = self.store.stats(days=3)
        self.store.claim_task(task.id)
        self.store.complete_task(task.id, "Listo")

        after = self.store.stats(days=3)

        self.assertEqual(after.streak, before.streak)
        self.assertEqual(after.active_days, before.active_days)



class FollowUpTest(unittest.TestCase):
    """The non-blocking follow-ups of the agent phases."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db = str(self.root / "protas.db")
        self.store = Store(path=self.db)
        self.addCleanup(self.store.close)
        self.day = self.store.ensure_day("2026-12-01")
        self.work = self.root / "work"
        self.work.mkdir()

    def run_cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["--db", self.db, *args])
        return code, out.getvalue(), err.getvalue()

    def test_an_agent_name_cannot_carry_a_colon(self):
        task = self.store.add_task("Algo", self.day.id)

        with self.assertRaisesRegex(ValueError, "no puede llevar"):
            self.store.set_agent(task.id, "mi:agente")
        with self.assertRaisesRegex(ValueError, "no puede llevar"):
            self.store.add_task("Otra", self.day.id, agent="a:b")

        self.assertIsNone(self.store.task(task.id).agent)

    def test_an_agent_name_is_one_short_word(self):
        task = self.store.add_task("Algo", self.day.id)

        with self.assertRaisesRegex(ValueError, "una sola palabra"):
            self.store.set_agent(task.id, "revisa los PR abiertos")
        with self.assertRaisesRegex(ValueError, "una sola palabra"):
            self.store.add_task("Otra", self.day.id, agent="claude\tcode")
        with self.assertRaisesRegex(ValueError, "40 caracteres"):
            self.store.set_agent(task.id, "a" * 41)
        self.assertIsNone(self.store.task(task.id).agent)

        self.assertEqual(self.store.set_agent(task.id, "  claude-code  ").agent, "claude-code")
        self.assertEqual(self.store.set_agent(task.id, "a" * 40).agent, "a" * 40)

    def test_add_refuses_an_instruction_as_agent(self):
        code, _, err = self.run_cli("add", "Algo", "--agent", "revisa los PR")
        self.assertEqual(code, 1)
        self.assertIn("una sola palabra", err)
        self.assertEqual(self.store.tasks_of(self.day.id), [])

    def test_set_refuses_a_bad_agent_before_writing_anything(self):
        task = self.store.add_task("Algo", self.day.id)
        mention = self.store.add_mention(self.store.create_project("protas").id, self.day.id)

        code, _, err = self.run_cli("set", str(task.id), "--priority", "alta", "--agent", "a:b")
        self.assertEqual(code, 1)
        self.assertIn("no puede llevar", err)
        code, _, err = self.run_cli("set", str(mention.id), "--priority", "alta", "--agent", "claude")
        self.assertEqual(code, 1)
        self.assertIn("un proyecto no se delega", err)

        self.assertIsNone(self.store.task(task.id).priority)
        self.assertIsNone(self.store.task(mention.id).priority)

    def test_clearing_the_agent_of_a_mention_still_works(self):
        mention = self.store.add_mention(self.store.create_project("protas").id, self.day.id)

        self.assertIsNone(self.store.set_agent(mention.id, "").agent)

    def test_an_agent_report_waits_for_the_person_and_cannot_be_rewritten(self):
        done = self.store.add_task("Uno", self.day.id, agent="claude")
        self.store.complete_task(done.id, "Primera")
        review = self.store.add_task("Dos", self.day.id, agent="claude")
        self.store.flag_for_review(review.id, "Falta el token")

        for task_id in (done.id, review.id):
            with self.assertRaisesRegex(ValueError, "espera a la persona"):
                self.store.complete_task(task_id, "Otra")
            with self.assertRaisesRegex(ValueError, "espera a la persona"):
                self.store.flag_for_review(task_id, "Otra")

        self.assertEqual(self.store.task(done.id).result, "Primera")
        self.assertEqual(self.store.task(review.id).result, "Falta el token")

    def test_delegating_again_lets_the_agent_report_again(self):
        task = self.store.add_task("Uno", self.day.id, agent="claude")
        self.store.flag_for_review(task.id, "Falta el token")

        self.store.set_agent(task.id, "codex")
        task = self.store.complete_task(task.id, "Listo con el token nuevo")

        self.assertEqual((task.agent_state, task.result), ("done", "Listo con el token nuevo"))

    def test_a_nested_project_inherits_the_directory_of_the_one_that_holds_it(self):
        outer = self.store.create_project("protas")
        self.store.set_project_dir(outer.id, str(self.work))
        holder = self.store.add_task("Paquete", outer.id)
        inner = self.store.promote(holder.id)
        task = self.store.add_task("PKGBUILD", inner.id, agent="claude")

        self.assertEqual(self.store.effective_dir(task), str(self.work))

    def test_nested_projects_that_hold_each_other_do_not_loop(self):
        first = self.store.create_project("A")
        second = self.store.promote(self.store.add_task("B", first.id).id)
        self.store.add_mention(first.id, second.id)
        task = self.store.add_task("x", second.id, agent="claude")

        self.assertIsNone(self.store.effective_dir(task))

    def test_list_agent_starts_at_the_margin_when_the_parent_is_left_out(self):
        project = self.store.create_project("protas")
        parent = self.store.add_task("Publicar", project.id)
        child = self.store.add_task("PKGBUILD", project.id, parent_id=parent.id, agent="claude")
        grandchild = self.store.add_task("Firmar", project.id, parent_id=child.id, agent="claude")

        _, out, _ = self.run_cli("list", "--project", str(project.id), "--agent")
        code, data, err = self.run_cli("list", "--project", str(project.id), "--agent", "--json")

        self.assertEqual(
            out,
            f"{child.id} [ ] PKGBUILD  (@claude)\n{grandchild.id} [ ]   Firmar  (@claude)\n",
        )
        self.assertEqual(code, 0, err)
        self.assertEqual([e["depth"] for e in json.loads(data)["entries"]], [0, 1])


if __name__ == "__main__":
    unittest.main()
