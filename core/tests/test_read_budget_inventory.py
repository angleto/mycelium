"""The inventory of the MCP tools, as a gate on the read budget (task
0fa73a5c, decision 29ca9055: every MCP read stays within the budget,
whatever the number of rows, and is read on without losing any).

Five checks of that task each found one more read, or one more kind of row,
that nobody had listed: a take's context, a digest, a list of comments, the
waits of a task, its handoffs, its checklist. So nothing here is a list of
what somebody remembered. The tools are the registered ones:

- every tool that only reads is in :data:`READS`, driven over a task and a
  conversation with hundreds of rows of every kind they can carry, or in
  :data:`OF_NO_TASK` with what it answers about instead. A tool registered
  and in neither fails, and so does one in either that is not registered;
- whichever of the two it is, a list in its answer goes on by a cursor where
  it is cut, or its type holds no list: read from the registration, not from
  the table;
- each driven read is walked to the end, every page measured on the wire as
  the gateway sends it, and what the pages carry is compared with what the
  tool answers before any budget, list by list and row by row, whatever the
  lists are called: one nobody thought of is compared as the others are;
- a walk that read no row fails, since it proves nothing;
- a call an answer names for the rest is one the scope of the read is enough
  for, or the answer says the scope that is missing beside it: read from the
  scope map for each call the source names, and from the answers;
- every tool that writes and whose answer holds a list names the read that
  has it whole, or is in :data:`WRITES_BOUNDED` with what bounds it;
- every call that a task's context names for what it left out is made, and
  carries it.
"""

from __future__ import annotations

import ast
import base64
import contextlib
import datetime as dt
import inspect
import json
import re
import textwrap
import time
import typing
import uuid
from collections.abc import Callable, Iterator
from decimal import Decimal
from typing import Any

import pytest
from mcp.types import ToolAnnotations
from pydantic import BaseModel
from sqlalchemy import String, cast, insert, select, text, update
from test_read_budget_every_string import (  # type: ignore[import-not-found]
    _sent_back_with,
    _tool,
)
from test_task_close_check import as_owner  # type: ignore[import-not-found]
from test_task_read_budget import (  # type: ignore[import-not-found]
    _agent,
    _call,
    _contract,
    _window_days,
)

from mycelium_core.db import tenant_session
from mycelium_core.errors import DomainError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.agent_run import AgentRunStatus
from mycelium_core.models.dispatch_request import DispatchStatus
from mycelium_core.models.task import Task
from mycelium_core.models.workflow import WorkflowState
from mycelium_core.operations.paging import encode_cursor
from mycelium_mcp import read_budget, row_pages, scope_gate
from mycelium_mcp.gateway import _wire, execute_tool
from mycelium_mcp.server import _PRINCIPAL, _PRINCIPAL_SCOPE, mcp
from mycelium_mcp.tool_scopes import (
    DYNAMIC_TOOL_SCOPES,
    required_keys,
    required_scope_for_call,
)
from mycelium_mcp.worker_arg import writes

LIMIT = read_budget.READ_BUDGET_BYTES + read_budget.ANSWER_ENVELOPE_BYTES
#: Rows of each kind: the shortest there is, a wait named by its task and
#: title, is past the budget well before.
ROWS = 300


# --------------------------------------------------------------------------
# The inventory
# --------------------------------------------------------------------------

