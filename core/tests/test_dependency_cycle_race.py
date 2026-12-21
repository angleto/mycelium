"""Two dependency additions at the same time cannot close a cycle (task 10cad1bb).

``add_dependency`` reads the workspace's graph, looks for a walk from the
successor back to the predecessor, and inserts. The check is exactly the
precondition that keeps the graph acyclic (theory/Deps.sym, ``ADD_KEEPS``),
but before this fix nothing serialised the read and the insert: two
additions that read the same graph each found no walk back and together
closed a cycle (``CONCURRENT_ADDS_BREAK``).

The interleaving: the first transaction adds a -> b and stays open; the
second, in its own session, adds b -> a. Against the code before the fix the
second read the graph without the uncommitted edge, inserted, and both
committed: ``test_concurrent_opposite_additions_leave_no_cycle`` fails there
on its assertion that the second was refused, with both edges in the table.
With the fix the second waits on the workspace's lock until the first
commits, then sees a -> b and is refused.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Iterator

import pytest
from _fake_embedder import FakeEmbedder
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core.db import admin_session, tenant_session
from mycelium_core.embedder import set_embedder_override
from mycelium_core.errors import DomainError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.dependency import DependencyType, TaskDependency
from mycelium_core.services import dependencies as dep_svc
from mycelium_core.services import tasks as tasks_svc
from mycelium_core.services.auth import signup


@pytest.fixture(autouse=True)
def _embedder() -> Iterator[None]:
    set_embedder_override(FakeEmbedder)
    try:
        yield
    finally:
        set_embedder_override(None)


async def _workspace_with_two_tasks() -> tuple[uuid.UUID, uuid.UUID, uuid.UUID, uuid.UUID]:
    async with admin_session() as s:
        r = await signup(
            s,
            email=f"{uuid.uuid4().hex[:10]}@example.test",
            password="pw-strong-123",
            org_name="DEPRACE",
        )
    async with tenant_session(str(r.org_id), str(r.user_id)) as s:
        a = await tasks_svc.create_task(s, org_id=r.org_id, actor_id=r.user_id, title="a")
        b = await tasks_svc.create_task(s, org_id=r.org_id, actor_id=r.user_id, title="b")
    return r.org_id, r.user_id, a.id, b.id


async def _pid(s: AsyncSession) -> int:
    return int((await s.execute(text("SELECT pg_backend_pid()"))).scalar_one())


async def _waits_on(blocker: int) -> bool:
    async with admin_session() as s:
        n = (
            await s.execute(
                text(
                    "SELECT count(*) FROM pg_stat_activity "
                    "WHERE wait_event_type = 'Lock' AND :blocker = ANY(pg_blocking_pids(pid))"
                ),
                {"blocker": blocker},
            )
        ).scalar_one()
    return int(n) > 0


async def test_concurrent_opposite_additions_leave_no_cycle() -> None:
    org, user, a, b = await _workspace_with_two_tasks()

    async def second() -> TaskDependency:
        async with tenant_session(str(org), str(user)) as s:
            return await dep_svc.add_dependency(
                s,
                org_id=org,
                actor_id=user,
                predecessor_id=b,
                successor_id=a,
                type=DependencyType.FS,
                reason="the order of the work",
            )

    async with tenant_session(str(org), str(user)) as s:
        await dep_svc.add_dependency(
            s,
            org_id=org,
            actor_id=user,
            predecessor_id=a,
            successor_id=b,
            type=DependencyType.FS,
            reason="the order of the work",
        )
        blocker = await _pid(s)
        pending = asyncio.create_task(second())
        # Hold the first transaction open until the second has either
        # finished (it did not wait: the defect) or is waiting on a lock this
        # one holds (the fix).
        for _ in range(250):
            if pending.done() or await _waits_on(blocker):
                break
            await asyncio.sleep(0.02)
        else:
            pending.cancel()
            pytest.fail("the second addition neither finished nor waited on the first")
    try:
        outcome: object = await pending
    except DomainError as exc:
        outcome = exc

    async with tenant_session(str(org), str(user)) as s:
        edges = set(
            (
                await s.execute(
                    select(TaskDependency.predecessor_id, TaskDependency.successor_id).where(
                        TaskDependency.predecessor_id.in_([a, b])
                    )
                )
            )
            .tuples()
            .all()
        )
    assert edges == {(a, b)}, "both additions committed: the graph has the cycle a -> b -> a"
    assert isinstance(outcome, DomainError)
    assert outcome.code == MessageCode.DEPENDENCY_CYCLE
