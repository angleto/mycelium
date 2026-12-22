"""Every MCP read of a task held to the budget, whatever the rows and the
scopes of the credential (task 0fa73a5c, round 5).

The fourth check's case, generalised: a task with many incoming handoffs,
each with a note of its own, and a task sent back with many comments, read
through the gateway by credentials with every scope, without
``notes:read``, without ``comments:read`` and with neither, at 0, 1, 100,
300 and 3,000 rows (comments up to 300: each is written through the
gateway). Titles are the longest a short field quotes and not ASCII. Each
read is held to the answer's budget on the wire, and a take's context to
its token budget and to the size it declares.

Observed on f4de50aa (its task_context, startup_context and i18n restored
into this tree): ``test_every_read_of_a_task_with_many_incoming_notes``
fails at 300 and 3,000 rows under the two scopes without ``notes:read``
(a take of 300: context 16,892 tokens of 8,000), and ``the notes it may
not read are one line`` fails at every row count past 1. See the round's
commit message for the run.
"""

from __future__ import annotations

import math
import uuid
from typing import Any

import pytest
from sqlalchemy import String, cast, select
from test_task_read_budget import (  # type: ignore[import-not-found]
    _agent,
    _call,
    _contract,
)
from test_verify_0fa73a5c_r3 import _days, _short_handoff  # type: ignore[import-not-found]
from test_verify_0fa73a5c_r4 import _sent_back  # type: ignore[import-not-found]
from test_verify_attribution_r3 import _project  # type: ignore[import-not-found]

from mycelium_core.db import tenant_session
from mycelium_core.models.note import Note, NoteKind
from mycelium_core.models.note_tag import NoteTag
from mycelium_core.models.task import Task
from mycelium_core.models.task_handoff import HandoffStatus, TaskHandoff
from mycelium_core.services import notes as notes_svc
from mycelium_core.services import tasks as tasks_svc
from mycelium_core.services.billing import BYTES_PER_TOKEN
from mycelium_core.services.quoting import SHORT_MAX_CHARS
from mycelium_mcp import read_budget
from mycelium_mcp.gateway import _wire, execute_tool
from mycelium_mcp.server import _PRINCIPAL, _PRINCIPAL_SCOPE

BUDGET = read_budget.READ_BUDGET_BYTES
ENVELOPE = read_budget.ANSWER_ENVELOPE_BYTES
# The longest title a task takes (300 characters), in characters whose escape
# is longest on the wire.
WIDE = ("漢字かな한글\U0001f344" * SHORT_MAX_CHARS)[:300]
SCOPES: dict[str, list[str] | None] = {
    "all": None,
    "no-notes": ["tasks:read", "tasks:write", "comments:read", "memory:read"],
    "no-comments": ["tasks:read", "tasks:write", "notes:read", "memory:read"],
    "neither": ["tasks:read", "tasks:write"],
}


def _wire_bytes(out: Any) -> int:
    return len(_wire(out).text.encode())


async def _as(scope: list[str] | None, name: str, **arguments: Any) -> Any:
    reset = _PRINCIPAL_SCOPE.set(scope)
    try:
        out = await execute_tool(name=name, arguments=arguments)
    finally:
        _PRINCIPAL_SCOPE.reset(reset)
    assert not (isinstance(out, dict) and "error" in out), out
    return out


def _held(read: str, out: Any, sizes: list[str]) -> None:
    size = _wire_bytes(out)
    sizes.append(f"{read} {size}")
    assert size <= BUDGET + ENVELOPE, (read, size)
    context = out.get("context") if isinstance(out, dict) else None
    if context is not None:
        declared = math.ceil(context["budget_tokens"] * BYTES_PER_TOKEN) + 1_000
        sizes.append(f"tokens {context['tokens']}/{context['budget_tokens']}")
        assert context["tokens"] <= context["budget_tokens"], (read, context["tokens"])
        assert _wire_bytes(context) <= declared, (read, _wire_bytes(context))


def _one_line_for_unread(context: dict[str, Any], unread: int) -> None:
    """The notes a credential may not read are one line counting them, or
    counted by the line that stands for their section or for all."""
    incoming = [o for o in context["omitted"] if o["section"] == "incoming"]
    scope = [o for o in incoming if o["reason"] == "scope"]
    whole = [
        o
        for o in context["omitted"]
        if o["reason"] == "listed_all" or (o["reason"] == "listed_section" and o in incoming)
    ]
    if whole:
        assert not scope and whole[0]["count"] >= unread
        return
    assert len(scope) == 1, scope[:3]
    assert scope[0]["count"] == unread
    assert scope[0]["ask"].startswith("task_handoffs_list(")


