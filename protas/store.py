"""Domain model: workspaces, tasks, projects and the daily rollover.

Core concepts
-------------
* A **workspace** is the unit the user works in. There are two kinds:

  - a **day**: one calendar day, its title is its date, it holds a note
    and the agenda of that day.
  - a **project**: a long lived space with its own title, its own note and
    its own tasks.

* A **task** lives inside a workspace. In a day it is a piece of work for
  that day. In a project it is part of the project.

* A **mention** is a day entry that points at a project. It keeps its place
  in the agenda and shows the live progress of the project.

* The **rollover** copies the pending work of a day into the next one. The
  original stays where it was, so every day keeps an honest record.
"""

from __future__ import annotations

import sqlite3
from datetime import date as Date
from datetime import timedelta
from pathlib import Path
from typing import Callable, Optional

from . import rules
from .db import connect, fts5_available
# Re-exported: the store stays the door the rest of the program uses.
from .models import (  # noqa: F401
    ISO_FORMAT,
    DayStat,
    HistoryEntry,
    Hit,
    ProjectHistory,
    ProjectRef,
    ProjectStat,
    Recurrence,
    Stats,
    Task,
    Workspace,
    _now,
    check_date,
    describe_event,
    today,
)
from .stats import compute_stats
from .text import build_match_query
from .text import matches as text_matches
from .text import terms as text_terms


_UNSET = object()


def _check_priority(value: int | None) -> int | None:
    """The stored form of a priority: None, or one of 1, 2, 3."""
    if value is None:
        return None
    if isinstance(value, int) and not isinstance(value, bool) and value in (1, 2, 3):
        return value
    raise ValueError(f"{value!r} no es una prioridad válida, usa 1, 2, 3 o ninguna")


def _check_estimate(value: int | None) -> int | None:
    """The stored form of an estimate: None, or a whole number of minutes."""
    if value is None:
        return None
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    raise ValueError("una estimación tiene que ser un número de minutos mayor que cero")


AGENT_MAX = 40


def _check_agent(value: str | None) -> str | None:
    """The stored form of an agent: one short word, trimmed; empty means none."""
    if value is None:
        return None
    value = value.strip()
    if any(ch.isspace() for ch in value):
        # A sentence here is an instruction typed in the wrong place.
        raise ValueError(
            "el nombre del agente es una sola palabra, como claude; "
            f"lo que tiene que hacer va en el texto de la entrada ({value})"
        )
    if len(value) > AGENT_MAX:
        raise ValueError(
            f"el nombre del agente tiene como máximo {AGENT_MAX} caracteres ({value})"
        )
    if ":" in value:
        # The history stores "agent: entry"; a colon would split it wrong.
        raise ValueError(f"el nombre del agente no puede llevar ':' ({value})")
    return value or None


def check_workdir(value: str | None) -> str | None:
    """The stored form of a working directory: absolute and existing.

    An empty value means none. The root is refused: an agent working there
    can touch anything on the machine.
    """
    if value is None or not value.strip():
        return None
    path = Path(value.strip()).expanduser().resolve()
    if path == Path(path.anchor):
        raise ValueError("el directorio de un agente no puede ser la raíz del sistema")
    if not path.is_dir():
        raise ValueError(f"{path} no es un directorio")
    return str(path)


