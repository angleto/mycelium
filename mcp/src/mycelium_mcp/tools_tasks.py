"""The task's MCP tools bound to the operation registry (ADR-0068).

Imported at the end of ``server.py``, like the garden's and the note's. The
pins: ``pin_task`` / ``unpin_task`` keep a task at hand for the person the
credential acts for; ``list_tasks(pinned=true)`` reads them back.
``set_task_verifier`` names who checks a task's work (docs/adr/0102).
``task_checks`` and ``check_escape_rates`` read the record of verification
(docs/adr/0103). ``task_contract_get``, ``task_contract_set`` and
``task_contract_history`` read and revise a task's contract, the numbered
assertions a check reports on, and each attempt's commitment (docs/adr/0124).
``task_handoff_write`` and ``task_handoff_get`` write and read what whoever
leaves a task says to whoever takes it next (docs/adr/0125).
``task_escalations`` and ``escalate_task`` return a task to
a person as a decision, and ``tasks_waiting_for_person`` lists every task
waiting for one (docs/adr/0104). ``task_decisions`` reads back a person's
decisions that a set of tasks is not to be done, which an agent cites to
close one (docs/adr/0102). And ``work_digest``: what happened on a client's
or project's tasks in a window.

What the person answers (recording or revoking a decision, resolving an
escalation, setting a budget or a threshold) is proposed over MCP for the
person to confirm (``tools_person_acts``).
"""

from __future__ import annotations

from typing import Any

from mycelium_core.models.contract import ContractSection
from mycelium_mcp.op_context import op_ctx
from mycelium_mcp.op_tools import bind_tool
from mycelium_mcp.read_budget import Mark, TextKind
from mycelium_mcp.server import mcp


def _handoff(at: tuple[str, ...]) -> tuple[Mark, ...]:
    """The texts of a handoff that stands at ``at`` in the answer."""
    fields: list[tuple[str, ...]] = [
        (f,) for f in ("outside_text", "done", "remaining", "decided", "doubts")
    ]
    fields += [("outside", "*", f) for f in ("what", "state", "command")]
    return tuple(
        Mark((*at, *f), kind=TextKind.handoff, ref=("task_id", "part_id"), anchor=len(at))
        for f in fields
    )


def _escalation(at: tuple[str, ...]) -> tuple[Mark, ...]:
    """The texts of the question of an escalation that stands at ``at``,
    addressed by the request that asks it."""
    fields: list[tuple[str, ...]] = [
        (f,) for f in ("context", "question", "recommendation", "answer")
    ]
    fields += [("options", "*", f) for f in ("label", "consequence")]
    question = (*at, "question")
    return tuple(
        Mark((*question, *f), kind=TextKind.escalation, ref="decision_id", anchor=len(question))
        for f in fields
    )


def _contract(at: tuple[str, ...]) -> tuple[Mark, ...]:
    """The texts of the contract revision that stands at ``at``, addressed by
    the task and their place: the sections, which nothing caps at write, and
    the assertions, 100 of 4,000 characters."""
    fields: list[tuple[str, ...]] = [("sections", s.value) for s in ContractSection]
    fields += [("assertions", "*", "statement"), ("assertions", "*", "command")]
    return tuple(Mark((*at, *f), kind=TextKind.contract, ref="task_id", anchor=0) for f in fields)


def _check(at: tuple[str, ...]) -> tuple[Mark, ...]:
    """The texts of the check that stands at ``at``, addressed by its id and
    their place in its report."""
    fields: tuple[tuple[str, ...], ...] = (
        ("commands", "*", "command"),
        ("assertions", "*", "command"),
        ("assertions", "*", "note"),
        ("attacks", "*", "command"),
        ("attacks", "*", "clean", "command"),
        ("attacks", "*", "note"),
        ("base_tests", "*", "command"),
        ("criteria", "*", "reason"),
    )
    return tuple(
        Mark((*at, *f), kind=TextKind.verification, ref="id", anchor=len(at)) for f in fields
    )