async def _many_incoming(count: int) -> tuple[str, str, str]:
    """A task of a project with ``count`` pending incoming handoffs, each
    with a note of its own, from predecessors with long titles. Returns the
    task, its project and the state it is pulled from."""
    user, org, _token = _PRINCIPAL.get()
    project, states = await _project(org, user, station=False)
    made = await _call("create_task", title=WIDE, description="short", tag_ids=[str(project)])
    await _contract(made["id"])
    async with tenant_session(str(org), str(user)) as s:
        # The answers name the task by its short id.
        full = (
            await s.execute(select(Task.id).where(cast(Task.id, String).startswith(made["id"])))
        ).scalar_one()
    task = {"id": str(full)}
    async with tenant_session(str(org), str(user)) as s:
        preds = [
            await tasks_svc.create_task(s, org_id=org, actor_id=user, title=title)
            for title in (WIDE, "p" * 300, "up")
        ]
        written = [
            await notes_svc.create_note_for_task(
                s,
                org_id=org,
                actor_id=user,
                task_id=p.id,
                title="artifact",
                text="nota già 漢字 \U0001f344 " * 200,
            )
            for p in preds
        ]
        # Bare notes past the first three: a note of its own for each
        # handoff, which is what made each line a kind of its own.
        bare = [Note(org_id=org, kind=NoteKind.text, title="a") for _ in range(count)]
        s.add_all(bare)
        await s.flush()
        # With the tags a note must carry, those of the notes written above.
        tags = (
            (await s.execute(select(NoteTag.tag_id).where(NoteTag.note_id == written[0].id)))
            .scalars()
            .all()
        )
        s.add_all([NoteTag(org_id=org, note_id=n.id, tag_id=t) for n in bare for t in tags])
        await s.flush()
        notes = [n.id for n in written] + [n.id for n in bare]
        s.add_all(
            [
                TaskHandoff(
                    org_id=org,
                    predecessor_task_id=preds[i % 3].id,
                    successor_task_id=uuid.UUID(task["id"]),
                    message=f"handing over {i} " + "così 漢字 " * 90,
                    artifact_note_id=notes[i],
                    status=HandoffStatus.pending,
                )
                for i in range(count)
            ]
        )
        await s.flush()
    return task["id"], str(project), str(states["queued"])


@pytest.mark.parametrize("scope", list(SCOPES))
@pytest.mark.parametrize("count", [0, 1, 100, 300, 3000])
async def test_every_read_of_a_task_with_many_incoming_notes(count: int, scope: str) -> None:
    """A take by ``task_lease_acquire``, a take by ``task_pull``, ``get_task``
    and ``work_digest``, all under the same credential's scopes."""
    granted = SCOPES[scope]
    sizes: list[str] = []
    async with _agent():
        task_id, project, queued = await _many_incoming(count)
        first = (await _call("worker_open", label="first"))["worker_id"]
        taken = await _as(granted, "task_lease_acquire", task_id=task_id, worker_id=first)
        _held("acquire", taken, sizes)
        if granted is not None and "notes:read" not in granted and count:
            _one_line_for_unread(taken["context"], count)
        await _call("task_handoff_write", **_short_handoff(task_id), worker_id=first)
        await _call("task_lease_release", task_id=task_id, worker_id=first)
        second = (await _call("worker_open", label="second"))["worker_id"]
        pulled = await _as(granted, "task_pull", state_id=queued, worker_id=second, tag_id=project)
        assert pulled["task"]["id"].startswith(task_id[:8]), pulled.get("task")
        _held("pull", pulled, sizes)
        _held("get_task", await _as(granted, "get_task", task_id=task_id), sizes)
        start, end = _days()
        digest = await _as(granted, "work_digest", start_from=start, start_to=end)
        _held("digest", digest, sizes)
    print(f"{count} incoming, scope {scope}: {', '.join(sizes)}")


@pytest.mark.parametrize("count", [0, 1, 100, 300])
async def test_every_read_of_a_task_sent_back_with_many_comments(count: int) -> None:
    """A send-back whose checker wrote ``count`` comments in wide characters,
    taken under each scope by a worker of its own, then ``get_task`` and
    ``work_digest``."""
    comments = [f"reason {i}: " + "perché 漢字 \U0001f344 " * 60 for i in range(count)]
    sizes: list[str] = []
    async with _agent():
        task_id, _ids = await _sent_back(comments)
        for scope, granted in SCOPES.items():
            worker = (await _call("worker_open", label=scope))["worker_id"]
            taken = await _as(granted, "task_lease_acquire", task_id=task_id, worker_id=worker)
            _held(f"acquire[{scope}]", taken, sizes)
            await _call("task_handoff_write", **_short_handoff(task_id), worker_id=worker)
            await _call("task_lease_release", task_id=task_id, worker_id=worker)
            _held(f"get_task[{scope}]", await _as(granted, "get_task", task_id=task_id), sizes)
            start, end = _days()
            _held(
                f"digest[{scope}]",
                await _as(granted, "work_digest", start_from=start, start_to=end),
                sizes,
            )
    print(f"{count} comments: {', '.join(sizes)}")
