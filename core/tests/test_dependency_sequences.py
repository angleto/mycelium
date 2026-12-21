"""Any sequence of additions and removals keeps the dependency graph acyclic.

theory/Deps.sym proves it for one step of each operation (``ADD_KEEPS``,
named by ``test_dependency_cycle_race.py``; ``DEL_KEEPS`` here) and then for
every sequence of them from no dependencies (``EVERY_REACHABLE_ACYCLIC``).
These tests run the two operations of ``services/dependencies.py`` against
the database and read the graph back after every step.

What they do not cover: two operations at the same time. That is
``CONCURRENT_ADDS_BREAK`` and its fix, in ``test_dependency_cycle_race.py``.
"""

from __future__ import annotations

import random
import uuid
from collections.abc import Iterator

import pytest
from _fake_embedder import FakeEmbedder
from sqlalchemy import select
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


async def _workspace(n: int) -> tuple[uuid.UUID, uuid.UUID, list[uuid.UUID]]:
    async with admin_session() as s:
        r = await signup(
            s,
            email=f"{uuid.uuid4().hex[:10]}@example.test",
            password="pw-strong-123",
            org_name="DEPSEQ",
        )
    async with tenant_session(str(r.org_id), str(r.user_id)) as s:
        ids = [
            (await tasks_svc.create_task(s, org_id=r.org_id, actor_id=r.user_id, title=f"t{i}")).id
            for i in range(n)
        ]
    return r.org_id, r.user_id, ids


async def _edges(s: AsyncSession) -> dict[tuple[uuid.UUID, uuid.UUID], uuid.UUID]:
    rows = (
        await s.execute(
            select(TaskDependency.predecessor_id, TaskDependency.successor_id, TaskDependency.id)
        )
    ).all()
    return {(p, q): i for p, q, i in rows}


def _has_cycle(edges: set[tuple[uuid.UUID, uuid.UUID]]) -> bool:
    """Depth-first search for a back edge, read from the table, not from the
    service's own adjacency, so a defect there cannot hide itself."""
    succ: dict[uuid.UUID, list[uuid.UUID]] = {}
    for p, q in edges:
        succ.setdefault(p, []).append(q)
    colour: dict[uuid.UUID, int] = {}

    def visit(v: uuid.UUID) -> bool:
        colour[v] = 1
        for w in succ.get(v, []):
            if colour.get(w) == 1 or (w not in colour and visit(w)):
                return True
        colour[v] = 2
        return False

    return any(v not in colour and visit(v) for v in list(succ))


async def test_removing_a_dependency_keeps_the_graph_acyclic_and_frees_its_walk() -> None:
    """Deps.sym, ``DEL_KEEPS``: a removal leaves the graph acyclic, and the
    walk it removed no longer refuses the edge that would have closed a
    cycle through it.

    Observed failing on 2026-12-08 with ``remove_dependency`` deleting
    nothing: the edge c -> a was still refused."""
    org, user, (a, b, c) = await _workspace(3)
    async with tenant_session(str(org), str(user)) as s:
        for p, q in [(a, b), (b, c)]:
            await dep_svc.add_dependency(
                s,
                org_id=org,
                actor_id=user,
                predecessor_id=p,
                successor_id=q,
                type=DependencyType.FS,
                reason="the order of the work",
            )
        with pytest.raises(DomainError) as closing:
            await dep_svc.add_dependency(
                s,
                org_id=org,
                actor_id=user,
                predecessor_id=c,
                successor_id=a,
                type=DependencyType.FS,
                reason="the order of the work",
            )
        assert closing.value.code == MessageCode.DEPENDENCY_CYCLE

        await dep_svc.remove_dependency(
            s, org_id=org, actor_id=user, dependency_id=(await _edges(s))[(b, c)]
        )
        assert not _has_cycle(set(await _edges(s)))
        await dep_svc.add_dependency(
            s,
            org_id=org,
            actor_id=user,
            predecessor_id=c,
            successor_id=a,
            type=DependencyType.FS,
            reason="the order of the work",
        )
        edges = set(await _edges(s))
    assert edges == {(a, b), (c, a)}
    assert not _has_cycle(edges)


@pytest.mark.parametrize("seed", [1, 2, 3])
async def test_any_sequence_of_additions_and_removals_stays_acyclic(seed: int) -> None:
    """Deps.sym, ``EVERY_REACHABLE_ACYCLIC``: from no dependencies, a
    sequence of additions (any pair, either direction, any type) and
    removals leaves the graph acyclic after every step. An addition that
    would close a cycle is refused and changes nothing.

    Observed failing on 2026-12-08, for every seed, with the walk check in
    ``add_dependency`` removed (only p = s still refused).

    Deps.sym, ``ADD_KEEPS``: every addition is a step of the sequence, and
    the graph is read back after it. The same break fails it (2026-12-09,
    every seed; verification of task afe570cd)."""
    rng = random.Random(seed)  # noqa: S311 -- a seeded sequence of operations, not a secret
    org, user, ids = await _workspace(6)
    refused = 0
    async with tenant_session(str(org), str(user)) as s:
        for step in range(60):
            edges = await _edges(s)
            if edges and rng.random() < 0.3:
                # Ordered by the tasks' order of creation: the ids are random,
                # and sorting them would make the seed choose differently on
                # every run.
                pick = rng.choice(sorted(edges, key=lambda e: (ids.index(e[0]), ids.index(e[1]))))
                dep_id = edges[pick]
                await dep_svc.remove_dependency(s, org_id=org, actor_id=user, dependency_id=dep_id)
            else:
                p, q = rng.sample(ids, 2)
                if (p, q) in edges:
                    continue
                try:
                    await dep_svc.add_dependency(
                        s,
                        org_id=org,
                        actor_id=user,
                        predecessor_id=p,
                        successor_id=q,
                        type=rng.choice(list(DependencyType)),
                        reason="the order of the work",
                    )
                except DomainError as exc:
                    assert exc.code == MessageCode.DEPENDENCY_CYCLE
                    assert set(await _edges(s)) == set(edges), "a refused addition wrote"
                    refused += 1
            assert not _has_cycle(set(await _edges(s))), f"cycle after step {step}"
    # The sequence must have tried to close cycles, or it proved nothing.
    assert refused > 0
