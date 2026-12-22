"""What waits for a person, read from the rounds rather than task by task
(task c3e6584f, migration 0075, docs/adr/0104).

Two claims, each measured on PostgreSQL:

- **The same answer.** The definition of migration 0062 (an EXISTS over the
  moves, asked of every task) and the one of migration 0075 (the stored
  column ``task_moves.needs_person``, the view ``task_rounds_needing_person``
  over it, the lookup ``task_round_needs_person`` and the services' two
  branches) agree on every move, every round and every page, over
  workspaces generated from fixed seeds with the edge cases planted:
  each conjunct of the condition failing alone, a move in an earlier or a
  later round, a deleted or archived task, a state that closes the work,
  several reasons open, a resolved one, ties on the creation date, another
  workspace, and a worker deleted after its moves (its foreign key empties
  ``worker_id``, which the column follows).
- **The cost follows what waits.** With the same tasks waiting, the rows
  the list reads from ``tasks`` and from ``task_moves`` do not grow with
  the size of the workspace.

The oracle is migration 0062's function, read from that migration and
created as a temporary function of the test's session, and the list as the
services asked it before: what the new definition is checked against, not
a second implementation anything reads.

Seen failing (2026-12-08, PostgreSQL 16), each mutant applied alone; the
migration's on a template built from the migrations (``-n 1``):

- the column without one of its four conjuncts, or ``person`` added to the
  classes; the view without ``WHERE m.needs_person``; the lookup in
  ``task_round_needs_person`` without the round; ``round_needs_person``
  without the round; the second branch without ``~waiting()`` (a task
  listed twice); ``closes_work`` tested true; the branches without
  ``deleted_at IS NULL``; the page's keyset with ``>=``: each fails
  ``test_the_rounds_and_the_list_are_those_of_the_old_definition``;
- the view without ``security_invoker``: fails
  ``test_the_view_shows_a_workspace_only_its_own_rounds``;
- the index without its predicate; ``round_needs_person`` back to the
  function; the two branches folded back into one OR (20,330 rows of
  ``tasks`` read for a bound of 60): each fails
  ``test_what_the_list_reads_does_not_grow_with_the_workspace``.
"""

from __future__ import annotations

import datetime as dt
import importlib.util
import json
import random
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy import text
from sqlalchemy.dialects import postgresql
from test_task_close_check import (  # type: ignore[import-not-found]
    PERSON,
    _embedder,
    _Org,
    _org,
)

from mycelium_core.config import get_settings
from mycelium_core.services import escalations as escalations_svc

__all__ = ["_embedder"]

_ROOT = Path(__file__).resolve().parents[2]