#: Every read that answers a text of a task or of a conversation, or a list
#: belonging to one: the arguments it is driven with, names of the seed in
#: braces, and how many rows the walk must have read, by the key of the list,
#: so that a drive that reaches an empty list is not taken for a pass. One with
#: no number is reached and measured with what the seed gives it (one row of a
#: revision, the few rows a page of the day shows): its lists are cut by the
#: same seam, which the reads with a number are driven through.
READS: dict[str, tuple[dict[str, Any], dict[str, int]]] = {
    "get_task": ({"task_id": "{task}", "full_description": True}, {"tags": ROWS}),
    "get_task_revision": ({"task_id": "{task}", "revision_id": "{revision}"}, {}),
    "list_checklist": ({"task_id": "{task}"}, {"items": ROWS}),
    "list_task_participants": ({"task_id": "{task}"}, {"items": ROWS}),
    "list_task_relations": ({"task_id": "{task}"}, {"items": ROWS}),
    "list_task_revisions": ({"task_id": "{task}"}, {"items": ROWS}),
    "list_tasks": ({}, {"items": ROWS}),
    "task_check_log": ({}, {"items": ROWS}),
    "task_checks": ({"task_id": "{task}"}, {"items": ROWS}),
    "task_contract_get": ({"task_id": "{task}"}, {"assertions": 100}),
    "task_contract_history": ({"task_id": "{task}"}, {"revisions": ROWS, "commitments": ROWS}),
    "task_decisions": ({"task_id": "{task}"}, {"decisions": ROWS}),
    "task_escalations": ({"task_id": "{escalated}"}, {"escalations": ROWS}),
    "task_handoff_get": ({"task_id": "{task}"}, {"outside": 100}),
    "task_handoffs_list": ({"task_id": "{task}"}, {"items": ROWS}),
    "task_leases_list": ({"include_released": True}, {"items": ROWS}),
    "task_moves": ({}, {"items": ROWS}),
    "task_steps": ({"task_id": "{task}"}, {"items": ROWS}),
    "task_holds": ({"task_id": "{held}"}, {"items": ROWS}),
    "tasks_waiting_for_person": ({}, {"tasks": ROWS - 1}),
    "today": ({}, {}),
    "errands": ({"location": "ufficio"}, {"items": ROWS}),
    "what_can_i_do_now": (
        {"duration_minutes": 60},
        {"ranked": ROWS // 3, "over_window": ROWS // 3},
    ),
    "resolve_prefix": ({"prefix": "{prefix}"}, {}),
    "workers_list": ({"mine_only": False}, {"items": ROWS}),
    "sessions_list": ({}, {}),
    "whoami": ({}, {}),
    "task_workflow": ({"task_id": "{task}"}, {}),
    "work_digest": ({"start_from": "{from}", "start_to": "{to}"}, {"tasks": 2}),
    "list_dependencies": ({"task_id": "{task}"}, {"items": ROWS}),
    "list_ended_dependencies": ({"task_id": "{task}"}, {"items": ROWS}),
    "graph": ({}, {}),
    "get_schedule": ({"task_id": "{task}"}, {}),
    "list_schedule": ({}, {"items": ROWS}),
    "prioritize_within_budget": (
        {"budget_id": "{budget}"},
        {"selected": ROWS // 2, "excluded": ROWS // 2},
    ),
    # Its runs by an agent, and the requests to start one.
    "agent_runs_list": ({"task_id": "{task}"}, {"items": ROWS}),
    "agent_run_get": ({"run_id": "{run}"}, {}),
    "dispatch_requests_list": ({}, {"items": ROWS}),
    "list_attachments": ({"task_id": "{task}"}, {"items": ROWS}),
    "list_connections": ({"this_kind": "task", "this_id": "{task}"}, {}),
    "list_written_backlinks": (
        {"target_kind": "task", "target_id": "{task}"},
        {"backlinks": ROWS},
    ),
    "list_note_task_links": ({"task_id": "{task}"}, {"items": ROWS}),
    # Its comments.
    "list_comments": ({"task_id": "{task}"}, {"items": ROWS}),
    "list_trashed_comments": ({"task_id": "{task}"}, {"items": ROWS}),
    "list_annotations": (
        {"doc_kind": "task_description", "doc_id": "{task}"},
        {"items": ROWS},
    ),
    "list_assigned_annotations": ({}, {"items": ROWS}),
    "get_comment": ({"comment_id": "{comment}"}, {}),
    "list_comment_revisions": ({"comment_id": "{comment}"}, {"items": ROWS}),
    "get_comment_revision": (
        {"comment_id": "{comment}", "revision_id": "{comment_revision}"},
        {},
    ),
    # Its time.
    "list_time_entries": ({"task_id": "{task}"}, {"items": ROWS}),
    "get_time_entry": ({"entry_id": "{entry}"}, {}),
    "list_running_timers": ({}, {"items": ROWS}),
    "time_report": ({}, {}),
    "time_report_by_task": ({}, {}),
    # The conversation, its turns, and the notes a task's work is written in.
    "list_turns": ({"note_id": "{note}"}, {"items": ROWS}),
    "get_note": ({"note_id": "{work_note}"}, {"parts": ROWS}),
    "list_note_parts": ({"note_id": "{work_note}"}, {"items": ROWS}),
    "get_note_part": ({"part_id": "{part}"}, {}),
    "list_notes": ({}, {"items": ROWS}),
    "note_history": ({"note_id": "{work_note}"}, {}),
    "list_note_revisions": ({"note_id": "{work_note}"}, {"items": ROWS}),
    "get_note_revision": ({"note_id": "{work_note}", "revision_id": "{note_revision}"}, {}),
    "list_trashed_note_parts": ({"note_id": "{work_note}"}, {"items": ROWS}),
    "list_note_links": ({"note_id": "{work_note}"}, {"outgoing": ROWS}),
    # Finding any of them.
    "search": ({"query": "breve"}, {}),
    "memory_recall": ({"query": "breve"}, {}),
    "graph_focus_context": ({"seed": "{work_note}"}, {}),
    "graph_walk": ({"seed": "{work_note}"}, {}),
    "list_events": ({}, {}),
}

#: Every other read, by what it answers about. None carries a text or a list
#: of a task or a conversation; each is cut and read on by the same seam all
#: the same, which is asserted of every tool and does not rest on this table.
OF_NO_TASK: dict[str, tuple[str, ...]] = {
    "a count, a state or a policy, with no row": (
        "ping",
        "count_tasks",
        "count_annotations",
        "memory_migration_status",
        "memory_status",
        "billing_autonomous_budget",
        "billing_balance",
        "billing_model_configuration",
        "report_availability",
        "budget_consumption",
        "garden_delegation_policy",
        "garden_delegation_stats",
        "garden_health",
        "garden_learning_telemetry",
        "garden_link_proposer_precision",
        "garden_review_accept_ratio",
        "check_escape_rates",
    ),
    "a request to the person, and what its act answered": ("decision_status",),
    "the text a cursor names, one window of it": ("read_text",),
    "the documentation": ("help",),
    "a recipe to move bytes outside the answer": (
        "get_note_part_body_capability",
        "get_text_block_capability",
    ),
    "the catalogue of a workspace": (
        "get_tag",
        "list_clients",
        "list_projects",
        "list_tags",
        "list_calendars",
        "list_holidays",
        "list_workflows",
        "workflow_states",
        "workflow_transitions",
        "memory_channels_list",
        "executors_list",
        "list_rate_cards",
        "list_budgets",
    ),
    "money": (
        "list_usage",
        "get_invoice",
        "get_invoice_xml",
        "list_invoice_lines",
        "list_invoices",
        "list_issuer_profiles",
    ),
    "email": ("email_thread", "list_email_accounts", "list_email_drafts", "list_email_messages"),
    "the machines of agents and the orders and stops sent to them, by id and state": (
        "agent_machines_list",
        "agent_orders_list",
        "agent_stops_list",
    ),
    "memories and the entities read from notes": (
        "memory_search",
        "memory_get_blob",
        "memory_history",
        "memory_exposures",
        "kg_entities",
        "kg_neighbors",
        "kg_review_pending",
    ),
    "the tending of the notes of a workspace, no task's": (
        "garden_classify",
        "garden_clusters",
        "garden_delegated_decisions",
        "garden_health_events",
        "garden_health_timeseries",
        "garden_proposals",
        "garden_review_for_source",
        "garden_review_pending",
        "garden_review_read",
        "garden_review_read_source",
        "garden_review_rejected",
        "list_distillation_candidates",
        "list_link_proposals",
        "suggest_note_links",
    ),
    "what a person reported about the product": ("my_reports",),
    "the releases of a person's methods, no task's": (
        "agent_setup",
        "methods_active",
        "methods_budget_get",
        "methods_diff",
        "methods_releases_list",
        "methods_source_get",
        "notes_export_capability",
    ),
}

#: The tools that write, answer a list and name no read for it, by what
#: bounds the list: none grows with the rows of a task.
WRITES_BOUNDED: dict[str, tuple[str, ...]] = {
    "one row it wrote, with the options or tags of that row": (
        "add_annotation",
        "propose_suggestion",
        "add_time_entry",
        "start_timer",
        "stop_timer",
        "create_email_account",
        "executor_create",
        "memory_consolidate",
        "memory_write",
        "worker_open",
        "notify_self",
        "note_restore_source",
        "garden_review_check",
    ),
    "a lease, which of its lists carries only what a take adds": (
        "task_lease_preempt",
        "task_lease_release",
        "task_lease_renew",
    ),
    "what the call itself was given": (
        "add_invoice_line",
        "set_invoice_line_altri_dati",
        "update_invoice",
        "update_invoice_line",
        "kg_extract",
        "decision_revise",
    ),
    "a report about the product and its replies": (
        "report_answer",
        "report_problem",
        "report_read",
        "report_reply",
        "report_withdraw_question",
        "task_report",
    ),
    "the task it made and why the queue keeps it, one of five reasons": (
        "derive_task_from_note",
        "promote_note_to_task",
    ),
    "no list: an id, a version or a recipe read as one by the source": (
        "add_comment_instructions",
        "propose_suggestion_instructions",
        "upload_attachment_instructions",
        "email_to_note",
        "set_email_default_tags",
        "executor_update",
        "update_task",
    ),
}


def _tools(*, writing: bool) -> dict[str, Any]:
    return {
        t.name: t
        for t in mcp._tool_manager.list_tools()
        if writes(t.name, t.annotations) is writing and not t.name.startswith("zz_")
    }


def _bare(fn: Any) -> Any:
    """The function of a tool as it was written: no cursor, no budget."""
    while hasattr(fn, "__wrapped__"):
        fn = fn.__wrapped__
    return fn


def _once(table: dict[str, tuple[str, ...]]) -> set[str]:
    names = [n for group in table.values() for n in group]
    twice = sorted(n for n in set(names) if names.count(n) > 1)
    assert not twice, twice
    return set(names)


def test_every_read_is_in_the_inventory() -> None:
    """A read registered and not classified, or classified and gone, fails."""
    registered = set(_tools(writing=False))
    other = _once(OF_NO_TASK)
    assert not (other & set(READS)), sorted(other & set(READS))
    listed = other | set(READS)
    assert registered == listed, {
        "in no table": sorted(registered - listed),
        "not registered": sorted(listed - registered),
    }


def test_a_read_about_no_task_takes_no_task() -> None:
    """The reason a read is not driven for is checked where the registration
    can: one asked for a task, a turn or a comment by id is about it. A count
    may take one as a filter. The first draft of the table had
    ``agent_runs_list`` among the machines, with its ``task_id``."""
    tools = _tools(writing=False)
    about = {"task_id", "turn_id", "comment_id", "entry_id"}
    wrong = {
        (reason, name): sorted(about & set(tools[name].parameters["properties"]))
        for reason, names in OF_NO_TASK.items()
        for name in names
        if about & set(tools[name].parameters["properties"])
    }
    assert not wrong, wrong


def test_a_list_of_any_read_goes_on_by_a_cursor() -> None:
    """Whatever the table says of it: a tool that only reads offers a
    ``cursor`` (its own, or the one its cut lists go on by), or its answer's
    type holds no list.

    On 22702991 (its ``core/src`` and ``mcp/src``) 116 of 135 reads took no
    cursor, so a list of theirs could be sent whole or lose rows, nothing
    else."""
    tools = _tools(writing=False)
    without = {n for n, t in tools.items() if "cursor" not in t.parameters["properties"]}
    for name in without:
        fn = _bare(tools[name].fn)
        answer = getattr(fn, "__answer__", None)
        if answer is None:
            answer = inspect.signature(fn, eval_str=True).return_annotation
        assert not row_pages._holds_a_list(answer), name
    assert without < set(tools), "no read takes a cursor"


def _maps(tp: Any, seen: frozenset[Any] = frozenset()) -> bool:
    """Whether an answer of type ``tp`` holds an object whose keys are ids or
    numbers: rows with nothing to cut and nowhere to go on from."""
    if typing.get_origin(tp) is dict and typing.get_args(tp)[0] in (uuid.UUID, int):
        return True
    if isinstance(tp, type) and issubclass(tp, BaseModel) and tp not in seen:
        return any(_maps(f.annotation, seen | {tp}) for f in tp.model_fields.values())
    return any(_maps(a, seen) for a in typing.get_args(tp))


def test_no_read_answers_its_rows_as_the_keys_of_an_object() -> None:
    """On 22702991 (its ``mcp/src``) ``garden_clusters`` did, 45 bytes a
    node: 1,000 notes and tasks were 45,000 bytes, with no way to a part."""
    tools = _tools(writing=False)
    answers = {n: getattr(_bare(t.fn), "__answer__", None) for n, t in tools.items()}
    assert not [n for n, a in answers.items() if _maps(a)]
    assert _maps(dict[uuid.UUID, int]), "the check sees one"


#: The objects with words for keys in the answers of the operations, by what
#: ends the keys. A hand-written tool declares no type for its answer: of
#: those the walk below measures the widest object.
NAMED_KEYS = {
    "ActOut.terms": "the arguments of one act",
    "ContractRevisionOut.sections": "the sections of a contract, a closed set",
    "EscalationOut.detail": "what the server measured of one escalation",
    "GardenHealthOut.metrics": "the metrics of the garden, a closed set",
    "GardenHealthSnapshotOut.metrics": "the metrics of the garden, a closed set",
    "GardenProposalItem.evidence": "why one link is proposed",
    "NoteHistoryEventOut.changes": "the fields of a note one change touched",
}


def _worded(tp: Any, at: str = "", seen: frozenset[Any] = frozenset()) -> set[str]:
    """Where an answer of type ``tp`` holds an object with words for keys."""
    out = {at} if typing.get_origin(tp) is dict else set()
    if isinstance(tp, type) and issubclass(tp, BaseModel) and tp not in seen:
        for name, field in tp.model_fields.items():
            out |= _worded(field.annotation, f"{tp.__name__}.{name}", seen | {tp})
    for a in typing.get_args(tp):
        out |= _worded(a, at, seen)
    return out


def test_an_object_with_words_for_keys_is_declared_with_what_ends_them() -> None:
    found = set()
    for writing in (False, True):
        for tool in _tools(writing=writing).values():
            found |= _worded(getattr(_bare(tool.fn), "__answer__", None))
    # The answer of a proposal, which is one row.
    assert found - {""} == set(NAMED_KEYS), found ^ set(NAMED_KEYS)


#: The reads of the inventory that end their list at ``limit`` and take no
#: cursor of their own, by what the count is: the best of a ranking, which
#: has no next page but a wider question.
RANKED = {
    "search": "the best matches of a query",
    "memory_recall": "the memories nearest to a query",
    "resolve_prefix": "the ids a prefix may stand for, to pick one",
    "sessions_list": "the sessions on screen, 200 of them live, who needs the person first",
    "list_events": "the audit log of the workspace, newest first",
}


def test_a_list_ended_by_a_count_has_a_next_page() -> None:
    """A read that stops at ``limit`` rows and answers them alone says
    nothing of the others: on 22702991 (its ``mcp/src``) the revisions of a
    task, a comment and a note stopped at 50 of 300, its time entries at 100
    and the workers at 50, with no word of the rest and, for a comment, no
    way to it."""
    counted = {
        name
        for name, tool in _tools(writing=False).items()
        if name in READS
        and "limit" in tool.parameters["properties"]
        and getattr(tool.fn, "__rows_cursor__", None) != "own"
    }
    assert counted == set(RANKED), counted ^ set(RANKED)


def test_a_paged_list_is_not_typed_as_a_bare_one() -> None:
    """A transport that checks an answer against its type refuses the
    envelope of a tool annotated to answer a list alone."""
    bare = [
        name
        for name, tool in _tools(writing=False).items()
        if getattr(inspect.signature(tool.fn, eval_str=True).return_annotation, "__origin__", None)
        is list
    ]
    assert not bare, bare


def _builds_a_list(fn: Any, seen: dict[Any, bool]) -> bool:
    """Whether a hand-written tool's source answers a list: a display, a
    comprehension or a dumped model in what it returns, or in what a helper
    of this package that it returns through does."""
    if fn in seen:
        return seen[fn]
    seen[fn] = False
    module = inspect.getmodule(fn)
    tree = ast.parse(textwrap.dedent(inspect.getsource(fn)))
    given: dict[str, list[ast.expr]] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                name = target.value if isinstance(target, ast.Subscript) else target
                if isinstance(name, ast.Name):
                    given.setdefault(name.id, []).append(node.value)
    todo = [n.value for n in ast.walk(tree) if isinstance(n, ast.Return) and n.value is not None]
    while todo:
        for node in ast.walk(todo.pop()):
            if isinstance(node, ast.List | ast.ListComp) or (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id in {"list", "sorted", "tuple"}
            ):
                seen[fn] = True
            elif isinstance(node, ast.Name):
                todo += given.pop(node.id, [])
                helper = getattr(module, node.id, None)
                if (
                    inspect.isfunction(helper)
                    and helper.__module__.startswith("mycelium_mcp")
                    and _builds_a_list(_bare(helper), seen)
                ):
                    seen[fn] = True
            elif isinstance(node, ast.Attribute) and node.attr == "model_dump":
                seen[fn] = True
    return seen[fn]


def _by_call() -> dict[str, Any]:
    return {"rows": list(range(3))}


def _by_name() -> dict[str, Any]:
    rows = sorted({"b", "a"})
    return {"rows": rows}


def test_a_list_made_by_a_call_is_seen_in_the_source() -> None:
    """On 98b81856 only a display and a comprehension were."""
    assert _builds_a_list(_by_call, {}) and _builds_a_list(_by_name, {})
    assert not _builds_a_list(_text, {})


def test_a_write_that_answers_a_list_names_the_read_that_has_it() -> None:
    """A tool that writes is not run again to go on, so a list it has to cut
    names a read. Which of them answer a list is read from the operation's
    type, or from the source of a hand-written one."""
    seen: dict[Any, bool] = {}
    lists, named = set(), set()
    for name, tool in _tools(writing=True).items():
        fn = _bare(tool.fn)
        answer = getattr(fn, "__answer__", None)
        if _builds_a_list(fn, seen) if answer is None else row_pages._holds_a_list(answer):
            lists.add(name)
        if hasattr(tool.fn, "__read_by__"):
            named.add(name)
        returns = inspect.signature(fn, eval_str=True).return_annotation
        assert getattr(returns, "__origin__", None) is not list, (
            f"{name}: a bare list has no room to say it was cut"
        )
    bounded = _once(WRITES_BOUNDED)
    assert {"task_pull", "worker_close", "task_handoff_write"} <= named & lists
    assert not (bounded & named), sorted(bounded & named)
    assert lists - named == bounded, {
        "in no table": sorted(lists - named - bounded),
        "answers no list": sorted(bounded - lists),
    }


# --------------------------------------------------------------------------
# A task and a conversation with many rows of every kind
# --------------------------------------------------------------------------


def _text(i: int, cap: int = 2_000, word: str = "n") -> str:
    """The text of row ``i``: short, long or multi-byte in turn, with the
    characters JSON escapes, told apart by its first word."""
    body = ("breve", 'riga "lunga"\n' * 60, "漢字 \U0001f344 così " * 40)[i % 3]
    return f"{word}{i} {body}"[:cap].rstrip()


def _line(i: int) -> str:
    return _text(i, 900).replace("\n", " ")


class _Seed:
    """The rows, each kind written once through the tool that writes it and
    copied from there: 300 of each through the gateway would take minutes."""

    def __init__(self) -> None:
        self.user, self.org, _token = _PRINCIPAL.get()
        self.tables = Task.metadata.tables
        self.ids: dict[str, str] = {}

    def session(self) -> Any:
        return tenant_session(str(self.org), str(self.user), actor_kind="human_api")

    async def rows(self, table: str, **where: Any) -> list[dict[str, Any]]:
        t = self.tables[table]
        query = select(t)
        for key, value in where.items():
            query = query.where(
                cast(t.c[key], String).startswith(value)
                if isinstance(value, str)
                else t.c[key] == value
            )
        async with self.session() as s:
            found = (await s.execute(query)).mappings().all()
        out = [
            {c.name: r[c.name] for c in t.columns if c.computed is None and c.identity is None}
            for r in found
        ]
        assert out, (table, where)
        return out

    async def add(
        self,
        table: str,
        rows: list[dict[str, Any]],
        *,
        tags: tuple[str, str, list[dict[str, Any]]] | None = None,
    ) -> list[Any]:
        """``rows`` in ``table``, each with the tags it must have when the
        transaction ends: their table, the column that names the row, and
        the tag rows of the one they are copied from."""
        async with self.session() as s:
            # The columns the database writes itself are not the caller's.
            mine = set(
                await s.scalars(
                    text(
                        "SELECT attname FROM pg_attribute WHERE attrelid = to_regclass(:t)"
                        " AND attnum > 0 AND NOT attisdropped"
                        " AND has_column_privilege(attrelid, attnum, 'INSERT')"
                    ),
                    {"t": table},
                )
            )
            await s.execute(
                insert(self.tables[table]), [{k: r[k] for k in r if k in mine} for r in rows]
            )
            if tags is not None:
                junction, column, like = tags
                await s.execute(
                    insert(self.tables[junction]),
                    [{**t, column: r["id"]} for r in rows for t in like],
                )
        return [r.get("id") for r in rows]

    async def copy(
        self,
        table: str,
        one: dict[str, Any],
        vary: Callable[[int], dict[str, Any]],
        n: int = ROWS,
        *,
        tags: tuple[str, str, list[dict[str, Any]]] | None = None,
    ) -> list[Any]:
        """``n`` more rows like ``one``, each with an id of its own and what
        ``vary`` says of it."""
        rows = [
            {**one, **({"id": uuid.uuid4()} if "id" in one else {}), **vary(i)} for i in range(n)
        ]
        return await self.add(table, rows, tags=tags)


def _shortest(revisions: list[dict[str, Any]]) -> dict[str, Any]:
    """The one to copy: 300 of the revision that has every tag or part of
    its document are a walk of 3,000 pages, which ends, minutes later."""
    return min(revisions, key=lambda r: len(json.dumps(r["snapshot"], default=str)))


async def _seeded() -> _Seed:
    seed = _Seed()
    now = dt.datetime.now(dt.UTC)
    # A round written, sent back and taken again: a handoff, a check, moves,
    # leases, a contract, comments, each through its own tool.
    attack = {
        "kind": "perturbation",
        "command": "run",
        "expected_exit": 1,
        "exit_code": 0,
        "note": _text(2, word="attacco"),
    }
    made, _taken = await _sent_back_with([_text(0)], attacks=[attack] * 20)
    (task,) = await seed.rows("tasks", id=made)
    tid = task["id"]
    ids = seed.ids
    ids |= {"task": str(tid), "prefix": str(tid)[:8], **_dates()}

    tags = await seed.rows("task_tags", task_id=tid)
    budget = await _tool(
        "create_budget",
        {
            "name": "spesa",
            "period_kind": "year",
            "period_start": "2026-01-01",
            "period_end": "2026-12-31",
            "amount": ROWS // 2,
        },
    )
    ids["budget"] = budget["id"]
    costs = {"budget_id": uuid.UUID(budget["id"]), "monetary_cost": Decimal(1)}
    others = await seed.copy(
        "tasks",
        task,
        lambda i: {
            "title": _text(i, 290),
            "location": "ufficio",
            "estimate_effort_h": Decimal(1 + 2 * (i % 2)) / 2,
            **costs,
        },
        tags=("task_tags", "task_id", tags),
    )
    tag = await _tool("create_tag", {"name": "etichetta", "kind": "generic"})
    (one,) = await seed.rows("tags", id=tag["id"])
    extra = await seed.copy("tags", one, lambda i: {"name": _text(i, 110)})
    await seed.add("task_tags", [{**tags[0], "tag_id": e} for e in extra])

    # Its runs and the requests to start one: a run is started by a model.
    mine = {"org_id": seed.org, "task_id": tid, "version": 1}
    runs = await seed.copy(
        "agent_runs",
        {"id": None, **mine, "status": AgentRunStatus.failed},
        lambda i: {"error": _text(i, 480)},
    )
    ids["run"] = str(runs[0])
    await seed.copy(
        "dispatch_requests",
        {"id": None, **mine, "status": DispatchStatus.denied, "projected_credit_cost": Decimal(1)},
        lambda i: {
            "requested_at": now + dt.timedelta(seconds=i),
            "reason": _text(i, 190),
            "agent_run_id": runs[i],
        },
    )

    # Its waits, the ones ended, and its relations.
    first = str(others[0])
    await _call(
        "add_dependency", predecessor_id=str(tid), successor_id=first, type="SS", reason="r"
    )
    (gone,) = await seed.rows("task_dependencies", predecessor_id=tid)
    await _call("remove_dependency", dependency_id=str(gone["id"]))
    (ended,) = await seed.rows("removed_dependencies", predecessor_id=tid)
    await seed.copy(
        "removed_dependencies",
        ended,
        lambda i: {"successor_id": others[i], "reason": _text(i, 490)},
    )
    await _call(
        "add_dependency", predecessor_id=first, successor_id=str(tid), type="FS", reason="r"
    )
    (wait,) = await seed.rows("task_dependencies", successor_id=tid)
    await seed.copy(
        "task_dependencies",
        wait,
        lambda i: {"predecessor_id": others[i + 1], "reason": _text(i, 490)},
        ROWS - 1,
    )
    # The task above has started, and nothing holds it any more: one that has not.
    held_back = await _call("create_task", title="trattenuto")
    (waiting,) = await seed.rows("tasks", id=held_back["id"])
    ids["held"] = str(waiting["id"])
    await seed.copy(
        "task_dependencies",
        wait,
        lambda i: {
            "successor_id": waiting["id"],
            "predecessor_id": others[i],
            "reason": _text(i, 490),
        },
    )
    await _call("add_task_relation", task_id=str(tid), other_id=first)
    pair = (await seed.rows("task_relations"))[0]
    pairs = [sorted((tid, o)) for o in others[1:]]
    await seed.copy(
        "task_relations",
        pair,
        lambda i: {"task_a_id": pairs[i][0], "task_b_id": pairs[i][1]},
        ROWS - 1,
    )

    # What it says of itself: items, steps, comments, revisions.
    await _call("add_checklist_item", task_id=str(tid), text="voce")
    (item,) = await seed.rows("task_checklist_items", task_id=tid)
    await seed.copy(
        "task_checklist_items",
        item,
        lambda i: {"text": _text(i, word="voce"), "position": i + 1},
    )
    await seed.add(
        "api_idempotency",
        [
            {
                "id": uuid.uuid4(),
                "org_id": seed.org,
                "actor_id": seed.user,
                "endpoint": "add_comment",
                "idempotency_key": f"task:{tid}:round:{task['check_round']}:step:s{i}:call:0",
                "task_id": tid,
                "check_round": task["check_round"],
                "request_hash": b"x" * 32,
                "response_snapshot": {"ok": True} if i % 2 else None,
            }
            for i in range(ROWS)
        ],
    )
    comment = (await seed.rows("comments", task_id=tid))[0]
    ids["comment"] = str(comment["id"])
    await seed.copy("comments", comment, lambda i: {"body": _text(i)})
    await seed.copy("comments", comment, lambda i: {"body": _text(i), "deleted_at": now})
    await _call("update_comment", comment_id=ids["comment"], body="altra", expected_version=1)
    asked = {k: v for k, v in comment.items() if k != "assigned_to_identity_id"}
    me = next(r for r in await seed.rows("identities") if r["user_id"] == seed.user)
    await seed.copy(
        "comments",
        asked,
        lambda i: {
            "doc_kind": "task_description",
            "task_id": others[0],
            "body": _text(i),
            "assigned_to_identity_id": me["id"],
        },
    )
    await _call(
        "update_task",
        task_id=str(tid),
        description='riga "lunga" 漢字\n' * 9_000,
        expected_version=(await seed.rows("tasks", id=tid))[0]["version"],
    )
    for key, entity in (("revision", tid), ("comment_revision", comment["id"])):
        revision = _shortest(await seed.rows("entity_revision", entity_id=entity))
        ids[key] = str(revision["id"])
        await seed.copy(
            "entity_revision",
            {**revision, "sealed_at": now},
            lambda i: {"version_from": 100 + i, "version_to": 101 + i},
        )

    await _call(
        "task_handoff_write",
        task_id=str(tid),
        done=[{"what": _line(i)} for i in range(200)],
        remaining="漢字\n" * 5_000,
        decided="breve",
        doubts="nessuno",
        outside=[{"what": _line(i), "state": _line(i), "command": "true"} for i in range(100)],
        memory_ids=[],
    )

    # What its work left: checks, moves, leases, contracts, decisions, time.
    check = (await seed.rows("task_verifications", task_id=tid))[0]
    paths = [f"core/src/{'x' * 60}/{i}.py" for i in range(1_000)]
    # One check with many of everything, the others as checks are: 300 with 20
    # attacks each are 5 MB, which measures the machine.
    await seed.copy(
        "task_verifications",
        check,
        lambda i: {
            "changed_paths": paths if i == 0 else paths[:3],
            "attacks": check["attacks"][: 20 if i == 0 else 1],
        },
    )
    move = (await seed.rows("task_moves", task_id=tid))[0]
    await seed.copy("task_moves", move, lambda i: {})
    # A lease is born held, and one task has one: a session that holds many.
    ids["holder"] = (await _call("worker_open", label="holder"))["worker_id"]
    (holder,) = await seed.rows("agent_workers", id=ids["holder"])
    await seed.copy("agent_workers", holder, lambda i: {"label": _text(i, 100)})
    held = next(r for r in await seed.rows("task_leases", task_id=tid) if not r["released_at"])
    await seed.copy(
        "task_leases", held, lambda i: {"task_id": others[i], "holder_worker_id": holder["id"]}
    )
    contract = (await seed.rows("task_contract_revisions", task_id=tid))[-1]
    assertion = {**contract["assertions"][0]}
    many = [
        {**assertion, "number": n + 1, "statement": _text(n), "command": "x" * 1_900}
        for n in range(100)
    ]
    await seed.copy(
        "task_contract_revisions",
        contract,
        lambda i: {
            "revision": 100 + i,
            "assertions": many if i == ROWS - 1 else contract["assertions"],
            "sections": {"goal": _text(i), "scope": "漢字\n" * 9_000 if i == ROWS - 1 else "breve"},
        },
    )
    deal = (await seed.rows("task_commitments", task_id=tid))[0]
    await seed.copy(
        "task_commitments", {**deal, "verification_id": None}, lambda i: {"check_round": 100 + i}
    )
    await _decided(seed, tid)
    entry = await _call(
        "add_time_entry",
        task_id=str(tid),
        started_at="2026-12-21T08:00:00+00:00",
        duration_seconds=60,
        memo="breve",
    )
    ids["entry"] = entry["id"]
    (spent,) = await seed.rows("time_entries", id=entry["id"])
    day = dt.timedelta(days=1)
    await seed.copy(
        "time_entries",
        spent,
        lambda i: {
            "started_at": spent["started_at"] - (i + 1) * day,
            "ended_at": spent["ended_at"] - (i + 1) * day,
            "memo": _text(i),
        },
    )
    # An agent's timer is its worker's; the ones a person reads are theirs.
    timer = await _call("start_timer", task_id=str(tid))
    (running,) = await seed.rows("time_entries", id=timer["id"])
    await seed.copy(
        "time_entries",
        running,
        lambda i: {"task_id": others[i], "worker_id": None, "parallel": True},
    )
    await _people(seed, tid)
    await seed.add(
        "attachments",
        [
            {
                "id": uuid.uuid4(),
                "org_id": seed.org,
                "task_id": tid,
                "filename": f"{i} {'漢字' * 40}.txt",
                "mime_type": "text/plain",
                "size_bytes": 1,
                "data": b"x",
                "uploaded_by": seed.user,
            }
            for i in range(ROWS)
        ],
    )
    await _notes(seed, tid, others)
    await _around(seed, tid, others)
    return seed


async def _around(seed: _Seed, tid: uuid.UUID, others: list[Any]) -> None:
    """What the reads beside the task's own answer of it: its escalations and
    the tasks that wait for a person, the schedule, the audit log, and who
    wrote its name. Until the independent check of 98b81856 none was written,
    and seven of the reads were walked over no row."""
    now = dt.datetime.now(dt.UTC)
    returned = others[1]
    seed.ids["escalated"] = str(returned)
    # Short: a long question is ``test_read_budget_every_string``'s, and 300
    # of its 100 kB measure the machine.
    request = {
        "context": _text(1),
        "question": "quale",
        "options": [{"label": w, "consequence": _text(1, 200)} for w in ("una", "due")],
        "recommended": "una",
        "recommendation": "breve",
    }
    await _call("escalate_task", task_id=str(returned), reason="spec", request=request)
    (open_,) = await seed.rows("task_escalations", task_id=returned)
    (asked,) = await seed.rows("decision_requests", escalation_id=open_["id"])
    # The application's role resolves one and never writes one resolved, and
    # raises one with its request in one go: written here as the owner.
    many = [{**open_, "id": uuid.uuid4(), "resolved_at": now} for _ in range(ROWS)] + [
        {**open_, "id": uuid.uuid4(), "task_id": t} for t in others[2:]
    ]
    as_owner(insert(seed.tables["task_escalations"]).values(many))
    as_owner(
        insert(seed.tables["decision_requests"]).values(
            [{**asked, "id": uuid.uuid4(), "escalation_id": e["id"]} for e in many]
        )
    )
    day = dt.timedelta(days=1)
    await seed.add(
        "schedule",
        [
            {
                "org_id": seed.org,
                "task_id": t,
                "es": now + i * day,
                "ef": now + (i + 1) * day,
                "scheduled_start": now + i * day,
                "scheduled_end": now + (i + 1) * day,
            }
            for i, t in enumerate([tid, *others])
        ],
    )
    await seed.add(
        "event_outbox",
        [
            {
                "id": uuid.uuid4(),
                "org_id": seed.org,
                "actor_id": seed.user,
                "actor_kind": "agent",
                "kind": "read",
                "node_kind": "task",
                "node_id": tid,
                "payload": {"what": _text(i)},
                "ts": now + dt.timedelta(seconds=i),
            }
            for i in range(ROWS)
        ],
    )
    sources = await seed.add(
        "body_reference_source",
        [
            {"id": uuid.uuid4(), "org_id": seed.org, "task_id": t, "body_sha256": "0" * 64}
            for t in others
        ],
    )
    await seed.add(
        "body_reference",
        [
            {
                "id": uuid.uuid4(),
                "org_id": seed.org,
                "source_id": source,
                "syntax": "at",
                "token": str(tid)[:8],
                "ordinal": 0,
                "target_kind": "task",
                "target_id": tid,
                "status": "resolved",
                "quote_exact": f"@{str(tid)[:8]}",
                "quote_prefix": _text(i, 200),
            }
            for i, source in enumerate(sources)
        ],
    )


def _dates() -> dict[str, str]:
    window = _window_days()
    return {"from": window["start_from"], "to": window["start_to"]}


async def _decided(seed: _Seed, tid: uuid.UUID) -> None:
    """Decisions of a person about the task, each about it alone."""
    from mycelium_core.models.person_decision import DecisionKind
    from mycelium_core.services import person_decisions as decisions_svc

    async with seed.session() as s:
        for i in range(ROWS):
            await decisions_svc.decide(
                s,
                org_id=seed.org,
                actor_id=seed.user,
                kind=DecisionKind.wontfix,
                task_ids=[tid],
                reason=_text(i),
            )


def _no_longer_decided(seed: _Seed) -> None:
    """The person has taken their decisions back: nobody is told of them."""
    decisions = seed.tables["person_decisions"]
    as_owner(
        update(decisions)
        .where(decisions.c.org_id == seed.org)
        .values(revoked_at=dt.datetime.now(dt.UTC))
    )


async def _people(seed: _Seed, tid: uuid.UUID) -> None:
    """Participants of the task: identities of the workspace."""
    from mycelium_core.models.identity import IdentityKind

    me = next(r for r in await seed.rows("identities") if r["kind"] == IdentityKind.user)
    who = await _guests(seed, me)
    await seed.add(
        "task_participants",
        [
            {
                "task_id": tid,
                "identity_id": w,
                "start_at": dt.datetime(2027, 1, 1, tzinfo=dt.UTC),
                "duration_minutes": 30,
                "org_id": seed.org,
            }
            for w in who
        ],
    )


async def _guests(seed: _Seed, me: dict[str, Any]) -> list[Any]:
    from mycelium_core.db import admin_session

    users = seed.tables["users"]
    async with admin_session() as s:
        one = dict((await s.execute(select(users).where(users.c.id == seed.user))).mappings().one())
        rows = [
            {
                **one,
                "id": uuid.uuid4(),
                "email": f"{uuid.uuid4().hex}@example.test",
                "handle": f"h{uuid.uuid4().hex[:20]}",
                "display_name": _text(i, 100),
            }
            for i in range(ROWS)
        ]
        await s.execute(insert(users), rows)
    return await seed.copy(
        "identities", me, lambda i: {"user_id": rows[i]["id"], "handle": rows[i]["handle"]}
    )


async def _notes(seed: _Seed, tid: uuid.UUID, others: list[Any]) -> None:
    """The notes of the task, one of many parts, a conversation of many
    turns, and the messages other tasks handed it, each with a note."""
    work = (await seed.rows("note_task_link", task_id=tid))[0]
    note = (await seed.rows("notes", id=work["note_id"]))[0]
    seed.ids["work_note"] = str(note["id"])
    revision = _shortest(await seed.rows("entity_revision", entity_id=note["id"]))
    seed.ids["note_revision"] = str(revision["id"])
    part = (await seed.rows("note_part", note_id=note["id"]))[0]
    seed.ids["part"] = str(part["id"])
    parts = await seed.copy(
        "note_part", part, lambda i: {"ord": 100 + i, "body": _text(i)}, ROWS + 1
    )
    tags = await seed.rows("note_tags", note_id=note["id"])
    linked = await seed.copy(
        "notes",
        note,
        lambda i: {"title": _text(i, 290)},
        tags=("note_tags", "note_id", tags),
    )
    await seed.copy("note_task_link", work, lambda i: {"note_id": linked[i]})
    await seed.copy(
        "note_part", part, lambda i: {"note_id": linked[i], "body": _text(i, word="nota")}
    )
    await seed.copy(
        "entity_revision",
        {**revision, "sealed_at": dt.datetime.now(dt.UTC)},
        lambda i: {"version_from": 100 + i, "version_to": 101 + i},
    )
    await _call(
        "link_notes",
        parent_note_id=seed.ids["work_note"],
        child_note_id=str(linked[0]),
        kind="hypha_of",
    )
    (link,) = await seed.rows("note_note_link", parent_note_id=note["id"])
    await seed.copy("note_note_link", link, lambda i: {"child_note_id": linked[i + 1]}, ROWS - 1)
    await _call("trash_note_part", part_id=str(parts[-1]))
    (binned,) = await seed.rows("note_part_trash", note_id=note["id"])
    await seed.copy("note_part_trash", binned, lambda i: {})
    seed.ids["part_of"] = str(linked[1])
    talk = await _call("start_conversation_session", title="conversazione")
    seed.ids["note"] = talk["id"]
    (full,) = await seed.rows("notes", id=talk["id"])
    await seed.add(
        "note_turns",
        [
            {
                "id": uuid.uuid4(),
                "org_id": seed.org,
                "note_id": full["id"],
                "role": "user",
                "content": _text(i),
                "ord": 100 + i,
            }
            for i in range(ROWS)
        ],
    )
    await seed.add(
        "task_handoffs",
        [
            {
                "id": uuid.uuid4(),
                "org_id": seed.org,
                "predecessor_task_id": others[i],
                "successor_task_id": tid,
                "message": _text(i, 990, word="passo"),
                "artifact_note_id": linked[i],
                "status": "pending",
            }
            for i in range(ROWS)
        ],
    )


# --------------------------------------------------------------------------
# Every driven read, walked to its end
# --------------------------------------------------------------------------

_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
#: What an answer says of the moment or of its own pages, not of a row.
_OF_THE_READ = {
    "as_of",
    "now",
    "seconds",
    "last_seen_at",
    "next_cursor",
    "truncated",
    "held_seconds",
}


def _size(answer: Any) -> int:
    return len(_wire(answer).text.encode())


class _Stale(Exception):
    """The rows a cursor goes on after are no longer the ones given."""


class _Walk:
    """One read, page after page, to the end."""

    def __init__(self, name: str, arguments: dict[str, Any]) -> None:
        self.name, self.arguments = name, arguments
        self.sizes: list[int] = []
        self.given: set[str | None] = set()
        self.again = 0

    async def page(self, cursor: str | None = None) -> Any:
        assert cursor not in self.given, f"{self.name} does not end"
        self.given.add(cursor)
        arguments = self.arguments | ({"cursor": cursor} if cursor else {})
        out = await execute_tool(name=self.name, arguments=arguments)
        if isinstance(out, dict) and set(out) == {"error"}:
            if cursor and out["error"]["code"] == MessageCode.CONFLICT_STALE_VERSION:
                raise _Stale
            raise AssertionError((self.name, out))
        self.sizes.append(_size(out))
        assert self.sizes[-1] <= LIMIT, (self.name, cursor and "page", self.sizes[-1])
        return out

    async def whole(self) -> Any:
        """The answer with every list of it read on to its end. The one list
        ordered by the time passed since each row moved (``sessions_list``)
        may change its order between two pages, and then says so: read again
        from the start, as its reader is told to."""
        while True:
            try:
                return await self._whole()
            except _Stale:
                self.again += 1
                assert self.name == "sessions_list" and self.again < 5, self.name
                self.sizes, self.given = [], set()

    async def _whole(self) -> Any:
        first = await self.page()
        if isinstance(first, dict) and set(first) == {"items", "next_cursor", "truncated", "total"}:
            total = first.pop("total")
            whole = await self.read_on(first)
            assert len(whole["items"]) == total, (self.name, len(whole["items"]), total)
            return whole
        return await self.read_on(first)

    async def inside(self, node: dict[str, Any]) -> dict[str, Any]:
        """``node`` with the lists inside its values read on, its own not."""
        return {k: await self.read_on(v) for k, v in node.items()}

    async def read_on(self, node: Any) -> Any:
        if isinstance(node, list):
            return [await self.read_on(v) for v in node]
        if not isinstance(node, dict):
            return node
        out = await self.inside(node)
        # Beside no list it is a text's: a note part's body goes on by it.
        paged = any(isinstance(v, list) for v in out.values())
        cursor = out.get("next_cursor") if paged else None
        while cursor:
            page = await self.inside(await self.page(cursor))
            # A page with no row goes nowhere, whatever cursor it gives.
            assert any(v for v in page.values() if isinstance(v, list)), (self.name, page)
            for key, rows in page.items():
                if isinstance(rows, list) and isinstance(out.get(key), list):
                    out[key] += rows
            cursor = page.get("next_cursor")
        for key in [k for k, v in out.items() if isinstance(v, list) and f"{k}_cursor" in out]:
            assert out.pop(f"{key}_truncated") is True
            cursor, total = out.pop(f"{key}_cursor"), out.pop(f"{key}_total")
            while cursor:
                page = await self.inside(await self.page(cursor))
                assert page[key], (self.name, key, page)
                out[key] += page[key]
                assert len(out[key]) <= total, (self.name, key, len(out[key]), total)
                cursor = page.get(f"{key}_cursor")
            assert len(out[key]) == total, (self.name, key, len(out[key]), total)
        return out


async def _unbudgeted(name: str, arguments: dict[str, Any]) -> Any:
    """What the tool's own function answers, before the seam that cuts texts
    and rows, over all the pages it makes itself."""
    tool = mcp._tool_manager.get_tool(name)
    assert tool is not None
    fn = _bare(tool.fn)
    out = await fn(token="", org_id="", **arguments)
    if isinstance(out, row_pages.Page):
        rows, cursor = list(out), out.next_cursor
        while cursor:
            page = await fn(token="", org_id="", **arguments, cursor=cursor)
            rows += page
            cursor = page.next_cursor
        return rows
    page = out
    while isinstance(page, dict) and page.get("next_cursor") and name != "get_note_part":
        page = await fn(token="", org_id="", **arguments, cursor=page["next_cursor"])
        for key, rows in page.items():
            if isinstance(rows, list) and isinstance(out.get(key), list):
                out[key] = [*out[key], *rows]
    return out


def _short(text: str) -> str:
    return _UUID.sub(lambda m: m[0][:8], text)


def _differ(raw: Any, got: Any, where: str = "") -> list[str]:
    """Where ``got``, read through the gateway, is not ``raw``: a row missing,
    one too many, one in another place, a field gone. A text cut says so and
    is read on by its own cursor, which other tests do."""
    if isinstance(raw, read_budget.Rows) and isinstance(got, list):
        # Named, all of them, if not each whole.
        return [] if len(raw) == len(got) else [f"{where}: {len(got)} of {len(raw)}"]
    if isinstance(raw, list | tuple):
        if not isinstance(got, list):
            # A bare list that did not fit.
            got = got["items"]
        if len(raw) != len(got):
            return [f"{where}: {len(got)} rows of {len(raw)}"]
        return [
            d
            for i, (r, g) in enumerate(zip(raw, got, strict=True))
            for d in _differ(r, g, f"{where}/{i}")
        ]
    if isinstance(raw, dict):
        assert isinstance(got, dict), where
        out = []
        for key, value in raw.items():
            if key in _OF_THE_READ or got.get(f"{key}_truncated"):
                continue
            if key not in got:
                if value not in (None, "", [], {}, False):
                    out.append(f"{where}/{key} gone")
                continue
            out += _differ(value, got[key], f"{where}/{key}")
        return out
    if isinstance(raw, str):
        return (
            [] if _short(raw) == _short(str(got)) else [f"{where}: {raw[:60]!r} {str(got)[:60]!r}"]
        )
    return [] if str(raw) == str(got) else [f"{where}: {raw!r} {got!r}"]


def _counted(node: Any, key: str = "items") -> dict[str, int]:
    """How many rows each list of an answer has, by the list's key."""
    out: dict[str, int] = {}
    if isinstance(node, dict):
        for k, v in node.items():
            for name, n in _counted(v, k).items():
                out[name] = max(n, out.get(name, 0))
    elif isinstance(node, list):
        out[key] = len(node)
        for v in node:
            for name, n in _counted(v, key).items():
                out[name] = max(n, out.get(name, 0))
    return out


def _proves_nothing(got: Any) -> list[str]:
    """Why the walk of ``got`` says nothing of its read: it had no row, or an
    object of it has a key a row, which no page cuts."""
    out = []
    rows = _counted(got)
    if not (any(rows.values()) if rows else got):
        out.append("no row was read")
    widest = _widest(got)
    if widest > MOST_KEYS:
        out.append(f"an object of {widest} keys")
    return out


#: More keys than any answer's object has by its form.
MOST_KEYS = 60


def _widest(node: Any) -> int:
    if isinstance(node, dict):
        return max([len(node), *(_widest(v) for v in node.values())])
    return max((_widest(v) for v in node), default=0) if isinstance(node, list) else 0


def test_a_walk_over_no_row_is_seen() -> None:
    """On 98b81856 ``errands`` was asked for no place, to which it answers no
    row, and passed."""
    assert _proves_nothing({"items": [], "next_cursor": None}) == ["no row was read"]
    assert _proves_nothing([]) and _proves_nothing(None)
    assert _proves_nothing({"by_name": {str(i): i for i in range(ROWS)}, "items": [1]})
    assert not _proves_nothing({"items": [1]}) and not _proves_nothing({"id": "x"})


def _named_in(node: Any) -> Iterator[tuple[str, dict[str, Any]]]:
    """Every call an answer names for what it left out: the ones an ``ask``
    writes out, and ``read_text`` for the cursor of a text."""
    if isinstance(node, list):
        for v in node:
            yield from _named_in(v)
    if not isinstance(node, dict):
        return
    for key, value in node.items():
        if isinstance(value, dict | list):
            yield from _named_in(value)
        elif isinstance(value, str) and (key == "ask" or key.endswith("_ask")):
            yield from _calls(
                _plain(value).replace("<", "'<").replace(">", ">'").replace("''", "'")
            )
        elif isinstance(value, str) and key.endswith("_cursor"):
            if isinstance(node.get(key.removesuffix("_cursor")), str):
                yield "read_text", {"cursor": value}


async def _beyond(name: str, arguments: dict[str, Any]) -> list[str]:
    """The calls the first page of ``name`` names that a credential with each
    scope that is enough for ``name``, and no other, is refused."""
    keys = (
        {required_scope_for_call(name, arguments)}
        if name in DYNAMIC_TOOL_SCOPES
        else required_keys(name) or set()
    )
    out = set()
    for key in keys:
        token = _PRINCIPAL_SCOPE.set([str(key)])
        try:
            got = await execute_tool(name=name, arguments=arguments)
            out |= {f"{key}: {n}" for n, given in _named_in(got) if scope_gate.lacking(n, given)}
        finally:
            _PRINCIPAL_SCOPE.reset(token)
    return sorted(out)


async def test_every_read_of_a_task_is_walked_to_its_end_within_the_budget() -> None:
    """Every page of every read of the inventory is within the budget and its
    envelope, the pages together carry every row the tool answers, and there
    is one. Each call an answer names is one its own scope is enough for: on
    98b81856 ``get_task`` named ``list_dependencies``, refused to a caller
    with ``tasks:read`` alone."""
    failed: dict[str, Any] = {}
    async with _agent():
        seed = await _seeded()
        for name, (template, expected) in READS.items():
            arguments = {
                k: v.format(**seed.ids) if isinstance(v, str) else v for k, v in template.items()
            }
            walk, began = _Walk(name, arguments), time.monotonic()
            try:
                got = await walk.whole()
                raw = await _unbudgeted(name, arguments)
            except (AssertionError, KeyError, TypeError) as exc:
                failed[name] = repr(exc)[:600]
                print("RAISED", name, failed[name], flush=True)
                continue
            wrong = _differ(raw, got)
            counted = _counted(got)
            wrong += [
                f"{key}: {counted.get(key, 0)} rows, {n} written"
                for key, n in expected.items()
                if counted.get(key, 0) < n
            ]
            wrong += _proves_nothing(got)
            wrong += [f"beyond its scope: {n}" for n in await _beyond(name, arguments)]
            most = sorted(counted.items(), key=lambda c: -c[1])[:3]
            print(
                f"{name}: {len(walk.sizes)} pages, largest {max(walk.sizes)}, "
                f"whole {_size(raw)}, {most}, {time.monotonic() - began:.1f} s",
                flush=True,
            )
            if wrong:
                failed[name] = wrong[:4]
    for name, why in failed.items():
        print("FAILED", name, why)
    assert not failed, sorted(failed)


# --------------------------------------------------------------------------
# What a take leaves out, and the call it names for it
# --------------------------------------------------------------------------


def _calls(ask: str) -> list[tuple[str, dict[str, Any]]]:
    """The calls of an ``ask``, as a reader copies them."""
    tree = ast.parse(f"[{ask}]", mode="eval").body
    assert isinstance(tree, ast.List)
    out = []
    for call in tree.elts:
        assert isinstance(call, ast.Call) and isinstance(call.func, ast.Name), ask
        out.append((call.func.id, {str(k.arg): ast.literal_eval(k.value) for k in call.keywords}))
    return out


#: The calls of an omission whose argument is in what the call before gave.
_EACH_MEMORY = "memory_get_blob(blob_id=<each of its memory_ids>)"
_EACH_NOTE = "get_note(note_id=<each artifact_note_id of them>)"


def _plain(ask: str) -> str:
    return ask.replace(f", {_EACH_MEMORY}", "").replace(f", {_EACH_NOTE}", "")


async def _answers(ask: str) -> str:
    """Everything the calls of an ``ask`` answer, each walked to its end and
    each text of it read on."""
    each = _EACH_MEMORY in ask
    read = []
    for name, arguments in _calls(_plain(ask)):
        got = await _Walk(name, arguments).whole()
        read.append(got)
        if each and name == "task_handoff_get":
            for blob in got["handoff"]["memory_ids"]:
                read.append(await _Walk("memory_get_blob", {"blob_id": blob}).whole())
        if _EACH_NOTE in ask and name == "task_handoffs_list":
            for row in got["items"] if isinstance(got, dict) else got:
                if row.get("artifact_note_id"):
                    note = {"note_id": row["artifact_note_id"]}
                    read.append(await _Walk("get_note", note).whole())
    return json.dumps([await _texts_read_on(r) for r in read], ensure_ascii=False)


async def _texts_read_on(node: Any) -> Any:
    if isinstance(node, list):
        return [await _texts_read_on(v) for v in node]
    if not isinstance(node, dict):
        return node
    out = {k: await _texts_read_on(v) for k, v in node.items()}
    for key in [k for k in out if f"{k}_cursor" in out and isinstance(out[k], str)]:
        cursor = out[f"{key}_cursor"]
        while cursor:
            page = await _call("read_text", cursor=cursor)
            out[key] += page["text"]
            cursor = page.get("text_cursor")
    return out


async def test_every_call_a_context_names_has_what_it_left_out() -> None:
    """The context of the seeded task, at budgets that leave out a few rows
    and nearly all: for each section, every item, message, step, reason and
    assertion that is not in its text is in what the calls it names answer.

    Once while the person's decision not to do the task stands, and once it is
    taken back. The smallest budget has one line for all that is left out, and
    it says where to start: there, what the task was sent back for has to be in
    reach. On b5b723a3 the line named the decision alone, and what the check
    noted was in nothing it gave.

    On 22702991 (its ``core/src`` and ``mcp/src``) the state named
    ``get_task`` for its items, the steps with no outcome were named by an
    empty call, and an incoming message by ``get_note``, which has none."""
    async with _agent():
        seed = await _seeded()
        decided = await _asked_by_a_context(seed)
        _no_longer_decided(seed)
        undecided = await _asked_by_a_context(seed)
    print("asked", sorted(decided), sorted(undecided))
    both = {
        "list_checklist",
        "task_steps",
        "task_handoffs_list",
        "get_note",
        "task_contract_get",
        "task_checks",
    }
    assert both | {"task_decisions"} <= decided, sorted(decided)
    assert both <= undecided, sorted(undecided)
    assert "task_decisions" not in undecided, sorted(undecided)


async def _asked_by_a_context(seed: _Seed) -> set[str]:
    """The calls the contexts name, once each has been seen to answer what
    its section left out."""
    from mycelium_core.services import task_context as context_svc

    tid = uuid.UUID(seed.ids["task"])
    rows = {
        "send_back": ["attacco2 "],
        "state": [f"voce{i} " for i in range(ROWS)] + [f"step:s{i}:" for i in range(1, ROWS, 2)],
        "next_step": [f"step:s{i}:" for i in range(0, ROWS, 2)],
        "incoming": [f"{w}{i} " for i in range(ROWS) for w in ("passo", "nota")],
        "contract": [f"n{i} " for i in range(100)],
    }
    known: dict[str, str] = {}
    asked: set[str] = set()
    for budget in (500, 2_000, 8_000):
        async with seed.session() as s:
            context = await context_svc.compose_task_context(
                s,
                org_id=seed.org,
                actor_id=seed.user,
                task_id=tid,
                scopes=None,
                budget_tokens=budget,
            )
        assert context.tokens <= budget, (budget, context.tokens)
        print(f"{budget} gives {[str(x) for x in context.sections]}")
        for left in context.omitted:
            assert left.ask or left.cursor, left
            if left.ask and left.ask not in known and "memory_search" not in left.ask:
                known[left.ask] = await _answers(left.ask)
                asked |= {name for name, _ in _calls(_plain(left.ask))}
        alone = any(o.reason == "listed_all" for o in context.omitted)
        if alone:
            print(f"{budget} one line for all: {context.omitted}")
        for section, words in rows.items():
            if alone and section != "send_back":
                # The one line names where to start, not every section.
                continue
            named = [o for o in context.omitted if (alone or o.section == section) and o.ask]
            answers = "".join(known[o.ask] for o in named if o.ask)
            lost = [w for w in words if w not in context.text and w not in answers]
            print(f"{budget} {section}: {len(named)} calls, {len(lost)} rows in none")
            assert not lost, (budget, section, lost[:3], [o.ask for o in named][:2])
    return asked


# --------------------------------------------------------------------------
# What a tool that writes hands back
# --------------------------------------------------------------------------


async def test_a_write_that_hands_a_task_back_names_the_read_of_its_rows() -> None:
    """The tools that write and answer a task or its rows, on the seeded one:
    each answer within the budget and its envelope, and each list it cut
    naming a read whose walk has every row of it.

    On 22702991 (its ``mcp/src``) ``task_offer`` alone answered the 302 tags
    of the task whole."""
    cut: dict[str, set[str]] = {}
    async with _agent():
        seed = await _seeded()
        ids = seed.ids
        for name, arguments, expected in (
            ("task_offer", {"task_id": ids["task"]}, {"tags": 302}),
            ("task_claim", {"task_id": ids["task"]}, {"tags": 302}),
            (
                "merge_notes",
                {"source_note_id": ids["part_of"], "target_note_id": ids["work_note"]},
                {"parts": ROWS},
            ),
            (
                "task_handoff_write",
                {
                    "task_id": ids["task"],
                    "done": [{"what": _line(i)} for i in range(200)],
                    "remaining": "resto",
                    "decided": "breve",
                    "doubts": "nessuno",
                    "outside": [
                        {"what": _line(i), "state": _line(i), "command": "true"} for i in range(100)
                    ],
                    "memory_ids": [],
                },
                {"outside": 100},
            ),
        ):
            got = await _call(name, **arguments)
            assert _size(got) <= LIMIT, (name, _size(got))
            cut[name] = {k[: -len("_ask")] for k in got if k.endswith("_ask")}
            for key, n in expected.items():
                if key not in cut[name]:
                    assert len(got[key]) >= n, (name, key, len(got[key]))
                    continue
                assert got[f"{key}_total"] >= n, (name, key)
                ((read, given),) = _calls(got[f"{key}_ask"])
                rows = _counted(await _Walk(read, given).whole())
                assert max(rows.get(key, 0), rows.get("items", 0)) >= n, (name, key)
    print("cut", cut)
    assert any(cut.values()), "nothing was cut, so nothing was tried"


async def test_a_refusal_that_names_rows_is_bounded_too() -> None:
    """A start refused for the waits that hold a task names them, in its
    sentence and in its parameters: the first are named whole, it says how
    many bytes there were, and where the others are.

    With the refusal sent as raised it is 74,434 bytes. The take before it
    did not end in nine minutes with the ``services/waits.py`` of 22702991,
    which counted the other holds again for each of the 1,000."""
    from test_verify_0fa73a5c_r5 import _waits  # type: ignore[import-not-found]

    async with _agent():
        seed = _Seed()
        made = await _call("create_task", title="held")
        tid = str((await seed.rows("tasks", id=made["id"]))[0]["id"])
        await _waits(tid, 1_000)
        worker = (await _call("worker_open", label="starts"))["worker_id"]
        await _contract(tid)
        await _call("task_lease_acquire", task_id=tid, worker_id=worker)
        async with seed.session() as s:
            task = await s.get_one(Task, uuid.UUID(tid))
            doing = await s.scalar(
                select(WorkflowState.id).where(
                    WorkflowState.workflow_id
                    == select(WorkflowState.workflow_id)
                    .where(WorkflowState.id == task.state_id)
                    .scalar_subquery(),
                    WorkflowState.awaits_start.is_(False),
                    WorkflowState.is_terminal.is_(False),
                )
            )
            version = task.version
        got = await execute_tool(
            name="set_task_state",
            arguments={
                "task_id": tid,
                "state_id": str(doing),
                "expected_version": version,
                "worker_id": worker,
            },
        )
    print("refusal", _size(got), got["error"]["params"]["predecessors"][-120:])
    assert got["error"]["code"] == "task.held_back", got
    assert _size(got) <= LIMIT, _size(got)
    named, _, said = got["error"]["params"]["predecessors"].partition(" ... ")
    assert "bytes in all" in said, got
    assert all(len(uuid.UUID(i).hex) == 32 for i in named.split(","))
    assert "held_back_by" in got["error"]["detail"]


# --------------------------------------------------------------------------
# A call named to a reader it is refused to
# --------------------------------------------------------------------------


def _rows_asks(fn: Any, seen: set[Any]) -> set[str]:
    """The tools named by the ``Rows(ask=...)`` in the source of ``fn`` or of
    a helper of this package it calls."""
    if fn in seen:
        return set()
    seen.add(fn)
    out: set[str] = set()
    module = inspect.getmodule(fn)
    for node in ast.walk(ast.parse(textwrap.dedent(inspect.getsource(fn)))):
        if isinstance(node, ast.Name):
            helper = getattr(module, node.id, None)
            if inspect.isfunction(helper) and helper.__module__.startswith("mycelium_mcp"):
                out |= _rows_asks(_bare(helper), seen)
        if isinstance(node, ast.Call):
            for word in node.keywords:
                if word.arg == "ask" and isinstance(node.func, ast.Attribute | ast.Name):
                    out |= set(re.findall(r"(\w+)\(", ast.unparse(word.value)))
    return out & {t.name for t in mcp._tool_manager.list_tools()}


def _enough(answering: str, named: str) -> bool:
    """Whether whoever may call ``answering`` may call ``named``."""
    has, wants = required_keys(answering), required_keys(named)
    return wants is None or (has is not None and has <= wants)


def test_a_read_names_only_calls_its_own_scope_is_enough_for() -> None:
    """From the scope map, for every tool and every call its source names for
    a list it had to cut. A tool that only reads names one it may be followed
    by; one that writes may name a read its caller has no scope for, a write
    scope being no read one, and the answer then says the scope: the next
    test reads it.

    On 98b81856 ``_holds`` named ``list_dependencies`` (``dependencies:read``)
    to ``get_task`` (``tasks:read``), and this fails there with that pair."""
    beyond, unread, asks = set(), set(), 0
    registered = _tools(writing=False)
    for writing in (False, True):
        for name, tool in _tools(writing=writing).items():
            named = _rows_asks(_bare(tool.fn), set())
            by = getattr(tool.fn, "__read_by__", None)
            if by is not None:
                named |= set(re.findall(r"(\w+)\(", by))
            asks += len(named)
            unread |= {(name, n) for n in named if n not in registered}
            if not writing:
                beyond |= {(name, n) for n in named if not _enough(name, n)}
    assert asks > 15, "the check sees the calls"
    assert not unread, "a call named for the rest of a list is a read"
    assert not beyond, sorted(beyond)
    assert not _enough("get_task", "list_dependencies"), "the check sees the defect"


def _unsaid(node: Any, where: str = "") -> list[str]:
    """The calls and cursors of an answer that its caller is refused, where
    the answer does not say the scope beside them."""
    if isinstance(node, list):
        return [d for i, v in enumerate(node) for d in _unsaid(v, f"{where}/{i}")]
    if not isinstance(node, dict):
        return []
    out = []
    for key, value in node.items():
        if key in {"omitted", "text"} and "budget_tokens" in node:
            continue
        out += _unsaid(value, f"{where}/{key}")
        if not isinstance(value, str):
            continue
        base = key.removesuffix("_ask") if key.endswith("_ask") else None
        if key == "ask" or base is not None:
            lacks = {scope_gate.lacking(n) for n, _ in _calls(_plain(value))}
        elif key.endswith("_cursor") and isinstance(node.get(key[: -len("_cursor")]), str):
            base = key[: -len("_cursor")]
            lacks = {scope_gate.lacking("read_text", {"cursor": value})}
        else:
            continue
        said = set(node.get("needs" if base is None else f"{base}_needs", []))
        if lacks - {None} != said:
            out.append(f"{where}/{key}: lacks {lacks - {None}}, says {said}")
    if "budget_tokens" in node:
        lacks = {
            (scope_gate.lacking(n, given if n == "read_text" else None), n)
            for o in node["omitted"]
            for n, given in _calls_of(o)
        }
        told = {(scope, n) for scope, names in node.get("needs", {}).items() for n in names}
        if {lack for lack in lacks if lack[0]} != told:
            out.append(f"{where}: lacks {lacks}, says {told}")
    return out


def _calls_of(omission: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    if "cursor" in omission:
        return [("read_text", {"cursor": omission["cursor"]})]
    ask = re.sub(r"<[^>]*>", "'x'", omission["ask"].replace("'<", "<").replace(">'", ">"))
    return _calls(ask)


async def test_a_write_says_the_scope_its_reader_lacks_for_the_rest() -> None:
    """A caller that may write and not read is answered what its write gives
    back, and cannot call the read that has the rest: beside each call and
    each cursor stands the scope it asks for, in ``K_needs``, or in the
    ``needs`` of a take's context. With the scopes, nothing is said.

    ``tasks:write`` alone is such a caller, and so is one with ``tasks:read``
    and not ``comments:read`` where the send-back's comments were cut.

    A person decided the task is not to be done, so the take is refused until
    it cites that decision, which the refusal gives to who cannot read it."""
    said: dict[str, Any] = {}
    async with _agent():
        seed = await _seeded()
        task = seed.ids["task"]
        worker = (await _call("worker_open", label="takes"))["worker_id"]
        for scopes in (["tasks:write"], ["tasks:write", "tasks:read"], None):
            async with seed.session() as s:
                await s.execute(
                    text(
                        "UPDATE task_leases SET released_at = now(), release_reason = 'preempted'"
                        " WHERE task_id = :t AND released_at IS NULL"
                    ),
                    {"t": task},
                )
            token = _PRINCIPAL_SCOPE.set(scopes)
            take = {"task_id": task, "worker_id": worker}
            try:
                refused = (await execute_tool(name="task_lease_acquire", arguments=take))["error"]
                assert refused["code"] == MessageCode.TASK_DECIDED_AGAINST, refused
                assert _size(refused) <= LIMIT, (scopes, _size(refused))
                cited = refused["params"]["decision_id"]
                got = await _call("task_lease_acquire", **take, decision_id=cited)
                offered = await _call("task_offer", task_id=task)
                wrong = _unsaid(got, "take") + _unsaid(offered, "offer")
            finally:
                _PRINCIPAL_SCOPE.reset(token)
            assert not wrong, (scopes, wrong)
            assert _size(got) <= LIMIT, (scopes, _size(got))
            said[str(scopes)] = (got["context"].get("needs"), offered.get("tags_needs"))
    print("said", said)
    alone, reading, whole = said.values()
    assert "tasks:read" in alone[0] and alone[1] == ["tasks:read"]
    assert "tasks:read" not in (reading[0] or {}) and "comments:read" in reading[0]
    assert whole == (None, None)


async def test_a_stop_of_every_session_answers_one_request_and_its_rows_are_read_on() -> None:
    """Over MCP a stop is a request to the person: one row, however many
    sessions are open. What it did to each is the answer of the act, which
    ``decision_status`` gives once the person confirmed, a page at a time.

    On 98b81856 the two stops were said to answer "one row", which was true of
    the request and not of the type the inventory read, a row a session."""
    async with _agent():
        seed = _Seed()
        asked = await _call("agent_stop_all")
        assert set(asked) == {"status", "decision_id", "operation", "decision_url", "expires_at"}
        done = {
            "sessions": [
                {"session_id": str(uuid.uuid4()), "machine": _text(i, 120), "asked": True}
                for i in range(ROWS)
            ],
            "withdrawn": [str(uuid.uuid4()) for _ in range(ROWS)],
            "stopping": [],
        }
        table = seed.tables["decision_requests"]
        (row,) = await seed.rows("decision_requests", id=asked["decision_id"])
        as_owner(
            update(table)
            .where(table.c.id == uuid.UUID(asked["decision_id"]))
            .values(
                answered_at=dt.datetime.now(dt.UTC),
                answered_via="option",
                channel="person_session",
                state="answered",
                answer_key=row["options"][0]["key"],
                result=done,
            )
        )
        walk = _Walk("decision_status", {"decision_id": asked["decision_id"]})
        got = await walk.whole()
    assert got["answer"]["result"] == done
    assert len(walk.sizes) > 1, walk.sizes


# --------------------------------------------------------------------------
# A cursor nobody gave
# --------------------------------------------------------------------------

_SOMEBODY = str(uuid.UUID(int=1))
#: What a caller can send in place of a cursor: words, a copy cut short, and
#: values of the wrong number, type or range.
_NO_CURSOR: dict[str, str] = {
    "words": "the next page",
    "not ASCII": "漢字",
    "cut short": encode_cursor(["2026-01-01T00:00:00+00:00", _SOMEBODY])[:-7],
    "nothing in it": encode_cursor([]),
    "nulls": encode_cursor([None, None]),
    "numbers": encode_cursor([1, 2]),
    "an object": base64.urlsafe_b64encode(b'{"a": 1}').decode(),
    "too deep": base64.urlsafe_b64encode(b"[" * 100_000).decode(),
    "three values": encode_cursor(["2026-01-01T00:00:00+00:00", _SOMEBODY, 1]),
    "no zone": encode_cursor(["2026-01-01T00:00:00", _SOMEBODY]),
    "past the last year": encode_cursor(["9999-12-31T23:59:59-12:00", _SOMEBODY]),
    "no id": encode_cursor(["2026-01-01T00:00:00+00:00", "x"]),
    "a number too large": encode_cursor([10**30, "2026-01-01T00:00:00+00:00", _SOMEBODY]),
    "a turn too far": encode_cursor([10**30, _SOMEBODY]),
}


def _given_for(tool: Any, ids: dict[str, str]) -> dict[str, Any]:
    """The arguments ``tool`` requires, from the inventory or its schema."""
    if tool.name in READS:
        with contextlib.suppress(KeyError):
            return {
                k: v.format(**ids) if isinstance(v, str) else v
                for k, v in READS[tool.name][0].items()
            }
    schema = tool.parameters
    out: dict[str, Any] = {}
    for name in schema.get("required", []):
        if name in {"token", "org_id", "cursor"}:
            continue
        of = schema["properties"][name]
        if "$ref" in of:
            of = schema["$defs"][of["$ref"].rpartition("/")[2]]
        kinds = {of.get("type"), *(o.get("type") for o in of.get("anyOf", []))}
        if "enum" in of:
            out[name] = of["enum"][0]
        elif "integer" in kinds or "number" in kinds:
            out[name] = 1
        elif "array" in kinds:
            out[name] = [ids["task"]]
        else:
            out[name] = ids["note"] if "note" in name else ids["task"]
    return out


async def test_a_cursor_nobody_gave_is_refused_the_same_way_by_every_read() -> None:
    """``operation.invalid_argument``, whichever list was asked and whatever
    was sent, from the one place that decodes a cursor to its values. On
    98b81856 twenty-three lists raised the error of the cast, or of the
    statement, that failed, and every read that of a cursor nested too deep,
    with no code to branch on."""
    wrong: dict[str, Any] = {}
    refused = set()
    async with _agent():
        seed = _Seed()
        made = await _call("create_task", title="uno")
        (task,) = await seed.rows("tasks", id=made["id"])
        note = await _call("create_note", kind="text", title="due", text="testo")
        (full,) = await seed.rows("notes", id=note["id"])
        comment = await _call("add_comment", task_id=str(task["id"]), body="tre")
        (part,) = await seed.rows("note_part", note_id=full["id"])
        ids = {
            "task": str(task["id"]),
            "note": str(full["id"]),
            "comment": str((await seed.rows("comments", id=comment["id"]))[0]["id"]),
            "part": str(part["id"]),
        } | _dates()
        paged = [
            t for t in _tools(writing=False).values() if "cursor" in t.parameters["properties"]
        ]
        for tool in paged:
            arguments = _given_for(tool, ids)
            for what, cursor in _NO_CURSOR.items():
                try:
                    got = await execute_tool(
                        name=tool.name, arguments={**arguments, "cursor": cursor}
                    )
                except Exception as exc:
                    wrong[f"{tool.name}, {what}"] = repr(exc)[:120]
                    continue
                code = got.get("error", {}).get("code") if isinstance(got, dict) else None
                if code == MessageCode.OPERATION_INVALID_ARGUMENT:
                    refused.add(tool.name)
                elif code is None or "not_found" not in code:
                    wrong[f"{tool.name}, {what}"] = code or "answered"
    asked = {t.name for t in paged}
    print(f"{len(asked)} paged reads, not refused: {asked - refused}, wrong: {wrong}")
    assert not wrong, wrong
    # A read of a row this test did not write is not found before its cursor.
    assert not asked & set(READS) - refused
    assert len(asked - refused) <= 1, asked - refused


async def test_a_step_says_whether_repeating_it_is_safe() -> None:
    """``answered``: its outcome is on record; ``yours``: the account the
    caller acts for claimed it. Repeating a call of another account's applies
    it twice, and one with no outcome is the one to repeat. On 98b81856 both
    could be answered true of every step with no test red."""
    from mycelium_core.db import admin_session
    from mycelium_core.services.auth import signup
    from mycelium_core.services.memberships import add_member

    async with _agent():
        seed = _Seed()
        email = f"{uuid.uuid4().hex[:10]}@example.test"
        async with admin_session() as s:
            await signup(s, email=email, password="pw-strong-123", org_name="other")
        async with seed.session() as s:
            other = await add_member(
                s, org_id=seed.org, actor_id=seed.user, email=email, role="member"
            )
        made = await _call("create_task", title="passi")
        (task,) = await seed.rows("tasks", id=made["id"])
        told = {
            f"{who}{answered}": (account, answered)
            for who, account in (("mine", seed.user), ("theirs", other))
            for answered in (True, False)
        }
        await seed.add(
            "api_idempotency",
            [
                {
                    "id": uuid.uuid4(),
                    "org_id": seed.org,
                    "actor_id": account,
                    "endpoint": "add_comment",
                    "idempotency_key": f"task:{task['id']}:round:{task['check_round']}"
                    f":step:{step}:call:0",
                    "task_id": task["id"],
                    "check_round": task["check_round"],
                    "request_hash": b"x" * 32,
                    "response_snapshot": {"ok": True} if answered else None,
                }
                for step, (account, answered) in told.items()
            ],
        )
        got = await _call("task_steps", task_id=str(task["id"]))
    assert {r["step"]: (r["yours"], r["answered"]) for r in got["items"]} == {
        step: (account == seed.user, answered) for step, (account, answered) in told.items()
    }


# --------------------------------------------------------------------------
# The seam itself
# --------------------------------------------------------------------------


@contextlib.contextmanager
def _probe(fn: Callable[..., Any], *, reads: bool) -> Iterator[Callable[..., Any]]:
    """``fn`` registered as a tool, as any tool is, for the time of a test."""
    name = f"zz_{fn.__name__}"
    mcp.tool(name=name, annotations=ToolAnnotations(readOnlyHint=reads))(fn)
    try:
        tool = mcp._tool_manager.get_tool(name)
        assert tool is not None
        yield tool.fn
    finally:
        mcp.remove_tool(name)


def _named(n: int, size: int = 200) -> list[dict[str, Any]]:
    return [{"id": f"r{i}", "title": "t" * size} for i in range(n)]


async def test_a_cursor_read_after_its_rows_moved_is_stale() -> None:
    """The rows a cursor goes on after are the ones given: one more at the
    end is read, one put before them or taken from them is said."""
    rows = _named(500)

    async def moving(kind: str = "") -> list[dict[str, Any]]:
        return list(rows)

    with _probe(moving, reads=True) as tool:
        first = await tool(kind="a")
        cursor, given = first["next_cursor"], len(first["items"])
        assert first["total"] == 500 and 0 < given < 500
        rows.append({"id": "last", "title": "t"})
        rows[0]["title"] = "renamed"
        assert (await tool(kind="a", cursor=cursor))["items"][0]["id"] == f"r{given}"
        with pytest.raises(DomainError) as other:
            await tool(kind="b", cursor=cursor)
        assert other.value.code == MessageCode.OPERATION_INVALID_ARGUMENT
        with pytest.raises(DomainError) as made_up:
            await tool(kind="a", cursor="bm90IG9uZQ")
        assert made_up.value.code == MessageCode.OPERATION_INVALID_ARGUMENT
        gone = rows.pop(3)
        with pytest.raises(DomainError) as stale:
            await tool(kind="a", cursor=cursor)
        assert stale.value.code == MessageCode.CONFLICT_STALE_VERSION
        rows.insert(0, gone)
        with pytest.raises(DomainError):
            await tool(kind="a", cursor=cursor)


async def test_a_short_list_is_whole_beside_a_long_one_and_nested_ones_read_on() -> None:
    """Two lists of an answer share the room, the short one whole; a row too
    long for a page has its own list cut, and read on under its own key."""
    whole = {
        "short": _named(5),
        "long": _named(400),
        "deep": [{"id": "one", "inside": _named(600)}, {"id": "two", "inside": _named(2)}],
    }

    async def nested() -> dict[str, Any]:
        return whole

    with _probe(nested, reads=True) as tool:
        first = await tool()
        assert _size(first) <= LIMIT
        assert first["short"] == whole["short"] and "short_cursor" not in first
        walk = _Walk("zz_nested", {})
        assert await walk.whole() == whole
        assert len(walk.sizes) > 3


@pytest.mark.uncursored_cut
async def test_a_write_cut_with_no_read_named_is_logged_and_one_named_is_said(
    uncursored_cuts: list[tuple[str | None, str]],
) -> None:
    """A write that answers more rows than fit says which call has them; one
    that names none is cut, declared and reported, which fails its test."""

    @row_pages.read_by("task_leases_list(worker_id='{worker}')")
    async def named(worker: str) -> dict[str, Any]:
        return {"released": _named(400)}

    async def silent(worker: str) -> dict[str, Any]:
        return {"released": _named(400)}

    with _probe(named, reads=False) as tool:
        got = await tool(worker="w1")
    assert _size(got) <= LIMIT
    assert got["released_total"] == 400 > len(got["released"])
    assert got["released_ask"] == "task_leases_list(worker_id='w1')"
    assert "released_cursor" not in got and uncursored_cuts == []
    with _probe(silent, reads=False) as tool:
        got = await tool(worker="w1")
    assert _size(got) <= LIMIT and got["released_truncated"] is True
    assert uncursored_cuts == [("zz_silent", "released")]
