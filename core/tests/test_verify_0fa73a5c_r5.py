"""Sixth non-author check of the read budget on task texts (task 0fa73a5c,
round 5), through the gateway, on db88ce06.

The person's decision for the round: every MCP read within the budget,
whatever the number of rows. The rows attacked here are the ones the round's
own bound tests do not vary: the waits a task is held back by, the
checklist, the steps of a round, and the handoffs read by the call a take
names for them.

Observed on db88ce06, in bytes on the wire against 24,000 + 8,000:
``get_task`` and ``task_lease_acquire`` fail at 300 waits (67,199 for
``get_task``; 97,313 for a take with 300 incoming handoffs beside them, its
context 15,994) and ``get_task`` at 40 waits written through
``add_dependency`` with long titles and reasons (41,261);
``task_handoffs_list`` fails at 100 handoffs (153,891) and
``list_checklist`` at 300 items (58,581). A checklist of 1,000 items leaves
533 out of the context and names ``get_task``, which carries no checklist;
steps with no outcome past the budget are named by an empty call. The
sections combined, with 600 incoming handoffs, hold every budget from 500
tokens up in both languages.
"""

from __future__ import annotations

import datetime as dt
import json
import time
import uuid

import pytest
from sqlalchemy import insert, select, update
from test_read_budget_inventory import _answers  # type: ignore[import-not-found]
from test_task_context_reads_bound import (  # type: ignore[import-not-found]
    _many_incoming,
    _wire_bytes,
)
from test_task_read_budget import _agent, _call  # type: ignore[import-not-found]

from mycelium_core.db import tenant_session
from mycelium_core.models.api_idempotency import ApiIdempotency
from mycelium_core.models.dependency import DependencyType, TaskDependency
from mycelium_core.models.task import Task
from mycelium_core.models.task_checklist_item import TaskChecklistItem
from mycelium_core.models.task_tag import TaskTag
from mycelium_core.models.user import User
from mycelium_core.services import task_context as context_svc
from mycelium_core.services import tasks as tasks_svc
from mycelium_mcp import read_budget
from mycelium_mcp.server import _PRINCIPAL

LIMIT = read_budget.READ_BUDGET_BYTES + read_budget.ANSWER_ENVELOPE_BYTES


async def _waits(task_id: str, count: int) -> None:
    """``count`` tasks ``task_id`` waits for, each with a short title."""
    user, org, _token = _PRINCIPAL.get()
    async with tenant_session(str(org), str(user)) as s:
        one = await tasks_svc.create_task(s, org_id=org, actor_id=user, title="predecessor")
        row = {c.name: getattr(one, c.name) for c in Task.__table__.columns if not c.computed}
        rows = [{**row, "id": uuid.uuid4(), "title": f"predecessor {i}"} for i in range(count)]
        await s.execute(insert(Task.__table__), rows)
        tags = (
            (await s.execute(select(TaskTag.tag_id).where(TaskTag.task_id == one.id)))
            .scalars()
            .all()
        )
        s.add_all([TaskTag(org_id=org, task_id=r["id"], tag_id=t) for r in rows for t in tags])
        await s.flush()
        s.add_all(
            [
                TaskDependency(
                    org_id=org,
                    predecessor_id=r["id"],
                    successor_id=uuid.UUID(task_id),
                    type=DependencyType.FS,
                    reason="needs its result",
                )
                for r in rows
            ]
        )


async def _items(task_id: str, count: int) -> list[str]:
    user, org, _token = _PRINCIPAL.get()
    texts = [f"item {i}: something short to do" for i in range(count)]
    async with tenant_session(str(org), str(user)) as s:
        s.add_all(
            [
                TaskChecklistItem(org_id=org, task_id=uuid.UUID(task_id), text=t, position=i)
                for i, t in enumerate(texts)
            ]
        )
    return texts


async def _steps(task_id: str, count: int, *, answered: bool) -> None:
    user, org, _token = _PRINCIPAL.get()
    async with tenant_session(str(org), str(user)) as s:
        s.add_all(
            [
                ApiIdempotency(
                    org_id=org,
                    actor_id=user,
                    endpoint="add_comment",
                    idempotency_key=f"task:{task_id}:round:0:step:s{i}:call:0",
                    task_id=uuid.UUID(task_id),
                    check_round=0,
                    request_hash=b"x" * 32,
                    response_snapshot={"ok": True} if answered else None,
                )
                for i in range(count)
            ]
        )


async def _worker(label: str) -> str:
    return str((await _call("worker_open", label=label))["worker_id"])


@pytest.mark.parametrize("read", ["get_task", "get_task_full", "task_lease_acquire"])
@pytest.mark.parametrize("count", [1, 100, 300])
async def test_a_task_that_waits_for_many_is_read_within_the_budget(count: int, read: str) -> None:
    async with _agent():
        task_id, _project, _queued = await _many_incoming(0)
        await _waits(task_id, count)
        if read == "task_lease_acquire":
            out = await _call(read, task_id=task_id, worker_id=await _worker("w"))
        else:
            out = await _call("get_task", task_id=task_id, full_description=read != "get_task")
        assert len(out["held_back_by"]) == count
    size = _wire_bytes(out)
    print(f"{read}, {count} waits: {size} bytes, context {_wire_bytes(out.get('context', {}))}")
    assert size <= LIMIT, (read, count, size)