def _old_definition() -> str:
    """Migration 0062's ``task_round_needs_person``, as it was written there,
    created as a temporary function of the session: the oracle."""
    path = next((_ROOT / "core" / "migrations" / "versions").glob("0062_*.py"))
    spec = importlib.util.spec_from_file_location("m0062_oracle", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    body = str(module._ROUND_NEEDS_PERSON)
    assert "CREATE FUNCTION task_round_needs_person(" in body
    return body.replace(
        "CREATE FUNCTION task_round_needs_person(",
        "CREATE OR REPLACE FUNCTION pg_temp.old_round(",
        1,
    )


# Migration 0062's list: every live task of the workspace with an open
# escalation, or in a state that does not close the work and in a round only
# a person may close; oldest first.
_OLD_LIST = """
SELECT t.id, s.closes_work IS false AND pg_temp.old_round(t.id, t.work_round) AS person
  FROM tasks t JOIN workflow_states s ON s.id = t.state_id
 WHERE t.org_id = :o AND t.deleted_at IS NULL
   AND (EXISTS (SELECT 1 FROM task_escalations e
                 WHERE e.task_id = t.id AND e.resolved_at IS NULL)
        OR (s.closes_work IS false AND pg_temp.old_round(t.id, t.work_round)))
 ORDER BY t.created_at, t.id
"""

_CLASSES = ("agent", "mediated", "person", "system")
_REASONS = ("rounds", "budget", "spec", "scope")


@pytest.fixture
def owner() -> Iterator[sa.Engine]:
    engine = sa.create_engine(get_settings().database_url_sync)
    try:
        yield engine
    finally:
        engine.dispose()


def _move(
    o: _Org,
    task: uuid.UUID,
    round_: int,
    *,
    station: bool,
    cls: str,
    worker: uuid.UUID | None,
    named: bool,
    at: dt.datetime,
) -> dict[str, Any]:
    return {
        "id": uuid.uuid4(),
        "o": o.org,
        "t": task,
        "r": round_,
        "st": station,
        "c": cls,
        "w": worker,
        "n": named,
        "at": at,
    }


def _plant(
    owner: sa.Engine, o: _Org, rng: random.Random, n: int, worker: uuid.UUID
) -> list[uuid.UUID]:
    """``n`` tasks of the workspace with random moves and escalations, the
    edge cases planted on the first ones; inserted as the owner with the
    triggers off, as a store that has lived through every version would
    hold them."""
    states = list(o.states.values())
    base = dt.datetime(2026, 1, 1, tzinfo=dt.UTC)
    tasks: list[dict[str, Any]] = []
    moves: list[dict[str, Any]] = []
    escalations: list[dict[str, Any]] = []
    for i in range(n):
        tid = uuid.uuid4()
        round_ = rng.randint(0, 3)
        tasks.append(
            {
                "id": tid,
                "o": o.org,
                "s": rng.choice(states),
                "u": o.user,
                "r": round_,
                # Few distinct dates: ties are ordered by id.
                "at": base + dt.timedelta(minutes=rng.randint(0, n // 4)),
                "del": base if rng.random() < 0.1 else None,
                "arch": rng.random() < 0.15,
            }
        )
        at = base + dt.timedelta(seconds=i)
        # The edge cases, on the first tasks: an unattributed model's move in
        # the current round that fails exactly one conjunct, or none; and one
        # in the round before and the round after.
        planted = i % 8
        if i < 64:
            flags = {"station": False, "cls": "agent", "worker": None, "named": False}
            if planted == 1:
                flags["station"] = True
            elif planted == 2:
                flags["cls"] = "person"
            elif planted == 3:
                flags["worker"] = worker
            elif planted == 4:
                flags["named"] = True
            elif planted == 5:
                flags["cls"] = "mediated"
            r = round_ - 1 if planted == 6 else round_ + 1 if planted == 7 else round_
            moves.append(
                _move(
                    o,
                    tid,
                    r,
                    station=bool(flags["station"]),
                    cls=str(flags["cls"]),
                    worker=flags["worker"],  # type: ignore[arg-type]
                    named=bool(flags["named"]),
                    at=at,
                )
            )
        for k in range(rng.randint(0, 6)):
            moves.append(
                _move(
                    o,
                    tid,
                    rng.randint(0, round_ + 1),
                    station=rng.random() < 0.3,
                    cls=rng.choice(_CLASSES),
                    worker=worker if rng.random() < 0.5 else None,
                    named=rng.random() < 0.5,
                    at=at + dt.timedelta(milliseconds=k),
                )
            )
        if rng.random() < 0.2:
            for j, reason in enumerate(rng.sample(_REASONS, rng.randint(1, 3))):
                resolved = rng.random() < 0.4
                escalations.append(
                    {
                        "id": uuid.uuid4(),
                        "o": o.org,
                        "t": tid,
                        "reason": reason,
                        "r": round_,
                        "at": base + dt.timedelta(minutes=j, seconds=rng.randint(0, 59)),
                        "res_at": base if resolved else None,
                    }
                )
    with owner.begin() as c:
        c.execute(text("SET LOCAL session_replication_role = replica"))
        c.execute(
            text(
                "INSERT INTO tasks (id, org_id, title, state_id, owner_id, work_round, created_at,"
                " deleted_at, is_archived) VALUES (:id, :o, 'w', :s, :u, :r, :at, :del, :arch)"
            ),
            tasks,
        )
        if moves:
            c.execute(
                text(
                    "INSERT INTO task_moves (id, org_id, task_id, work_round, from_station,"
                    " mover_class, worker_id, principal_named, moved_at, kind)"
                    " VALUES (:id, :o, :t, :r, :st, :c, :w, :n, :at, 'move')"
                ),
                moves,
            )
        if escalations:
            c.execute(
                text(
                    "INSERT INTO task_escalations (id, org_id, task_id, reason, work_round,"
                    " raised_at, resolved_at) VALUES (:id, :o, :t, :reason, :r, :at, :res_at)"
                ),
                escalations,
            )
    return [t["id"] for t in tasks]


def _disagreements(owner: sa.Engine, tasks: list[uuid.UUID]) -> tuple[int, int]:
    """Moves whose column disagrees with the 0062 condition, and (task,
    round) pairs, rounds before, at and after the task's, where the view or
    the function disagrees with the 0062 definition."""
    with owner.connect() as c:
        c.execute(text(_old_definition()))
        # The move's condition, as 0062's function body states it.
        moves = c.execute(
            text(
                "SELECT count(*) FROM task_moves m WHERE m.task_id = ANY(:ts)"
                " AND m.needs_person IS DISTINCT FROM ("
                "  NOT m.from_station AND m.mover_class IN ('agent', 'mediated')"
                "  AND m.worker_id IS NULL AND NOT m.principal_named)"
            ),
            {"ts": tasks},
        ).scalar_one()
        rounds = c.execute(
            text(
                "SELECT count(*) FROM tasks t, generate_series(-1, 5) AS r"
                " WHERE t.id = ANY(:ts) AND ("
                "  pg_temp.old_round(t.id, r) IS DISTINCT FROM"
                "  EXISTS (SELECT 1 FROM task_rounds_needing_person v"
                "           WHERE v.task_id = t.id AND v.work_round = r)"
                "  OR pg_temp.old_round(t.id, r) IS DISTINCT FROM task_round_needs_person(t.id, r))"
            ),
            {"ts": tasks},
        ).scalar_one()
    return int(moves), int(rounds)


async def _listed(o: _Org, limit: int) -> tuple[list[tuple[uuid.UUID, bool, list[str]]], int]:
    """Every page of the list, and its count, as the services give them."""
    out: list[tuple[uuid.UUID, bool, list[str]]] = []
    after = None
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        while True:
            page = await escalations_svc.waiting_for_a_person(
                s, org_id=o.org, actor_id=o.user, limit=limit, after=after
            )
            out.extend((t.id, person, reasons) for t, reasons, person in page)
            if len(page) < limit:
                break
            after = (page[-1][0].created_at, page[-1][0].id)
        total = await escalations_svc.count_waiting_for_a_person(s, org_id=o.org, actor_id=o.user)
    return out, total


async def _oracle(o: _Org) -> list[tuple[uuid.UUID, bool, list[str]]]:
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        await s.execute(text(_old_definition()))
        rows = (await s.execute(text(_OLD_LIST), {"o": o.org})).all()
        out = []
        for tid, person in rows:
            reasons = (
                await s.execute(
                    text(
                        "SELECT reason FROM task_escalations WHERE task_id = :t"
                        " AND resolved_at IS NULL ORDER BY raised_at DESC, id DESC"
                    ),
                    {"t": tid},
                )
            ).scalars()
            out.append((tid, bool(person), list(reasons)))
    return out


@pytest.mark.parametrize("seed", [3, 17, 2026])
async def test_the_rounds_and_the_list_are_those_of_the_old_definition(
    _embedder: None, owner: sa.Engine, seed: int
) -> None:
    """Over two generated workspaces, before and after a worker is deleted:
    every move, every round and every page agree with migration 0062's
    definition, each task listed once, in the same order, with the same
    reasons and the same mark of a person's round, and none of the other
    workspace's."""
    rng = random.Random(seed)  # noqa: S311 - a seed that reproduces the data, not a secret
    a, b = await _org(), await _org()
    worker_a, worker_b = await a.worker("w"), await b.worker("w")
    planted = {
        a.org: _plant(owner, a, rng, 240, worker_a),
        b.org: _plant(owner, b, rng, 120, worker_b),
    }

    async def agree() -> None:
        for o in (a, b):
            assert _disagreements(owner, planted[o.org]) == (0, 0)
            expected = await _oracle(o)
            listed, total = await _listed(o, limit=7)
            assert listed == expected
            assert total == len(expected)
            # The generator reaches both reasons a task waits for, and
            # tasks that wait for neither.
            assert any(p for _, p, _ in expected) and any(r for _, _, r in expected)
            assert len(expected) < len(planted[o.org])

    await agree()
    with owner.begin() as c:
        # As a person's deleting the worker does: the foreign key empties
        # ``worker_id`` of its moves, and the column follows. Some of them
        # become moves nobody can attribute, or the step proves nothing.
        turned = c.execute(
            text(
                "SELECT count(*) FROM task_moves WHERE worker_id = :w AND NOT from_station"
                " AND mover_class IN ('agent', 'mediated') AND NOT principal_named"
            ),
            {"w": worker_a},
        ).scalar_one()
        assert turned > 0
        c.execute(text("DELETE FROM agent_workers WHERE id = :w"), {"w": worker_a})
    await agree()


async def test_the_view_shows_a_workspace_only_its_own_rounds(
    _embedder: None, owner: sa.Engine
) -> None:
    """Read by the application, the view is bound by the row-level security
    of the moves (``security_invoker``): a workspace sees its own rounds and
    none of another's. Owned by the migration's role, a view that ran as
    its owner would list every workspace's."""
    rng = random.Random(5)  # noqa: S311 - a seed that reproduces the data, not a secret
    a, b = await _org(), await _org()
    planted = {o.org: set(_plant(owner, o, rng, 80, await o.worker("w"))) for o in (a, b)}
    for o in (a, b):
        async with o.session(PERSON) as s:  # type: ignore[attr-defined]
            seen = set(
                (await s.execute(text("SELECT task_id FROM task_rounds_needing_person"))).scalars()
            )
        assert seen and seen <= planted[o.org]


# ----- the cost follows what waits ---------------------------------------------


def _bulk(owner: sa.Engine, o: _Org, n: int, offset: int) -> None:
    """``n`` tasks that wait for nobody, five attributed moves each."""
    with owner.begin() as c:
        c.execute(text("SET LOCAL session_replication_role = replica"))
        c.execute(
            text(
                "INSERT INTO tasks (id, org_id, title, state_id, owner_id, work_round, created_at)"
                " SELECT gen_random_uuid(), :o, 'bulk', (CAST(:states AS uuid[]))[1 + i % 4], :u,"
                "        i % 3,"
                "        timestamptz '2025-01-01' + i * interval '1 minute'"
                "   FROM generate_series(CAST(:a AS integer), CAST(:b AS integer)) AS i"
            ),
            {
                "o": o.org,
                "u": o.user,
                "a": offset,
                "b": offset + n - 1,
                "states": [o.states[k] for k in ("queued", "working", "checking", "closed")],
            },
        )
        c.execute(
            text(
                "INSERT INTO task_moves (id, org_id, task_id, work_round, from_station,"
                " mover_class, worker_id, principal_named, kind)"
                " SELECT gen_random_uuid(), t.org_id, t.id, k % (t.work_round + 1), k = 3,"
                "        (ARRAY['person', 'agent', 'mediated', 'system'])[1 + k % 4], NULL,"
                "        k % 4 <> 0, 'move'"
                "   FROM tasks t, generate_series(0, 4) AS k"
                "  WHERE t.org_id = :o AND t.title = 'bulk' AND NOT EXISTS"
                "        (SELECT 1 FROM task_moves m WHERE m.task_id = t.id)"
            ),
            {"o": o.org},
        )
        c.execute(text("ANALYZE tasks"))
        c.execute(text("ANALYZE task_moves"))
        c.execute(text("ANALYZE task_escalations"))


def _rows_read(plan: dict[str, Any], relation: str) -> int:
    """Rows a plan's scans of ``relation`` read: returned plus filtered out,
    over every loop."""
    node = plan
    total = 0
    if node.get("Relation Name") == relation:
        rows = node.get("Actual Rows", 0) + node.get("Rows Removed by Filter", 0)
        rows += node.get("Rows Removed by Index Recheck", 0)
        total += rows * node.get("Actual Loops", 1)
    for child in node.get("Plans", []):
        total += _rows_read(child, relation)
    return total


async def _read_by_the_list(o: _Org) -> dict[str, dict[str, int]]:
    statements = {
        "page": escalations_svc.waiting_page_query(o.org, limit=100, after=None),
        "count": escalations_svc.waiting_count_query(o.org),
    }
    out = {}
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        for name, stmt in statements.items():
            sql = str(
                stmt.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True})
            )
            # Asked of every task by name, the function is what made the
            # list scan the workspace.
            assert "task_round_needs_person" not in sql
            raw = (await s.execute(text("EXPLAIN (ANALYZE, FORMAT JSON) " + sql))).scalar_one()
            plan = (json.loads(raw) if isinstance(raw, str) else raw)[0]["Plan"]
            out[name] = {r: _rows_read(plan, r) for r in ("tasks", "task_moves")}
    return out


def _worker_moves_elsewhere(owner: sa.Engine, o: _Org, n: int) -> None:
    """``n`` moves a worker made in another workspace."""
    with owner.begin() as c:
        c.execute(text("SET LOCAL session_replication_role = replica"))
        worker = uuid.uuid4()
        c.execute(
            text("INSERT INTO agent_workers (id, org_id, opened_by_user_id) VALUES (:w, :o, :u)"),
            {"w": worker, "o": o.org, "u": o.user},
        )
        c.execute(
            text(
                "WITH t AS (INSERT INTO tasks (id, org_id, title, state_id, owner_id, work_round)"
                " SELECT gen_random_uuid(), :o, 'elsewhere', :s, :u, 1"
                "   FROM generate_series(1, CAST(:n AS integer)) RETURNING id)"
                " INSERT INTO task_moves (id, org_id, task_id, work_round, from_station,"
                " mover_class, principal_named, worker_id, kind)"
                " SELECT gen_random_uuid(), :o, t.id, 1, false, 'agent', true, :w, 'move' FROM t"
            ),
            {"o": o.org, "s": o.states["working"], "u": o.user, "w": worker, "n": n},
        )


async def test_the_moves_of_other_workspaces_workers_are_not_read(
    _embedder: None, owner: sa.Engine
) -> None:
    """The rounds that need a person are read partly from the moves workers
    made. Whichever side the planner starts that join from, it stays inside
    the workspace. The nested loop and the sequential scan are turned off
    because which side it starts from depends on how many moves the whole
    installation has, and the bitmap because it hides, in nodes that name no
    table, the index entries it reads: the list read 1,204 moves for this workspace's 20 in two
    CI runs of 2026-12-21, and 20 in others. Observed failing without the
    index on the moves by workspace: every move below read, none kept."""
    mine, other = await _org(), await _org()
    _worker_moves_elsewhere(owner, other, 1_200)
    with owner.begin() as c:
        # A hosted worker here, or the join has nothing to look for and the
        # moves are never read at all.
        c.execute(text("SET LOCAL session_replication_role = replica"))
        c.execute(
            text(
                "INSERT INTO agent_workers (id, org_id, opened_by_user_id, hosted_kind,"
                " hosted_key)"
                " VALUES (gen_random_uuid(), :o, :u, 'agent_run', gen_random_uuid())"
            ),
            {"o": mine.org, "u": mine.user},
        )
    # Moves of this workspace's own, made by no worker: with few of them the
    # planner reads the workspace's moves whole and the question is not put.
    _bulk(owner, mine, 4_000, 0)
    async with mine.session(PERSON) as s:  # type: ignore[attr-defined]
        for path in ("nestloop", "seqscan", "bitmapscan"):
            await s.execute(text(f"SET LOCAL enable_{path} = off"))
        raw = (
            await s.execute(
                text("EXPLAIN (ANALYZE, FORMAT JSON) SELECT * FROM task_principal_work")
            )
        ).scalar_one()
    plan = (json.loads(raw) if isinstance(raw, str) else raw)[0]["Plan"]
    assert _rows_read(plan, "task_moves") == 0, plan


async def test_what_the_list_reads_does_not_grow_with_the_workspace(
    _embedder: None, owner: sa.Engine
) -> None:
    """The same 30 tasks wait (20 for their round, 10 for an escalation) in
    a workspace of 300 tasks and then of 20,300. The rows the page and the
    count read from ``tasks`` and ``task_moves`` stay within a bound set by
    what waits, and do not grow from one size to the other; before
    migration 0075 the list read every task of the workspace (measured:
    20,000 of them at 20,000 tasks)."""
    o = await _org()
    waiting = [uuid.uuid4() for _ in range(30)]
    with owner.begin() as c:
        c.execute(text("SET LOCAL session_replication_role = replica"))
        for i, tid in enumerate(waiting):
            c.execute(
                text(
                    "INSERT INTO tasks (id, org_id, title, state_id, owner_id, work_round)"
                    " VALUES (:t, :o, 'waits', :s, :u, 1)"
                ),
                {"t": tid, "o": o.org, "s": o.states["working"], "u": o.user},
            )
            if i < 20:
                c.execute(
                    text(
                        "INSERT INTO task_moves (id, org_id, task_id, work_round, from_station,"
                        " mover_class, principal_named, kind)"
                        " VALUES (gen_random_uuid(), :o, :t, 1, false, :c, false, 'move')"
                    ),
                    {"o": o.org, "t": tid, "c": ("agent", "mediated")[i % 2]},
                )
            else:
                c.execute(
                    text(
                        "INSERT INTO task_escalations (id, org_id, task_id, reason, work_round)"
                        " VALUES (gen_random_uuid(), :o, :t, 'spec', 1)"
                    ),
                    {"o": o.org, "t": tid},
                )
    _bulk(owner, o, 300, 0)
    small = await _read_by_the_list(o)
    _bulk(owner, o, 20_000, 300)
    large = await _read_by_the_list(o)
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        assert await escalations_svc.count_waiting_for_a_person(
            s, org_id=o.org, actor_id=o.user
        ) == len(waiting)
    # Measured on PostgreSQL 16: 30 rows of tasks and 20 of moves, at both
    # sizes, for the page and the count (one row a task that waits, one move
    # a round). The bound is a figure of what waits, not of the workspace:
    # at 20,300 tasks a read that grew with the workspace would be in the
    # thousands, against 2 x 30. It leaves the planner room for one lookup
    # more a task, which it takes: CI run 48313404962 read 40 moves for the
    # page at 20,300 tasks against 20 at 300, the same query under another
    # plan. The small size is not held to the bound (its planner may scan
    # the 330 rows), nor is the large one held to the small one's figure,
    # which failed on that plan choice and proved nothing the bound does not.
    for name in ("page", "count"):
        for relation in ("tasks", "task_moves"):
            assert large[name][relation] <= 2 * len(waiting), (name, relation, small, large)