TOOLS: dict[str, Any] = {
    "pin_task": bind_tool(mcp, op_ctx, "tasks.pin", name="pin_task"),
    "unpin_task": bind_tool(mcp, op_ctx, "tasks.unpin", name="unpin_task"),
    "set_task_verifier": bind_tool(mcp, op_ctx, "tasks.set_verifier", name="set_task_verifier"),
    "task_checks": bind_tool(mcp, op_ctx, "tasks.checks", name="task_checks", texts=_check(("*",))),
    "task_check_log": bind_tool(
        mcp, op_ctx, "tasks.check_log", name="task_check_log", texts=_check(("items", "*"))
    ),
    "task_moves": bind_tool(mcp, op_ctx, "tasks.moves", name="task_moves"),
    "check_escape_rates": bind_tool(mcp, op_ctx, "tasks.escape_rates", name="check_escape_rates"),
    "task_steps": bind_tool(mcp, op_ctx, "tasks.steps", name="task_steps"),
    "task_holds": bind_tool(mcp, op_ctx, "tasks.holds", name="task_holds"),
    "task_contract_get": bind_tool(
        mcp,
        op_ctx,
        "tasks.contract_get",
        name="task_contract_get",
        texts=_contract(("contract",)),
    ),
    "task_contract_set": bind_tool(
        mcp,
        op_ctx,
        "tasks.contract_set",
        name="task_contract_set",
        texts=_contract(("contract",)),
        read_by="task_contract_get(task_id='{task_id}')",
    ),
    "task_contract_history": bind_tool(
        mcp,
        op_ctx,
        "tasks.contract_history",
        name="task_contract_history",
        texts=_contract(("revisions", "*")),
    ),
    # A handoff's fields are capped one by one at write (20,000 characters,
    # 200 done items of 4,000, 100 outside items), not together: three
    # fields and ten items of four-byte characters answered 521,005 bytes
    # (2026-12-22). Each is read on by the task, the part and its path.
    "task_handoff_get": bind_tool(
        mcp, op_ctx, "tasks.handoff_get", name="task_handoff_get", texts=_handoff(("handoff",))
    ),
    "task_handoff_write": bind_tool(
        mcp,
        op_ctx,
        "tasks.handoff_write",
        name="task_handoff_write",
        texts=_handoff(()),
        read_by="task_handoff_get(task_id='{task_id}')",
    ),
    # One escalation of four-byte characters answered 129,514 bytes.
    "task_escalations": bind_tool(
        mcp,
        op_ctx,
        "tasks.escalations",
        name="task_escalations",
        texts=_escalation(("escalations", "*")),
    ),
    "tasks_waiting_for_person": bind_tool(
        mcp, op_ctx, "tasks.waiting_for_person", name="tasks_waiting_for_person"
    ),
    "task_decisions": bind_tool(
        mcp,
        op_ctx,
        "tasks.decisions",
        name="task_decisions",
        texts=(Mark(("decisions", "*", "reason"), kind=TextKind.decision, ref="id", anchor=2),),
    ),
    "escalate_task": bind_tool(
        mcp,
        op_ctx,
        "tasks.escalate",
        name="escalate_task",
        texts=_escalation(()),
        read_by="task_escalations(task_id='{task_id}')",
    ),
    # Lean: an event carries a dozen optional fields and most are empty on
    # any one kind (a comment has no duration, a time entry no reply_to).
    #
    # Every description and every comment of the window, in full, used to
    # come back whole: 513,059 bytes for one task with a 124 kB description
    # and three comments as long (2026-12-08). They are spent from the read
    # budget in the order the answer lists them, and each cut one carries a
    # cursor ``read_text`` continues. An event's text is a comment's body or
    # a time entry's memo, told apart by which id the event carries.
    "work_digest": bind_tool(
        mcp,
        op_ctx,
        "tasks.work_digest",
        name="work_digest",
        lean_answer=True,
        texts=(
            Mark(("tasks", "*", "description"), kind=TextKind.task, ref="task_id"),
            Mark(("tasks", "*", "events", "*", "text"), kind=TextKind.comment, ref="comment_id"),
            Mark(("tasks", "*", "events", "*", "text"), kind=TextKind.memo, ref="entry_id"),
        ),
    ),
}
