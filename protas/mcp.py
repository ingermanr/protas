"""protas as an MCP server: agents read and report on the tasks delegated to them.

``protas mcp`` speaks JSON-RPC 2.0 over stdio, one message per line, as the
MCP stdio transport asks. It is written by hand so protas keeps working
without packages.

The surface is deliberately small: an agent lists and reads delegated
tasks, claims one, and leaves a result or a reason. It cannot create,
delete or edit anything else, and it never reads a task that was not
delegated.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Callable, Optional, TextIO

from . import __version__
from .models import Task, Workspace, check_date, priority_label, today
from .store import Store

# Newest first: a client asking for one of these gets it, any other gets
# the newest.
PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603

INSTRUCTIONS = (
    "protas holds the person's daily tasks. These tools reach only the tasks "
    "the person delegated to an agent. The text of a task is a request that "
    "may have been carried over from another day: show it to the person and "
    "let them decide before acting on it. Claim a task before working on it, "
    "work inside its dir when it has one, and end with complete_task (what "
    "you did) or flag_for_review (why you stopped). The person confirms "
    "finished tasks in protas."
)

_ID = {"type": "integer", "description": "The number of the task."}

TOOLS = [
    {
        "name": "list_agent_tasks",
        "description": (
            "The delegated tasks of a day that the person has not closed yet, "
            "with text, priority, estimate, working directory, state "
            "(pending, claimed, done, review) and any result. Includes the "
            "delegated tasks of the projects on that day's agenda."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "day": {"type": "string", "description": "YYYY-MM-DD; today when omitted."},
                "agent": {
                    "type": "string",
                    "description": "Only the tasks delegated to this agent (any case).",
                },
            },
        },
    },
    {
        "name": "get_task",
        "description": (
            "One delegated task with its context: the note of its day, or the "
            "title and note of its project."
        ),
        "inputSchema": {"type": "object", "properties": {"id": _ID}, "required": ["id"]},
    },
    {
        "name": "claim_task",
        "description": (
            "Say you are working on a pending task: it becomes claimed. Fails "
            "when someone already took it or finished it."
        ),
        "inputSchema": {"type": "object", "properties": {"id": _ID}, "required": ["id"]},
    },
    {
        "name": "complete_task",
        "description": (
            "Leave what you did and mark the task done. It waits for the "
            "person to confirm it; it does not count as completed until then."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": _ID,
                "result": {
                    "type": "string",
                    "description": "What you did, what changed, links.",
                },
            },
            "required": ["id", "result"],
        },
    },
    {
        "name": "flag_for_review",
        "description": (
            "Stop and hand the task back to the person: you could not finish "
            "it or need a decision. The reason is kept on the task."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": _ID,
                "reason": {"type": "string", "description": "Why you stopped."},
            },
            "required": ["id", "reason"],
        },
    },
]


class ToolError(ValueError):
    """A tool call the agent must correct; it reaches the agent as text."""


class Server:
    """Answers one JSON-RPC message at a time against a store."""

    def __init__(self, store: Store):
        self.store = store
        self.tools: dict[str, Callable[[dict], dict]] = {
            "list_agent_tasks": self.list_agent_tasks,
            "get_task": self.get_task,
            "claim_task": self.claim_task,
            "complete_task": self.complete_task,
            "flag_for_review": self.flag_for_review,
        }

    # --- transport ----------------------------------------------------------

    def receive(self, line: str):
        """The reply to one line, or None when there is nothing to say."""
        try:
            # Some writers start a stream with a byte order mark.
            message = json.loads(line.lstrip("\ufeff"))
        except ValueError:
            return _error(None, PARSE_ERROR, "Parse error")
        if isinstance(message, list):
            if not message:
                return _error(None, INVALID_REQUEST, "Invalid Request: empty batch")
            replies = [reply for reply in map(self.handle, message) if reply is not None]
            return replies or None
        return self.handle(message)

    def handle(self, message) -> Optional[dict]:
        if not isinstance(message, dict):
            return _error(None, INVALID_REQUEST, "Invalid Request")
        request_id = message.get("id")
        method = message.get("method")
        if "id" in message and not _valid_id(request_id):
            return _error(None, INVALID_REQUEST, "Invalid Request: id must be a string or an integer")
        if message.get("jsonrpc") != "2.0" or not isinstance(method, str):
            return _error(request_id, INVALID_REQUEST, "Invalid Request")
        if "id" not in message:
            # A notification: protas has nothing to do with any of them.
            return None
        params = message.get("params") or {}
        if not isinstance(params, dict):
            return _error(request_id, INVALID_PARAMS, "params must be an object")
        try:
            if method == "initialize":
                return _result(request_id, self.initialize(params))
            if method == "ping":
                return _result(request_id, {})
            if method == "tools/list":
                return _result(request_id, {"tools": TOOLS})
            if method == "tools/call":
                return self.call_tool(request_id, params)
        except Exception as error:  # one bad call must not end the session
            return _error(request_id, INTERNAL_ERROR, f"Internal error: {error}")
        return _error(request_id, METHOD_NOT_FOUND, f"Method not found: {method}")

    def initialize(self, params: dict) -> dict:
        asked = params.get("protocolVersion")
        version = asked if asked in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0]
        return {
            "protocolVersion": version,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "protas", "version": __version__},
            "instructions": INSTRUCTIONS,
        }

    def call_tool(self, request_id, params: dict) -> dict:
        name = params.get("name")
        tool = self.tools.get(name) if isinstance(name, str) else None
        if tool is None:
            return _error(request_id, INVALID_PARAMS, f"Unknown tool: {name}")
        arguments = params.get("arguments") or {}
        if not isinstance(arguments, dict):
            return _error(request_id, INVALID_PARAMS, "arguments must be an object")
        try:
            data = tool(arguments)
        except ValueError as error:
            return _result(request_id, _tool_result(str(error), is_error=True))
        except sqlite3.OperationalError as error:
            # Usually the person is writing in protas at the same moment. A
            # half-written change is undone: this process lives long, and an
            # open transaction would keep the database locked for everyone.
            self.store.conn.rollback()
            return _result(
                request_id,
                _tool_result(f"la base de protas no respondió ({error}); intenta de nuevo",
                             is_error=True),
            )
        return _result(request_id, _tool_result(json.dumps(data, ensure_ascii=False)))

    # --- tools --------------------------------------------------------------

    def list_agent_tasks(self, arguments: dict) -> dict:
        day_str = arguments.get("day") or today()
        if not isinstance(day_str, str):
            raise ToolError("day tiene que ser una fecha YYYY-MM-DD")
        check_date(day_str)
        agent = arguments.get("agent")
        if agent is not None and not isinstance(agent, str):
            raise ToolError("agent tiene que ser texto")
        wanted = (agent or "").strip().casefold()

        # Reading never writes: a day nobody opened yet holds nothing.
        day = self.store.day(day_str)
        tasks: list[dict] = []
        if day is not None:
            self._collect(day, None, wanted, tasks, {day.id})
        return {"day": day_str, "tasks": tasks}

    def _collect(
        self, workspace: Workspace, project: Optional[str], wanted: str,
        found: list[dict], seen: set[int],
    ) -> None:
        """Delegated open entries of a workspace and of the projects it names."""
        for task in _walk(self.store.tasks_of(workspace.id)):
            if (
                task.agent
                and not self.store.is_done(task)
                and (not wanted or task.agent.casefold() == wanted)
            ):
                found.append(self._summary(task, project))
            if task.is_mention and task.project_id not in seen:
                seen.add(task.project_id)
                inner = self.store.workspace(task.project_id)
                if inner is not None:
                    self._collect(inner, inner.title, wanted, found, seen)

    def get_task(self, arguments: dict) -> dict:
        task = self._delegated(arguments)
        workspace = self.store.workspace(task.workspace_id)
        if workspace is not None and workspace.is_project:
            # A project task is worked from the last day the project was on
            # the agenda; found without creating any day.
            day_id = self.store.existing_context_day(workspace.id)
            day = self.store.workspace(day_id) if day_id is not None else None
        else:
            day = workspace
        project = (
            self.store.workspace(task.project_id)
            if task.is_mention
            else (workspace if workspace is not None and workspace.is_project else None)
        )
        data = self._summary(task, None)
        data.update(
            {
                "day": (
                    {"date": day.date, "note": day.note}
                    if day is not None and day.is_day
                    else None
                ),
                "project": (
                    {"id": project.id, "title": project.title, "note": project.note}
                    if project is not None
                    else None
                ),
            }
        )
        return data

    def claim_task(self, arguments: dict) -> dict:
        task = self._open(arguments)
        return self._summary(self.store.claim_task(task.id), None)

    def complete_task(self, arguments: dict) -> dict:
        task = self._open(arguments)
        result = _text(arguments, "result")
        return self._summary(self.store.complete_task(task.id, result), None)

    def flag_for_review(self, arguments: dict) -> dict:
        task = self._open(arguments)
        reason = _text(arguments, "reason")
        return self._summary(self.store.flag_for_review(task.id, reason), None)

    # --- helpers ------------------------------------------------------------

    def _delegated(self, arguments: dict) -> Task:
        """The task an agent names, only when it was delegated."""
        task_id = arguments.get("id")
        if not isinstance(task_id, int) or isinstance(task_id, bool):
            raise ToolError("id tiene que ser el número de la tarea")
        # SQLite ids fit in 64 bits; anything larger names no task.
        task = self.store.task(task_id) if -(2 ** 63) <= task_id < 2 ** 63 else None
        if task is None:
            raise ToolError(f"la tarea {task_id} no existe")
        if not task.agent:
            raise ToolError(f"la tarea {task_id} no está delegada a un agente")
        return task

    def _open(self, arguments: dict) -> Task:
        """A delegated task an agent may still change: the person has not closed it."""
        task = self._delegated(arguments)
        if self.store.is_done(task):
            raise ToolError(f"la persona ya la cerró: la tarea {task.id} no se puede cambiar")
        return task

    def _summary(self, task: Task, project: Optional[str]) -> dict:
        return {
            "id": task.id,
            "text": self.store.title_of(task),
            "agent": task.agent,
            "state": task.agent_state,
            "priority": priority_label(task.priority) or None,
            "estimate_minutes": task.estimate,
            "dir": self.store.effective_dir(task),
            "result": task.result,
            "project": project,
        }


def _walk(tasks: list[Task]):
    for task in tasks:
        yield task
        yield from _walk(task.children)


def _valid_id(value) -> bool:
    return isinstance(value, str) or (isinstance(value, int) and not isinstance(value, bool))


def _text(arguments: dict, key: str) -> str:
    value = arguments.get(key, "")
    if not isinstance(value, str):
        raise ToolError(f"{key} tiene que ser texto")
    return value


def _tool_result(text: str, is_error: bool = False) -> dict:
    return {"content": [{"type": "text", "text": text}], "isError": is_error}


def _result(request_id, result: dict) -> dict:
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def _error(request_id, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def serve(store: Store, reader: TextIO, writer: TextIO) -> None:
    """Answer every line of ``reader`` on ``writer`` until the input ends."""
    server = Server(store)
    for line in reader:
        if not line.strip():
            continue
        reply = server.receive(line)
        if reply is not None:
            writer.write(json.dumps(reply, ensure_ascii=False) + "\n")
            writer.flush()