class Store:
    """All persistence for workspaces, tasks and projects."""

    def __init__(
        self,
        path: Path | str | None = None,
        conn: sqlite3.Connection | None = None,
        notify: Callable[[str], None] | None = None,
    ):
        """Open the database at ``path``.

        ``notify`` receives one line when opening changed the database to
        fit this protas. Without it the store says nothing.
        """
        self.conn = conn if conn is not None else connect(path, notify=notify)
        self.fts_enabled = fts5_available()
        self._details: bool | None = None
        self._delegation: bool | None = None

    def has_details(self) -> bool:
        """True when this database carries priority and estimate.

        A database built by an older release, as the tests of the update
        chain do, lacks them; everything that reads or writes them asks
        first, so those databases keep working exactly as before.
        """
        if self._details is None:
            columns = {
                row[1] for row in self.conn.execute("PRAGMA table_info(tasks)").fetchall()
            }
            self._details = {"priority", "estimate"} <= columns
        return self._details

    def has_delegation(self) -> bool:
        """True when this database carries the agent columns (version 6)."""
        if self._delegation is None:
            columns = {
                row[1] for row in self.conn.execute("PRAGMA table_info(tasks)").fetchall()
            }
            self._delegation = {"agent", "agent_state", "result", "dir"} <= columns
        return self._delegation

    def _need_delegation(self) -> None:
        if not self.has_delegation():
            raise ValueError("esta base de datos no guarda la delegación a agentes")

    # ------------------------------------------------------------------
    # workspaces
    # ------------------------------------------------------------------
    def _to_workspace(self, row: sqlite3.Row) -> Workspace:
        return Workspace(
            id=row["id"],
            kind=row["kind"],
            title=row["title"],
            date=row["date"],
            note=row["note"],
            parent_id=row["parent_id"],
            dir=row["dir"] if "dir" in row.keys() else None,
        )

    def ensure_day(self, date_str: str) -> Workspace:
        """Return the day workspace, creating it when missing."""
        check_date(date_str)
        row = self._day_row(date_str)
        if row is None:
            # Another protas may create the same day between the look and
            # the insert: the date is unique, so the second one is ignored
            # and both end up reading the same row.
            self.conn.execute(
                """INSERT OR IGNORE INTO workspaces
                   (kind, title, date, note, parent_id, created_at)
                   VALUES ('day', ?, ?, '', NULL, ?)""",
                (date_str, date_str, _now()),
            )
            self.conn.commit()
            row = self._day_row(date_str)
        return self._to_workspace(row)

    def _day_row(self, date_str: str) -> Optional[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM workspaces WHERE kind = 'day' AND date = ?", (date_str,)
        ).fetchone()

    def create_project(self, title: str, parent_id: int | None = None) -> Workspace:
        """Create a project workspace."""
        title = title.strip()
        if not title:
            raise ValueError("a project needs a title")
        cursor = self.conn.execute(
            """INSERT INTO workspaces (kind, title, date, note, parent_id, created_at)
               VALUES ('project', ?, NULL, '', ?, ?)""",
            (title, parent_id, _now()),
        )
        self.conn.commit()
        return self.workspace(cursor.lastrowid)

    def workspace(self, workspace_id: int) -> Optional[Workspace]:
        row = self.conn.execute(
            "SELECT * FROM workspaces WHERE id = ?", (workspace_id,)
        ).fetchone()
        if row is None:
            return None
        return self._to_workspace(row)

    def day(self, date_str: str) -> Optional[Workspace]:
        row = self.conn.execute(
            "SELECT * FROM workspaces WHERE kind = 'day' AND date = ?", (date_str,)
        ).fetchone()
        if row is None:
            return None
        return self._to_workspace(row)

    def workspaces(self, kind: str | None = None) -> list[Workspace]:
        if kind:
            rows = self.conn.execute(
                "SELECT * FROM workspaces WHERE kind = ? ORDER BY date DESC, id DESC", (kind,)
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM workspaces ORDER BY date DESC, id DESC"
            ).fetchall()
        return [self._to_workspace(row) for row in rows]

    def set_note(self, workspace_id: int, note: str) -> Workspace:
        workspace = self.workspace(workspace_id)
        if workspace is None:
            raise ValueError(f"workspace {workspace_id} does not exist")
        self.conn.execute(
            "UPDATE workspaces SET note = ? WHERE id = ?", (note, workspace_id)
        )
        self.conn.commit()
        return self.workspace(workspace_id)

    def note(self, workspace_id: int) -> str:
        workspace = self.workspace(workspace_id)
        return workspace.note if workspace else ""

    def open_day(self, date_str: str | None = None) -> Workspace:
        """Open a day, bringing the pending work in when it is today.

        Only today receives it. A past day is a record, and a future day
        is only being looked at: copying the pending work there would leave
        a stale copy behind when the task is finished before that day
        comes. ``rollover`` still carries into any day on request.
        """
        date_str = date_str or today()
        day = self.ensure_day(date_str)
        if date_str == today():
            self.rollover(date_str)
            # After the carry: a rule whose earlier task just arrived is
            # linked to that copy instead of getting a second one.
            self.spawn_recurring(date_str)
        return day

    def discard_if_empty(self, workspace_id: int) -> bool:
        """Forget a day that holds nothing. Returns True when it was removed.

        Opening a day creates it, so only looking at one would leave an
        empty day behind. Today always stays, and so does any day with an
        entry or a note. A project is never discarded.
        """
        workspace = self.workspace(workspace_id)
        if workspace is None or not workspace.is_day or workspace.date == today():
            return False
        if workspace.note.strip():
            return False
        row = self.conn.execute(
            "SELECT 1 FROM tasks WHERE workspace_id = ?", (workspace_id,)
        ).fetchone()
        if row is not None:
            return False
        self.conn.execute("DELETE FROM workspaces WHERE id = ?", (workspace_id,))
        self.conn.commit()
        return True

    # ------------------------------------------------------------------
    # tasks
    # ------------------------------------------------------------------
    def _to_task(self, row: sqlite3.Row) -> Task:
        keys = row.keys()
        return Task(
            id=row["id"],
            workspace_id=row["workspace_id"],
            project_id=row["project_id"],
            parent_id=row["parent_id"],
            text=row["text"],
            done=bool(row["done"]),
            origin_id=row["origin_id"],
            position=row["position"],
            created_at=row["created_at"],
            priority=row["priority"] if "priority" in keys else None,
            estimate=row["estimate"] if "estimate" in keys else None,
            done_at=row["done_at"],
            agent=row["agent"] if "agent" in keys else None,
            agent_state=row["agent_state"] if "agent_state" in keys else None,
            result=row["result"] if "result" in keys else None,
            dir=row["dir"] if "dir" in keys else None,
        )

    def add_task(
        self,
        text: str,
        workspace_id: int,
        parent_id: int | None = None,
        day_id: int | None = None,
        priority: int | None = None,
        estimate: int | None = None,
        agent: str | None = None,
        dir: str | None = None,
    ) -> Task:
        """Create a task inside a workspace.

        With a parent inside a project the task nests under it. With a
        parent in a day the parent becomes a project and the task goes
        inside that project.
        """
        text = text.strip()
        if not text:
            raise ValueError("a task needs some text")
        priority = _check_priority(priority)
        estimate = _check_estimate(estimate)
        if (priority is not None or estimate is not None) and not self.has_details():
            raise ValueError("esta base de datos no guarda prioridad ni estimación")
        agent = _check_agent(agent)
        dir = check_workdir(dir)
        if agent is not None or dir is not None:
            self._need_delegation()
        workspace = self.workspace(workspace_id)
        if workspace is None:
            raise ValueError(f"workspace {workspace_id} does not exist")
        if parent_id is not None:
            parent = self.task(parent_id)
            if parent is None:
                raise ValueError(f"task {parent_id} does not exist")
            if parent.workspace_id != workspace_id:
                raise ValueError("the parent task belongs to another workspace")
            if workspace.is_day:
                # A day holds flat entries. A task that gets a subtask is a
                # project: it stays in the day as a mention and the subtask
                # goes inside, so the rollover carries one entry.
                project = self.promote(parent_id, day_id=workspace_id)
                return self.add_task(
                    text,
                    project.id,
                    day_id=day_id if day_id is not None else workspace_id,
                    priority=priority,
                    estimate=estimate,
                    agent=agent,
                    dir=dir,
                )

        position = self._next_position(workspace_id, parent_id)
        cursor = self.conn.execute(
            """INSERT INTO tasks
               (workspace_id, project_id, parent_id, text, done, done_at, origin_id,
                position, created_at)
               VALUES (?, NULL, ?, ?, 0, NULL, NULL, ?, ?)""",
            (workspace_id, parent_id, text, position, _now()),
        )
        new_id = cursor.lastrowid
        if priority is not None or estimate is not None:
            self.conn.execute(
                "UPDATE tasks SET priority = ?, estimate = ? WHERE id = ?",
                (priority, estimate, new_id),
            )
        if agent is not None or dir is not None:
            self.conn.execute(
                "UPDATE tasks SET agent = ?, agent_state = ?, dir = ? WHERE id = ?",
                (agent, "pending" if agent else None, dir, new_id),
            )
        if agent is not None:
            self._record_delegation(self.task(new_id), "agent_assigned", agent, day_id)
        if workspace.is_project:
            # New work reopens a project that was completed while empty.
            self._write_mentions_done(workspace_id, False)
            self.record_event(workspace_id, "task_added", text=text, day_id=day_id, task_id=new_id)
        self.conn.commit()
        return self.task(new_id)

    def _next_position(self, workspace_id: int, parent_id: int | None) -> int:
        if parent_id is None:
            row = self.conn.execute(
                """SELECT COALESCE(MAX(position), -1) + 1 FROM tasks
                   WHERE workspace_id = ? AND parent_id IS NULL""",
                (workspace_id,),
            ).fetchone()
        else:
            row = self.conn.execute(
                """SELECT COALESCE(MAX(position), -1) + 1 FROM tasks
                   WHERE workspace_id = ? AND parent_id = ?""",
                (workspace_id, parent_id),
            ).fetchone()
        return row[0]

    def task(self, task_id: int) -> Optional[Task]:
        row = self.conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if row is None:
            return None
        return self._to_task(row)

    def set_details(
        self,
        task_id: int,
        priority: int | None = _UNSET,  # type: ignore[assignment]
        estimate: int | None = _UNSET,  # type: ignore[assignment]
    ) -> Task:
        """Change the priority, the estimate, or both, of an entry.

        Only what the caller names moves; ``None`` clears one of them.
        """
        task = self.task(task_id)
        if task is None:
            raise ValueError(f"task {task_id} does not exist")
        if not self.has_details():
            raise ValueError("esta base de datos no guarda prioridad ni estimación")

        changes = []
        params: list[int | None] = []
        if priority is not _UNSET:
            changes.append("priority = ?")
            params.append(_check_priority(priority))
        if estimate is not _UNSET:
            changes.append("estimate = ?")
            params.append(_check_estimate(estimate))
        if not changes:
            return task

        params.append(task_id)
        self.conn.execute(f"UPDATE tasks SET {', '.join(changes)} WHERE id = ?", params)
        self.conn.commit()
        return self.task(task_id)

    # ------------------------------------------------------------------
    # delegation to AI agents
    # ------------------------------------------------------------------
    def _delegated(self, task_id: int) -> Task:
        task = self.task(task_id)
        if task is None:
            raise ValueError(f"task {task_id} does not exist")
        self._need_delegation()
        return task

    def set_agent(self, task_id: int, agent: str | None) -> Task:
        """Delegate an entry to an agent, leaving it pending for it.

        An empty agent takes the delegation away; the result the agent left,
        if any, stays on the entry.
        """
        task = self._delegated(task_id)
        agent = self.check_delegation(task, agent)
        state = "pending" if agent else None
        if (task.agent, task.agent_state) == (agent, state):
            return task
        self.conn.execute(
            "UPDATE tasks SET agent = ?, agent_state = ? WHERE id = ?",
            (agent, state, task_id),
        )
        if agent:
            self._record_delegation(task, "agent_assigned", agent)
        elif task.agent:
            self._record_delegation(task, "agent_removed", task.agent)
        self.conn.commit()
        return self.task(task_id)

    def check_delegation(self, task: Task, agent: str | None) -> str | None:
        """The agent ``task`` would be delegated to, or why it cannot be.

        A mention stands for a whole project: its tasks are delegated, not
        the project. Clearing is always allowed.
        """
        agent = _check_agent(agent)
        if agent and task.is_mention:
            raise ValueError("un proyecto no se delega a un agente; delega sus tareas")
        return agent

    def set_dir(self, task_id: int, path: str | None) -> Task:
        """Set where an agent works on this entry; empty clears it."""
        self._delegated(task_id)
        self.conn.execute("UPDATE tasks SET dir = ? WHERE id = ?", (check_workdir(path), task_id))
        self.conn.commit()
        return self.task(task_id)

    def set_project_dir(self, project_id: int, path: str | None) -> Workspace:
        """Set the directory the tasks of a project inherit; empty clears it."""
        project = self.workspace(project_id)
        if project is None or not project.is_project:
            raise ValueError(f"project {project_id} does not exist")
        self._need_delegation()
        self.conn.execute(
            "UPDATE workspaces SET dir = ? WHERE id = ?", (check_workdir(path), project_id)
        )
        self.conn.commit()
        return self.workspace(project_id)

    def effective_dir(self, task: Task) -> str | None:
        """Where an agent works on an entry.

        The entry's own directory wins; otherwise the nearest project that
        holds it (or that a mention points at) gives its own. With neither
        there is no directory.
        """
        if task.dir:
            return task.dir
        start = task.project_id if task.is_mention else task.workspace_id
        workspace = self.workspace(start)
        seen: set[int] = set()
        while workspace is not None and workspace.is_project and workspace.id not in seen:
            if workspace.dir:
                return workspace.dir
            seen.add(workspace.id)
            above = workspace.parent_id or self._holding_project(workspace.id)
            workspace = self.workspace(above) if above else None
        return None

    def _holding_project(self, project_id: int) -> int | None:
        """The project whose entries mention ``project_id``: the one it grew from."""
        row = self.conn.execute(
            """SELECT w.id FROM tasks t JOIN workspaces w ON w.id = t.workspace_id
               WHERE t.project_id = ? AND w.kind = 'project'
               ORDER BY t.id LIMIT 1""",
            (project_id,),
        ).fetchone()
        return row["id"] if row is not None else None

    def agents_used(self) -> list[str]:
        """Every agent some entry was delegated to, for suggestions."""
        if not self.has_delegation():
            return []
        rows = self.conn.execute(
            "SELECT DISTINCT agent FROM tasks WHERE agent IS NOT NULL ORDER BY agent"
        ).fetchall()
        return [row[0] for row in rows]

    def claim_task(self, task_id: int) -> Task:
        """An agent says it is working on the entry. Only a pending one."""
        task = self._delegated(task_id)
        if task.agent_state is None:
            raise ValueError(f"la tarea {task_id} no está delegada a un agente")
        cursor = self.conn.execute(
            "UPDATE tasks SET agent_state = 'claimed' WHERE id = ? AND agent_state = 'pending'",
            (task_id,),
        )
        if cursor.rowcount == 0:
            self.conn.commit()
            raise ValueError(f"la tarea {task_id} ya fue tomada o terminada")
        self._record_delegation(task, "agent_claimed", task.agent)
        self.conn.commit()
        return self.task(task_id)

    def complete_task(self, task_id: int, result: str) -> Task:
        """The agent finished: its result waits for the person to confirm it."""
        return self._agent_outcome(task_id, "done", result)

    def flag_for_review(self, task_id: int, reason: str) -> Task:
        """The agent could not finish or needs a decision from the person."""
        return self._agent_outcome(task_id, "review", reason)

    def _agent_outcome(self, task_id: int, state: str, text: str) -> Task:
        task = self._delegated(task_id)
        if task.agent_state is None:
            raise ValueError(f"la tarea {task_id} no está delegada a un agente")
        if task.agent_state in ("done", "review"):
            raise ValueError(
                f"la tarea {task_id} ya espera a la persona; para que un agente"
                " vuelva a trabajarla, hay que delegarla otra vez"
            )
        text = (text or "").strip()
        if not text:
            raise ValueError("el agente tiene que dejar un texto")
        self.conn.execute(
            "UPDATE tasks SET agent_state = ?, result = ? WHERE id = ?", (state, text, task_id)
        )
        self._record_delegation(task, f"agent_{state}", task.agent)
        self.conn.commit()
        return self.task(task_id)

    def _record_delegation(
        self, task: Task, kind: str, agent: str, day_id: int | None = None
    ) -> None:
        """Tell the story of a delegation: who, and on which entry.

        A mention belongs to the story of its project, like completing it.
        An agent's report never creates a day: it may come from a project
        that is on nobody's agenda. The caller commits.
        """
        workspace_id = task.project_id if task.is_mention else task.workspace_id
        self.record_event(
            workspace_id,
            kind,
            text=f"{agent}: {self.title_of(task)}",
            day_id=day_id,
            task_id=task.id,
            create_day=False,
        )

    def tasks_of(self, workspace_id: int, include_done: bool = True) -> list[Task]:
        """Return the top level entries of a workspace with their children.

        Entries with a priority come first, from alta to baja, and the rest
        keep the manual order. A database without the columns keeps that
        manual order for everything.
        """
        order = "COALESCE(priority, 4), position, id" if self.has_details() else "position, id"
        rows = self.conn.execute(
            f"SELECT * FROM tasks WHERE workspace_id = ? ORDER BY {order}", (workspace_id,)
        ).fetchall()

        nodes = {row["id"]: self._to_task(row) for row in rows}
        roots: list[Task] = []
        for row in rows:
            node = nodes[row["id"]]
            parent = nodes.get(row["parent_id"]) if row["parent_id"] is not None else None
            if parent is None:
                roots.append(node)
            else:
                parent.children.append(node)

        if include_done:
            return roots
        return self._prune(roots)

    def _prune(self, tasks: list[Task]) -> list[Task]:
        """Drop finished entries, keeping parents that still hold open work."""
        kept: list[Task] = []
        for task in tasks:
            task.children = self._prune(task.children)
            if self.is_done(task) and not task.children:
                continue
            kept.append(task)
        return kept

    # ------------------------------------------------------------------
    # state
    # ------------------------------------------------------------------
    def is_done(self, task: Task) -> bool:
        """The live state of an entry.

        A mention follows the state of its project, because a project is
        one thing with one state, no matter how many days mention it.
        """
        if task.project_id is not None:
            return self.project_is_done(task.project_id)
        return task.done

    def project_state(
        self, project_id: int, _seen: frozenset[int] = frozenset()
    ) -> dict[str, int]:
        """How many entries a project holds and how many are done.

        A project inside the project counts as one entry with its live
        state. ``_seen`` holds the projects already being counted, so two
        projects that mention each other cannot loop.
        """
        seen = _seen | {project_id}
        rows = self.conn.execute(
            "SELECT done, project_id FROM tasks WHERE workspace_id = ?", (project_id,)
        ).fetchall()
        return rules.project_counts(
            rows, seen, lambda inner: self.project_is_done(inner, seen)
        )

    def project_is_done(self, project_id: int, _seen: frozenset[int] = frozenset()) -> bool:
        """The live state of a project.

        A project with tasks is done when all of them are. A project
        without tasks has nothing to derive its state from, so it keeps it
        on the entries that mention it, like a plain task would.
        """
        mentioned_done = self.conn.execute(
            "SELECT 1 FROM tasks WHERE project_id = ? AND done = 1", (project_id,)
        ).fetchone()
        return rules.project_is_done(
            self.project_state(project_id, _seen), mentioned_done is not None
        )

    def set_done(self, task_id: int, done: bool = True, day_id: int | None = None) -> Task:
        """Complete or reopen an entry.

        Completing a project entry completes the whole project. Completing
        a task inside a project completes its children too.
        """
        task = self.task(task_id)
        if task is None:
            raise ValueError(f"task {task_id} does not exist")

        if task.project_id is not None:
            self._set_project_done(task.project_id, done)
            self.record_event(
                task.project_id,
                "project_completed" if done else "project_reopened",
                day_id=day_id if day_id is not None else task.workspace_id,
            )
            self.conn.commit()
            return self.task(task_id)

        self._write_done(task_id, done)
        if done:
            for descendant in self._descendants(task_id):
                self._write_done(descendant, True)
        else:
            for ancestor in self._ancestors(task_id):
                self._write_done(ancestor, False)

        workspace = self.workspace(task.workspace_id)
        if workspace is not None and workspace.is_project:
            self.record_event(
                workspace.id,
                "task_done" if done else "task_undone",
                text=task.text,
                day_id=day_id,
                task_id=task_id,
            )

        self.conn.commit()
        return self.task(task_id)

    def _set_project_done(
        self, project_id: int, done: bool, _seen: frozenset[int] = frozenset()
    ) -> None:
        seen = _seen | {project_id}
        rows = self.conn.execute(
            "SELECT id, project_id FROM tasks WHERE workspace_id = ?", (project_id,)
        ).fetchall()
        for row in rows:
            self._write_done(row["id"], done)
            # A project inside goes the same way, with everything it holds.
            if row["project_id"] is not None and row["project_id"] not in seen:
                self._set_project_done(row["project_id"], done, seen)
        if not rows:
            # Nothing inside to complete: the state goes on every entry
            # that mentions the project, so all the days agree.
            self._write_mentions_done(project_id, done)

    def _write_mentions_done(self, project_id: int, done: bool) -> None:
        self.conn.execute(
            "UPDATE tasks SET done = ?, done_at = ? WHERE project_id = ?",
            (1 if done else 0, _now() if done else None, project_id),
        )

    def _write_done(self, task_id: int, done: bool) -> None:
        self.conn.execute(
            "UPDATE tasks SET done = ?, done_at = ? WHERE id = ?",
            (1 if done else 0, _now() if done else None, task_id),
        )

    def _descendants(self, task_id: int) -> list[int]:
        found: list[int] = []
        frontier = [task_id]
        while frontier:
            current = frontier.pop()
            children = self.conn.execute(
                "SELECT id FROM tasks WHERE parent_id = ?", (current,)
            ).fetchall()
            for child in children:
                found.append(child["id"])
                frontier.append(child["id"])
        return found

    def _ancestors(self, task_id: int) -> list[int]:
        found: list[int] = []
        current = self.task(task_id)
        while current is not None and current.parent_id is not None:
            parent = self.task(current.parent_id)
            if parent is None:
                break
            found.append(parent.id)
            current = parent
        return found

    def set_text(self, task_id: int, text: str) -> Task:
        text = text.strip()
        if not text:
            raise ValueError("a task needs some text")
        task = self.task(task_id)
        if task is None:
            raise ValueError(f"task {task_id} does not exist")
        if task.project_id is not None:
            # A mention shows the title of its project.
            workspace = self.workspace(task.project_id)
            if workspace is not None:
                self.conn.execute(
                    "UPDATE workspaces SET title = ? WHERE id = ?", (text, task.project_id)
                )
                self.conn.commit()
                return self.task(task_id)
        self.conn.execute("UPDATE tasks SET text = ? WHERE id = ?", (text, task_id))
        self.conn.commit()
        return self.task(task_id)

    def delete_task(self, task_id: int) -> None:
        """Remove an entry. Removing a mention leaves the project alive."""
        if self.task(task_id) is None:
            raise ValueError(f"task {task_id} does not exist")
        self.conn.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
        self.conn.commit()

    # ------------------------------------------------------------------
    # projects
    # ------------------------------------------------------------------
    def promote(self, task_id: int, day_id: int | None = None) -> Workspace:
        """Turn a task into a project workspace.

        The task becomes a mention of the project, keeping its place in the
        agenda, and its children move inside the new workspace.
        """
        task = self.task(task_id)
        if task is None:
            raise ValueError(f"task {task_id} does not exist")
        if task.project_id is not None:
            workspace = self.workspace(task.project_id)
            if workspace is None:
                raise ValueError(f"project {task.project_id} does not exist")
            return workspace

        project = self.create_project(task.text)

        children = self.conn.execute(
            "SELECT id FROM tasks WHERE parent_id = ?", (task_id,)
        ).fetchall()
        for child in children:
            self.conn.execute(
                "UPDATE tasks SET workspace_id = ?, parent_id = NULL WHERE id = ?",
                (project.id, child["id"]),
            )

        self.conn.execute(
            "UPDATE tasks SET project_id = ? WHERE id = ?", (project.id, task_id)
        )
        self.record_event(
            project.id,
            "created",
            text=task.text,
            day_id=day_id if day_id is not None else task.workspace_id,
            task_id=task_id,
        )
        self.conn.commit()
        return project

    def add_mention(self, project_id: int, workspace_id: int) -> Task:
        """Add a project to the agenda of a day."""
        project = self.workspace(project_id)
        if project is None or not project.is_project:
            raise ValueError(f"project {project_id} does not exist")
        position = self._next_position(workspace_id, None)
        cursor = self.conn.execute(
            """INSERT INTO tasks
               (workspace_id, project_id, parent_id, text, done, done_at, origin_id,
                position, created_at)
               VALUES (?, ?, NULL, ?, 0, NULL, NULL, ?, ?)""",
            (workspace_id, project_id, project.title, position, _now()),
        )
        self.conn.commit()
        return self.task(cursor.lastrowid)

    def projects(self) -> list[ProjectRef]:
        """Every project with its live state and the days that mention it."""
        refs: list[ProjectRef] = []
        for workspace in self.workspaces("project"):
            state = self.project_state(workspace.id)
            mentions = self.conn.execute(
                "SELECT COUNT(*) FROM tasks WHERE project_id = ?", (workspace.id,)
            ).fetchone()[0]
            days = [
                row["date"]
                for row in self.conn.execute(
                    """SELECT DISTINCT w.date FROM tasks t
                       JOIN workspaces w ON w.id = t.workspace_id
                       WHERE t.project_id = ? AND w.kind = 'day'
                       ORDER BY w.date""",
                    (workspace.id,),
                ).fetchall()
            ]
            refs.append(
                ProjectRef(
                    workspace=workspace,
                    total=state["total"],
                    done=state["done"],
                    open=state["open"],
                    mentions=mentions,
                    days=days,
                )
            )
        return refs

    def title_of(self, task: Task) -> str:
        """The title to show for an entry."""
        if task.project_id is not None:
            project = self.workspace(task.project_id)
            if project is not None:
                return project.title
        return task.text

    def origin_date(self, task: Task) -> Optional[str]:
        """The day a carried entry comes from."""
        if task.origin_id is None:
            return None
        origin = self.task(task.origin_id)
        if origin is None:
            return None
        workspace = self.workspace(origin.workspace_id)
        if workspace is None or not workspace.date:
            return None
        return workspace.date

    def origin_label(self, task: Task, reference_date: str | None = None) -> str:
        """Where an entry comes from, for the user to read.

        An entry that was carried from another day says so, so the agenda
        shows what came from yesterday and what was added today.
        """
        date = self.origin_date(task)
        if not date:
            return ""

        reference = reference_date or today()
        if date == reference:
            return ""
        try:
            previous = (
                Date.fromisoformat(reference) - timedelta(days=1)
            ).strftime(ISO_FORMAT)
        except ValueError:
            previous = ""
        if date == previous:
            return "  (de ayer)"
        return f"  (de {date})"

    def counts(self, workspace_id: int) -> dict[str, int]:
        """Totals for a workspace, with the live state of its entries."""
        tasks = self.tasks_of(workspace_id)
        done = sum(1 for task in tasks if self.is_done(task))
        mentions = sum(1 for task in tasks if task.is_mention)
        return {
            "total": len(tasks),
            "done": done,
            "open": len(tasks) - done,
            "projects": mentions,
        }

    # ------------------------------------------------------------------
    # rollover
    # ------------------------------------------------------------------
    def rollover(self, target: str | None = None) -> list[int]:
        """Carry pending work into ``target`` and return the new entry ids.

        Only the newest appearance of every lineage travels, so a task
        walks one day at a time instead of piling up copies. A project is
        carried as a mention while it still has open work. An entry whose
        carried copy was deleted stays behind.
        """
        target_str = target or today()
        target_workspace = self.ensure_day(target_str)

        rows = self.conn.execute(
            """SELECT t.*, w.date AS day_date FROM tasks t
               JOIN workspaces w ON w.id = t.workspace_id
               WHERE w.kind = 'day' AND w.date < ?
               ORDER BY w.date, t.id""",
            (target_str,),
        ).fetchall()
        if not rows:
            return []

        carried: list[int] = []
        for source in rules.lineage_heads(rows):
            if self._entry_is_done(source):
                continue
            if self._already_carried(source["id"], target_workspace.id):
                continue
            if self._copy_was_deleted(source["id"], target_str):
                continue
            if source["project_id"] is not None and self._already_mentioned(
                source["project_id"], target_workspace.id
            ):
                # The day already has this project on its agenda.
                continue
            rule_id = self._recurrence_of(source["id"])
            if rule_id is not None and self._recurrence_task_in(
                rule_id, target_workspace.id, pending_only=True
            ) is not None:
                # A day holds one pending task per rule. An older task of
                # the rule that was reopened stays pending where it is.
                continue
            # The trip is written down before the copy is made. The ledger
            # takes one row per entry and day, so when two protas carry at
            # once the second one waits here, finds the trip taken and
            # leaves the entry alone.
            claim = self.conn.execute(
                "INSERT OR IGNORE INTO carries (origin_id, workspace_id, created_at) "
                "VALUES (?, ?, ?)",
                (source["id"], target_workspace.id, _now()),
            )
            if claim.rowcount == 0:
                continue
            carried.append(self._copy_entry(source, target_workspace.id))

        self.conn.commit()
        return carried

    # ------------------------------------------------------------------
    # recurring tasks
    # ------------------------------------------------------------------
    def add_recurrence(self, text: str, every: str) -> Recurrence:
        """Create a rule. ``every`` is what the user typed: day, lun,jue or 15."""
        text = text.strip()
        if not text:
            raise ValueError("una tarea recurrente necesita un texto")
        pattern = rules.parse_recurrence(every)
        cursor = self.conn.execute(
            "INSERT INTO recurrences (text, pattern, created_at) VALUES (?, ?, ?)",
            (text, pattern, _now()),
        )
        self.conn.commit()
        return self._recurrence(cursor.lastrowid)

    def recurrences(self) -> list[Recurrence]:
        rows = self.conn.execute("SELECT * FROM recurrences ORDER BY id").fetchall()
        return [self._to_recurrence(row) for row in rows]

    def remove_recurrence(self, recurrence_id: int) -> None:
        """Forget a rule. The tasks it already made stay where they are."""
        if self._recurrence(recurrence_id) is None:
            raise ValueError(f"recurring task {recurrence_id} does not exist")
        self.conn.execute("DELETE FROM recurrences WHERE id = ?", (recurrence_id,))
        self.conn.commit()

    def spawn_recurring(self, date_str: str | None = None) -> list[int]:
        """Give ``date_str`` the tasks of the rules that fire on it.

        Returns the ids of the tasks that were created. Each rule is
        settled once per day: asking again changes nothing, and a task
        that was deleted does not come back. A rule whose earlier task is
        still pending, and was carried into this day, keeps that one.
        """
        date_str = date_str or today()
        check_date(date_str)
        day = self.ensure_day(date_str)
        when = Date.fromisoformat(date_str)

        spawned: list[int] = []
        for rule in self.recurrences():
            if not rules.recurrence_fires(rule.pattern, when):
                continue
            # The day is claimed in the ledger before the task exists. The
            # ledger takes one row per rule and day, so when two protas
            # open the day at once only one of them gets to make the task.
            claim = self.conn.execute(
                "INSERT OR IGNORE INTO recurrence_tasks (recurrence_id, date, task_id) "
                "VALUES (?, ?, NULL)",
                (rule.id, date_str),
            )
            self.conn.commit()
            if claim.rowcount == 0:
                continue

            task_id = self._recurrence_task_in(rule.id, day.id)
            if task_id is None:
                task_id = self.add_task(rule.text, day.id).id
                spawned.append(task_id)
            self.conn.execute(
                "UPDATE recurrence_tasks SET task_id = ? WHERE recurrence_id = ? AND date = ?",
                (task_id, rule.id, date_str),
            )
            self.conn.commit()
        return spawned

    def _recurrence_task_in(
        self, recurrence_id: int, workspace_id: int, pending_only: bool = False
    ) -> int | None:
        """The entry of a workspace that descends from a task of the rule.

        A carried copy points at its source through ``origin_id``, so the
        tasks of a rule are the ones it made plus everything copied from
        them. ``pending_only`` leaves out the ones already done.
        """
        pending = " AND t.done = 0" if pending_only else ""
        row = self.conn.execute(
            """WITH RECURSIVE line(id) AS (
                   SELECT task_id FROM recurrence_tasks
                   WHERE recurrence_id = ? AND task_id IS NOT NULL
                   UNION
                   SELECT t.id FROM tasks t JOIN line ON t.origin_id = line.id
               )
               SELECT t.id FROM tasks t JOIN line ON line.id = t.id
               WHERE t.workspace_id = ?"""
            + pending
            + " ORDER BY t.id DESC LIMIT 1",
            (recurrence_id, workspace_id),
        ).fetchone()
        return row["id"] if row is not None else None

    def _recurrence_of(self, task_id: int) -> int | None:
        """The rule an entry comes from, following its copies back to the
        task the rule made; None for an entry no rule made."""
        row = self.conn.execute(
            """WITH RECURSIVE up(id, origin_id) AS (
                   SELECT id, origin_id FROM tasks WHERE id = ?
                   UNION
                   SELECT t.id, t.origin_id FROM tasks t JOIN up ON t.id = up.origin_id
               )
               SELECT rt.recurrence_id FROM recurrence_tasks rt
               JOIN up ON rt.task_id = up.id LIMIT 1""",
            (task_id,),
        ).fetchone()
        return row["recurrence_id"] if row is not None else None

    def _recurrence(self, recurrence_id: int) -> Optional[Recurrence]:
        row = self.conn.execute(
            "SELECT * FROM recurrences WHERE id = ?", (recurrence_id,)
        ).fetchone()
        return self._to_recurrence(row) if row is not None else None

    @staticmethod
    def _to_recurrence(row: sqlite3.Row) -> Recurrence:
        return Recurrence(
            id=row["id"], text=row["text"], pattern=row["pattern"], created_at=row["created_at"]
        )

    def _already_mentioned(self, project_id: int, workspace_id: int) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM tasks WHERE workspace_id = ? AND project_id = ?",
            (workspace_id, project_id),
        ).fetchone()
        return row is not None

    def _entry_is_done(self, row: sqlite3.Row) -> bool:
        if row["project_id"] is not None:
            return self.project_is_done(row["project_id"])
        return bool(row["done"])

    def _already_carried(self, origin_id: int, workspace_id: int) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM carries WHERE origin_id = ? AND workspace_id = ?",
            (origin_id, workspace_id),
        ).fetchone()
        return row is not None

    def _copy_was_deleted(self, origin_id: int, target: str) -> bool:
        """True when the entry already travelled and its copy is gone.

        ``origin_id`` is the newest appearance of its lineage before
        ``target``. If the ledger says it was carried into an earlier day,
        a living copy would be newer than it, so the user deleted that
        copy: the entry is not wanted any more and its journey ends there.
        """
        row = self.conn.execute(
            """SELECT 1 FROM carries c JOIN workspaces w ON w.id = c.workspace_id
               WHERE c.origin_id = ? AND w.date < ?""",
            (origin_id, target),
        ).fetchone()
        return row is not None

    def _copy_entry(self, row: sqlite3.Row, workspace_id: int) -> int:
        """Copy a day entry (a task or a project mention) into a day."""
        cursor = self.conn.execute(
            """INSERT INTO tasks
               (workspace_id, project_id, parent_id, text, done, done_at, origin_id,
                position, created_at)
               VALUES (?, ?, NULL, ?, 0, NULL, ?, ?, ?)""",
            (
                workspace_id,
                row["project_id"],
                row["text"],
                row["id"],
                row["position"],
                _now(),
            ),
        )
        if self.has_details():
            self.conn.execute(
                "UPDATE tasks SET priority = ?, estimate = ? WHERE id = ?",
                (row["priority"], row["estimate"], cursor.lastrowid),
            )
        if self.has_delegation() and (row["agent_state"] or row["result"] or row["dir"]):
            # The delegation travels with the entry. A claimed one goes back
            # to pending: the agent that took it may not come back, and
            # another must be able to take it.
            state = "pending" if row["agent_state"] == "claimed" else row["agent_state"]
            self.conn.execute(
                "UPDATE tasks SET agent = ?, agent_state = ?, result = ?, dir = ? WHERE id = ?",
                (row["agent"], state, row["result"], row["dir"], cursor.lastrowid),
            )
        self.conn.execute(
            "INSERT OR IGNORE INTO carries (origin_id, workspace_id, created_at) "
            "VALUES (?, ?, ?)",
            (row["id"], workspace_id, _now()),
        )
        return cursor.lastrowid

    # ------------------------------------------------------------------
    # history
    # ------------------------------------------------------------------
    def context_day(self, workspace_id: int) -> int:
        """The day the user is working from, inferred from a workspace.

        A day is its own context. A project is worked from the last day it
        was on the agenda, and today when it was never scheduled.
        """
        found = self.existing_context_day(workspace_id)
        return found if found is not None else self.ensure_day(today()).id

    def existing_context_day(self, workspace_id: int) -> int | None:
        """The day ``context_day`` would give, only when it exists; never writes."""
        workspace = self.workspace(workspace_id)
        if workspace is None:
            return None
        if workspace.is_day:
            return workspace.id
        row = self.conn.execute(
            """SELECT w.id FROM tasks t JOIN workspaces w ON w.id = t.workspace_id
               WHERE t.project_id = ? AND w.kind = 'day' AND w.date <= ?
               ORDER BY w.date DESC LIMIT 1""",
            (workspace_id, today()),
        ).fetchone()
        return row["id"] if row is not None else None

    def record_event(
        self,
        workspace_id: int,
        kind: str,
        text: str = "",
        day_id: int | None = None,
        task_id: int | None = None,
        create_day: bool = True,
    ) -> None:
        """Append a line to the story of a workspace.

        The day of the event is the day the user was working from, which
        is not always the day the event happened on. Without
        ``create_day`` a missing context day is not created: the event
        takes today's date.
        """
        if day_id is None:
            day_id = (
                self.context_day(workspace_id)
                if create_day
                else self.existing_context_day(workspace_id)
            )
        day = self.workspace(day_id) if day_id is not None else None
        date = day.date if day is not None and day.date else today()

        self.conn.execute(
            """INSERT INTO events (workspace_id, date, task_id, kind, text, created_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (workspace_id, date, task_id, kind, text, _now()),
        )

    def history(self, project_id: int) -> ProjectHistory:
        """The story of a project, day by day."""
        project = self.workspace(project_id)
        if project is None:
            raise ValueError(f"project {project_id} does not exist")

        entries: list[HistoryEntry] = []

        for row in self.conn.execute(
            """SELECT * FROM events WHERE workspace_id = ? ORDER BY created_at, id""",
            (project_id,),
        ).fetchall():
            entries.append(
                HistoryEntry(row["date"], row["kind"], row["text"], row["created_at"])
            )

        # The days the project was on the agenda come from the mentions.
        for row in self.conn.execute(
            """SELECT DISTINCT w.date AS date, MIN(t.created_at) AS at
               FROM tasks t JOIN workspaces w ON w.id = t.workspace_id
               WHERE t.project_id = ? AND w.kind = 'day'
               GROUP BY w.date ORDER BY w.date""",
            (project_id,),
        ).fetchall():
            entries.append(HistoryEntry(row["date"], "mentioned", "en la agenda", row["at"]))

        entries.sort(key=lambda entry: (entry.date, entry.at, entry.kind))

        days = sorted({entry.date for entry in entries})
        return ProjectHistory(
            project=project,
            entries=entries,
            first_day=days[0] if days else None,
            last_day=days[-1] if days else None,
            days=days,
        )

    # ------------------------------------------------------------------
    # statistics
    # ------------------------------------------------------------------
    def stats(self, days: int = 14) -> Stats:
        """Numbers for the last ``days`` days. The counting lives in ``stats``."""
        estimate = "t.estimate" if self.has_details() else "NULL"
        rows = self.conn.execute(
            f"""SELECT t.id, t.origin_id, t.done, t.project_id, {estimate} AS estimate,
                   w.date AS date
               FROM tasks t JOIN workspaces w ON w.id = t.workspace_id
               WHERE w.kind = 'day'"""
        ).fetchall()
        event_dates = [
            row["date"] for row in self.conn.execute(
                # What an agent does is not the person's activity.
                "SELECT DISTINCT date FROM events WHERE substr(kind, 1, 6) != 'agent_'"
            ).fetchall()
        ]

        projects: list[ProjectStat] = []
        for project in self.projects():
            history = self.history(project.workspace.id)
            projects.append(
                ProjectStat(
                    workspace=project.workspace,
                    total=project.total,
                    done=project.done,
                    days_active=len(history.days),
                    first_day=history.first_day,
                    last_day=history.last_day,
                )
            )

        return compute_stats(rows, event_dates, projects, days, Date.today())

    # ------------------------------------------------------------------
    # search
    # ------------------------------------------------------------------
    def search(
        self,
        term: str,
        since: str | None = None,
        until: str | None = None,
        kinds: tuple[str, ...] = ("task", "note", "day", "project"),
        state: str | None = None,
        limit: int = 50,
    ) -> list[Hit]:
        """Search tasks, notes and workspace titles at once.

        Every term of the query must be present (AND). A trailing ``*``
        asks for a prefix match and the search ignores case and accents.
        """
        if not text_terms(term):
            return []

        hits: list[Hit] = []
        indexed = False

        if self.fts_enabled:
            try:
                hits = self._search_indexed(term, since, until, kinds, state)
                indexed = True
            except sqlite3.Error:
                hits = []

        if not indexed:
            hits = self._search_scanned(term, since, until, kinds, state)

        order = {"task": 0, "note": 1, "day": 2, "project": 3}
        hits.sort(key=lambda hit: hit.task_id or 0)
        hits.sort(key=lambda hit: order.get(hit.kind, 9))
        hits.sort(key=lambda hit: hit.date, reverse=True)

        if limit and limit > 0:
            hits = hits[:limit]
        return hits

    def _search_indexed(
        self,
        term: str,
        since: str | None,
        until: str | None,
        kinds: tuple[str, ...],
        state: str | None,
    ) -> list[Hit]:
        hits: list[Hit] = []

        if "task" in kinds:
            query = build_match_query(term)
            if query:
                sql = """SELECT t.id AS task_id, w.date AS date, t.text AS text,
                                w.id AS workspace_id, bm25(tasks_fts) AS score
                         FROM tasks_fts
                         JOIN tasks t ON t.id = tasks_fts.rowid
                         JOIN workspaces w ON w.id = t.workspace_id
                         WHERE tasks_fts MATCH ?"""
                params: list = [query]
                if since:
                    sql += " AND w.date >= ?"
                    params.append(since)
                if until:
                    sql += " AND w.date <= ?"
                    params.append(until)
                if state == "open":
                    sql += " AND t.done = 0"
                elif state == "done":
                    sql += " AND t.done = 1"
                sql += " ORDER BY w.date DESC, t.id DESC"
                for row in self.conn.execute(sql, params):
                    hits.append(
                        Hit(
                            "task",
                            row["date"] or "",
                            row["text"],
                            row["task_id"],
                            row["score"],
                            row["workspace_id"],
                        )
                    )

        if "note" in kinds:
            query = build_match_query(term, column="note")
            if query:
                sql = """SELECT w.date AS date, w.title AS title, w.note AS text,
                                w.id AS workspace_id, bm25(workspaces_fts) AS score
                         FROM workspaces_fts
                         JOIN workspaces w ON w.id = workspaces_fts.rowid
                         WHERE workspaces_fts MATCH ? AND w.note != ''"""
                params = [query]
                if since:
                    sql += " AND w.date >= ?"
                    params.append(since)
                if until:
                    sql += " AND w.date <= ?"
                    params.append(until)
                sql += " ORDER BY w.date DESC"
                for row in self.conn.execute(sql, params):
                    hits.append(
                        Hit(
                            "note",
                            row["date"] or "",
                            row["text"],
                            None,
                            row["score"],
                            row["workspace_id"],
                        )
                    )

        for kind in ("day", "project"):
            if kind not in kinds:
                continue
            query = build_match_query(term, column="title")
            if query:
                sql = """SELECT w.date AS date, w.title AS text, w.id AS workspace_id,
                                bm25(workspaces_fts) AS score
                         FROM workspaces_fts
                         JOIN workspaces w ON w.id = workspaces_fts.rowid
                         WHERE workspaces_fts MATCH ? AND w.kind = ?"""
                params = [query, kind]
                if since:
                    sql += " AND w.date >= ?"
                    params.append(since)
                if until:
                    sql += " AND w.date <= ?"
                    params.append(until)
                sql += " ORDER BY w.date DESC"
                for row in self.conn.execute(sql, params):
                    hits.append(
                        Hit(
                            kind,
                            row["date"] or "",
                            row["text"],
                            None,
                            row["score"],
                            row["workspace_id"],
                        )
                    )

        return hits

    def _search_scanned(
        self,
        term: str,
        since: str | None,
        until: str | None,
        kinds: tuple[str, ...],
        state: str | None,
    ) -> list[Hit]:
        """Search without the index, comparing words in Python."""
        query_terms = text_terms(term)
        hits: list[Hit] = []

        if "task" in kinds:
            clauses: list[str] = []
            params: list = []
            if since:
                clauses.append("w.date >= ?")
                params.append(since)
            if until:
                clauses.append("w.date <= ?")
                params.append(until)
            if state == "open":
                clauses.append("t.done = 0")
            elif state == "done":
                clauses.append("t.done = 1")
            where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
            sql = f"""SELECT t.id AS task_id, w.date AS date, t.text AS text,
                             w.id AS workspace_id
                      FROM tasks t JOIN workspaces w ON w.id = t.workspace_id{where}
                      ORDER BY w.date DESC, t.id DESC"""
            for row in self.conn.execute(sql, params):
                if text_matches(row["text"], query_terms):
                    hits.append(
                        Hit(
                            "task",
                            row["date"] or "",
                            row["text"],
                            row["task_id"],
                            workspace_id=row["workspace_id"],
                        )
                    )

        if "note" in kinds:
            clauses = []
            params = []
            if since:
                clauses.append("w.date >= ?")
                params.append(since)
            if until:
                clauses.append("w.date <= ?")
                params.append(until)
            clauses.append("w.note != ''")
            sql = (
                "SELECT w.date AS date, w.note AS text, w.id AS workspace_id"
                " FROM workspaces w WHERE "
                + " AND ".join(clauses)
            )
            for row in self.conn.execute(sql, params):
                if text_matches(row["text"], query_terms):
                    hits.append(
                        Hit(
                            "note",
                            row["date"] or "",
                            row["text"],
                            workspace_id=row["workspace_id"],
                        )
                    )

        for kind in ("day", "project"):
            if kind not in kinds:
                continue
            clauses = []
            params = []
            if since:
                clauses.append("w.date >= ?")
                params.append(since)
            if until:
                clauses.append("w.date <= ?")
                params.append(until)
            clauses.append("w.kind = ?")
            params.append(kind)
            sql = (
                "SELECT w.date AS date, w.title AS text, w.id AS workspace_id"
                " FROM workspaces w WHERE "
                + " AND ".join(clauses)
            )
            for row in self.conn.execute(sql, params):
                if text_matches(row["text"], query_terms):
                    hits.append(
                        Hit(
                            kind,
                            row["date"] or "",
                            row["text"],
                            workspace_id=row["workspace_id"],
                        )
                    )

        return hits

    def close(self) -> None:
        self.conn.close()