async def test_forty_waits_set_through_the_tool_are_read_within_the_budget() -> None:
    """The same rows written as an agent writes them, with a title and a
    reason of the lengths the hub admits."""
    async with _agent():
        task = await _call("create_task", title="waiting", description="short")
        for i in range(40):
            before = await _call("create_task", title=f"{i} " + "t" * 290)
            await _call(
                "add_dependency",
                predecessor_id=before["id"],
                successor_id=task["id"],
                type="FS",
                reason="r" * 500,
            )
        out = await _call("get_task", task_id=task["id"])
    size = _wire_bytes(out)
    print(f"40 waits through add_dependency: get_task {size} bytes")
    assert size <= LIMIT, size


@pytest.mark.parametrize("count", [1, 100, 300])
async def test_the_call_a_take_names_for_handoffs_answers_within_the_budget(count: int) -> None:
    async with _agent():
        task_id, _project, _queued = await _many_incoming(count)
        out = await _call("task_handoffs_list", task_id=task_id)
    size = _wire_bytes(out)
    print(f"task_handoffs_list, {count} handoffs: {size} bytes")
    assert size <= LIMIT, (count, size)


@pytest.mark.parametrize("count", [1, 300])
async def test_a_checklist_is_read_within_the_budget(count: int) -> None:
    async with _agent():
        task_id, _project, _queued = await _many_incoming(0)
        await _items(task_id, count)
        out = await _call("list_checklist", task_id=task_id)
    size = _wire_bytes(out)
    print(f"list_checklist, {count} items: {size} bytes")
    assert size <= LIMIT, (count, size)


async def test_the_call_named_for_a_cut_state_returns_what_was_cut() -> None:
    """A checklist too long for the context: the items it leaves out are in
    the answer of the call the omission names.

    As the check wrote it, this called ``get_task`` whatever the omission
    named and looked for the last item lost: 1,000 items are longer than one
    answer may be, so no call could have passed it within the budget. It makes
    the calls the omission names, each read to its end, and looks for every
    item lost."""
    async with _agent():
        task_id, _project, _queued = await _many_incoming(0)
        texts = await _items(task_id, 1_000)
        taken = await _call("task_lease_acquire", task_id=task_id, worker_id=await _worker("w"))
        context = taken["context"]
        lost = [t for t in texts if f'"{t}"' not in context["text"]]
        named = [o["ask"] for o in context["omitted"] if o["section"] == "state"]
        print(f"{len(lost)} of 1000 items left out, named {named}")
        assert lost and named
        got = "".join([await _answers(ask) for ask in named])
    still = [t for t in lost if json.dumps(t) not in got]
    assert not still, (len(still), still[-1], named)


@pytest.mark.parametrize("answered", [False, True])
async def test_every_omission_names_a_call(answered: bool) -> None:
    """Three hundred steps of a round: what the context leaves out of them
    is named by a call, not by an empty one."""
    async with _agent():
        task_id, _project, _queued = await _many_incoming(0)
        await _steps(task_id, 300, answered=answered)
        taken = await _call("task_lease_acquire", task_id=task_id, worker_id=await _worker("w"))
    context = taken["context"]
    print(f"answered={answered}: {context['tokens']} tokens, omitted {context['omitted']}")
    assert all(o.get("ask") or o.get("cursor") for o in context["omitted"]), context["omitted"]


@pytest.mark.parametrize("locale", ["en", "it"])
async def test_every_section_at_once_holds_each_budget(locale: str) -> None:
    """Incoming handoffs, checklist, steps and a long brief together, in
    each language, under scopes from all to the least, at budgets from the
    least to the default. Times each composition."""
    async with _agent():
        user, org, _token = _PRINCIPAL.get()
        task_id, _project, _queued = await _many_incoming(600)
        await _items(task_id, 1_000)
        await _steps(task_id, 200, answered=True)
        await _steps_unknown(task_id, 50)
        async with tenant_session(str(org), str(user)) as s:
            await s.execute(update(User).where(User.id == user).values(language=locale))
            await s.execute(
                update(Task)
                .where(Task.id == uuid.UUID(task_id))
                .values(description="perché 漢字 \U0001f344\n" * 20_000)
            )
        # Every note's body is read for a credential that may read notes, one
        # by one, so that scope is composed at two budgets only.
        for scopes, budgets in (
            (["tasks:read", "tasks:write"], (500, 501, 1_000, 2_000, 8_000)),
            (None, (500, 8_000)),
        ):
            for budget in budgets:
                began = time.monotonic()
                async with tenant_session(str(org), str(user)) as s:
                    got = await context_svc.compose_task_context(
                        s,
                        org_id=org,
                        actor_id=user,
                        task_id=uuid.UUID(task_id),
                        scopes=scopes,
                        budget_tokens=budget,
                    )
                took = time.monotonic() - began
                size = _wire_bytes(got.model_dump(mode="json", exclude_none=True))
                print(
                    f"{locale} {scopes} {budget}: {got.tokens} tokens, {size} B, {took:.1f} s",
                    flush=True,
                )
                assert got.tokens <= budget
                assert size <= got.wire_bound()
                assert context_svc.estimate_tokens(got.one_text()) <= budget


async def _steps_unknown(task_id: str, count: int) -> None:
    user, org, _token = _PRINCIPAL.get()
    async with tenant_session(str(org), str(user)) as s:
        s.add_all(
            [
                ApiIdempotency(
                    org_id=org,
                    actor_id=user,
                    endpoint="add_comment",
                    idempotency_key=f"task:{task_id}:round:0:step:u{i}:call:0",
                    task_id=uuid.UUID(task_id),
                    check_round=0,
                    request_hash=b"x" * 32,
                    created_at=dt.datetime.now(dt.UTC),
                )
                for i in range(count)
            ]
        )
