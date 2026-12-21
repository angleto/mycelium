"""Who worked on a task is on record, over any sequence (theory/Close.sym).

The close tests check each rule of the record once. These check what the
theory proves about creation and about any sequence of the steps that change
a task's record: a worker takes it, works under its own possession (a
renewal), moves it, gives it back; a person moves it, reopens it, or makes a
state a checking station. After every step the test reads from the database
whether each worker is an author of the round (``round_author``, the clause
the close, the queue and the record of a check all read) and compares it to
the authors the theory names: the workers that held the task, or moved it,
outside a station in this round, and those that handed it, in this round,
into the station it is in now.

The model is the test's own, kept from the steps it takes, so a defect in
the service's reading cannot hide itself. Credentials with no worker are
left to ``test_task_close_check`` (every worker of the same principal is an
author of such work, which a sequence of three workers of one principal
cannot tell apart).
"""

from __future__ import annotations

import random
import uuid
from dataclasses import dataclass, field

import pytest
from sqlalchemy import select
from test_escalation import SENT_BACK, _threshold  # type: ignore[import-not-found]
from test_task_close_check import (  # type: ignore[import-not-found]
    AGENT,
    PERSON,
    _agent_identity,
    _embedder,
    _Org,
    _org,
    _set_verifier,
)
from tests_helpers import host_worker, leave_handoff

from mycelium_core.db import with_actor
from mycelium_core.models.agent_run import AgentRun, AgentRunStatus
from mycelium_core.models.task import Task
from mycelium_core.models.task_lease import LeaseRelease
from mycelium_core.models.task_move import TaskMove
from mycelium_core.models.workflow import WorkflowState
from mycelium_core.services import authorship
from mycelium_core.services import task_leases as leases_svc
from mycelium_core.services import tasks as tasks_svc
from mycelium_core.services import workflow as wf_svc

__all__ = ["_embedder"]

# The arcs of test_task_close_check's workflow that this sequence walks:
# the station, the close out of it, and the person's reopen.
_ARCS = {
    "queued": ["working"],
    "working": ["checking"],
    "checking": ["working", "closed"],
    "closed": ["working"],
}


async def _authors(o: _Org, task_id: uuid.UUID, workers: list[uuid.UUID]) -> set[uuid.UUID]:
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        return {
            w
            for w in workers
            if (
                await s.execute(select(authorship.round_author(w)).where(Task.id == task_id))
            ).scalar_one()
        }


async def _records(o: _Org, task_id: uuid.UUID) -> set[uuid.UUID]:
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        return set(
            (await s.execute(select(TaskMove.id).where(TaskMove.task_id == task_id)))
            .scalars()
            .all()
        )


async def _round(o: _Org, task_id: uuid.UUID) -> int:
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        return (await s.execute(select(Task.work_round).where(Task.id == task_id))).scalar_one()


async def _flag_working(o: _Org, station: bool) -> None:
    """A person makes ``working`` a checking station, or no longer one."""
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        wid = (
            await s.execute(
                select(WorkflowState.workflow_id).where(WorkflowState.id == o.states["working"])
            )
        ).scalar_one()
        states = await wf_svc.get_states(s, wid)
        names = {st.id: st.name for st in states}
        await wf_svc.update_workflow(
            s,
            org_id=o.org,
            actor_id=o.user,
            workflow_id=wid,
            name="stations",
            states=[
                wf_svc.StateEdit(
                    id=st.id,
                    name=st.name,
                    ord=st.ord,
                    is_initial=st.is_initial,
                    is_terminal=st.is_terminal,
                    closes_work=st.closes_work,
                    checks_work=station if st.name == "working" else st.checks_work,
                    close_evidence=st.close_evidence,
                )
                for st in states
            ],
            transitions=[
                (names[t.from_state_id], names[t.to_state_id])
                for t in await wf_svc.list_transitions(s, wid)
            ],
        )


@dataclass
class _Model:
    state: str = "queued"
    round: int = 0
    holder: uuid.UUID | None = None
    stations: set[str] = field(default_factory=lambda: {"checking"})
    # Workers that held or moved the task outside a station, by round.
    worked: dict[int, set[uuid.UUID]] = field(default_factory=dict)
    # Workers that handed it into a station, by round and station.
    handed: dict[tuple[int, str], set[uuid.UUID]] = field(default_factory=dict)

    def authors(self) -> set[uuid.UUID]:
        return self.worked.get(self.round, set()) | self.handed.get((self.round, self.state), set())

    def work(self, k: uuid.UUID) -> None:
        if self.state not in self.stations:
            self.worked.setdefault(self.round, set()).add(k)


async def test_a_new_task_has_no_author_and_no_record(_embedder: None) -> None:
    """theory/Close.sym, ``CREATE_OK``: a task a model creates starts in
    round 0 with nothing on record, so no worker is its author and its round
    does not need a person, whoever created it.

    Observed failing on 2026-12-08 with a trigger, planted for the
    measurement and dropped after it, recording every new task as taken by
    a worker of its workspace: no code path writes such a record, so the
    break had to be planted at the database."""
    o = await _org()
    workers = [await o.worker(f"w{i}") for i in range(2)]
    # The model creates it as a worker of its own (docs/adr/0115), which
    # opening does not make the task's author.
    async with o.session(AGENT, workers[0]) as s:  # type: ignore[attr-defined]
        task_id = (await tasks_svc.create_task(s, org_id=o.org, actor_id=o.user, title="m")).id
    assert await _round(o, task_id) == 0
    assert await _records(o, task_id) == set()
    assert await _authors(o, task_id, workers) == set()
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        needs_person = (
            await s.execute(select(authorship.round_needs_person()).where(Task.id == task_id))
        ).scalar_one()
    assert needs_person is False


@pytest.mark.parametrize("seed", [1, 2, 3])
async def test_any_sequence_keeps_every_worker_that_worked_an_author(
    _embedder: None, seed: int
) -> None:
    """theory/Close.sym, ``RUN_KEEPS``: after every step of a seeded
    sequence the authors the database reads are exactly the workers the
    theory names. Observed failing on 2026-12-08, every seed, with
    trg_task_leases_record_take disabled (a possession leaves no record).

    theory/Close.sym, ``UNDER_KEEPS``: renewals are steps of the sequence,
    and work under one's own possession keeps the holder an author; the same
    break fails it.

    theory/Close.sym, ``MOVED_KEEPS``: a person's moves, the reopen
    included, keep the record of the round. Observed failing on 2026-12-08,
    every seed, with ``reopens`` answering always, so the round moves on
    every move: trg_tasks_round_only_on_reopen refuses the first such move,
    and with that trigger disabled too the authors of the round vanish (two
    seeds; the third fails on the round itself, at a step where no worker
    had worked yet).

    theory/Close.sym, ``SAMEBUT_KEEPS``: a person makes ``working`` a
    station and back, which changes no record: work done outside a station
    stays work. Observed failing on 2026-12-08, every seed, with
    ``round_author`` reading whether the state a take was made in is a
    station now, instead of what it was then. The two other steps of the
    lemma are in the sequence too (verification of task afe570cd): a person
    or a model names an agent as the verifier, or nobody, and a person takes
    the task from their own session and gives it back. Observed failing on
    2026-12-09 with ``round_author`` reading a take that names no principal,
    a person's own, as every worker's (seed 2 only: seeds 1 and 3 pass
    under that break); and, every seed, with ``set_verifier`` ending the
    possession it found.

    theory/Close.sym, ``RECORDED_MOVE_KEEPS``, for a model's move under its
    worker: each move of the holder is recorded under it, and a move into a
    station as its handoff. Observed failing on 2026-12-09, every seed, with
    ``arm_move`` never arming the handoff.

    theory/Close.sym, ``STEP_GROWS`` and ``RUN_GROWS``: the records after
    every step include those before it. The database's half, that no
    session may rewrite them, is
    ``test_round10_corrections.test_the_record_of_a_round_is_not_rewritten_whoever_the_session_says_it_is``."""
    rng = random.Random(seed)  # noqa: S311 -- a seeded sequence of operations, not a secret
    o = await _org()
    # Every send-back counts against the threshold; the sequence is not
    # about escalations.
    await _threshold(o, 100)
    workers = [await o.worker(f"w{i}") for i in range(3)]
    task_id = await o.task()
    m = _Model()
    before = await _records(o, task_id)
    seen = dict.fromkeys(
        ("take", "renew", "handoff", "close", "reopen", "flag", "verifier", "person_take"), 0
    )
    verifiers = [None, await _agent_identity(o)]

    ops = [
        "take",
        "take",
        "renew",
        "move",
        "move",
        "move",
        "release",
        "person",
        "person",
        "flag",
        "verifier",
        "person_take",
    ]
    for step in range(140):
        op = rng.choice(ops)
        if op == "take" and m.holder is None and m.state != "closed":
            # In a station only a worker that authored nothing takes it:
            # the queue would not hand it to an author.
            free = [w for w in workers if m.state not in m.stations or w not in m.authors()]
            if not free:
                continue
            k = rng.choice(free)
            async with o.session(AGENT) as s:  # type: ignore[attr-defined]
                await leases_svc.acquire(
                    s, org_id=o.org, actor_id=o.user, task_id=task_id, worker_id=k
                )
            m.holder = k
            m.work(k)
            seen["take"] += 1
        elif op == "renew" and m.holder is not None:
            async with o.session(AGENT) as s:  # type: ignore[attr-defined]
                await leases_svc.renew(
                    s, org_id=o.org, actor_id=o.user, task_id=task_id, worker_id=m.holder
                )
            seen["renew"] += 1
        elif op == "move" and m.holder is not None:
            k = m.holder
            targets = [
                t
                for t in _ARCS[m.state]
                # A close needs the station and a holder that authored nothing.
                if t != "closed" or (m.state in m.stations and k not in m.authors())
            ]
            if not targets:
                continue
            target = rng.choice(targets)
            # Out of a station into work is a send-back, which names its
            # cause; from one station into another is no check at all.
            back = m.state in m.stations and target not in m.stations | {"closed"}
            await o.move(AGENT, task_id, target, k, **({"report": SENT_BACK} if back else {}))
            m.work(k)
            m.state, m.holder = target, None
            if target in m.stations:
                m.handed.setdefault((m.round, target), set()).add(k)
                seen["handoff"] += 1
            seen["close"] += target == "closed"
        elif op == "release" and m.holder is not None:
            async with o.session(AGENT) as s:  # type: ignore[attr-defined]
                await leave_handoff(
                    s, org_id=o.org, actor_id=o.user, task_id=task_id, worker_id=m.holder
                )
                await leases_svc.release(
                    s,
                    org_id=o.org,
                    actor_id=o.user,
                    task_id=task_id,
                    reason=LeaseRelease.explicit,
                    worker_id=m.holder,
                )
            m.holder = None
        elif op == "person" and m.holder is None:
            target = rng.choice(_ARCS[m.state])
            await o.move(PERSON, task_id, target)
            if m.state == "closed":
                m.round += 1
                seen["reopen"] += 1
            m.state = target
        elif op == "flag" and m.holder is None:
            station = "working" not in m.stations
            await _flag_working(o, station)
            m.stations ^= {"working"}
            seen["flag"] += 1
        elif op == "verifier":
            # Never a person: a person as verifier keeps every close for
            # themselves, and the sequence is about who worked.
            await _set_verifier(o, rng.choice([AGENT, PERSON]), task_id, rng.choice(verifiers))
            seen["verifier"] += 1
        elif op == "person_take" and m.holder is None and m.state != "closed":
            # A person's own possession is the person's work: no worker's.
            await o.take(PERSON, task_id, None)  # type: ignore[arg-type]
            await o.release(PERSON, task_id, None)  # type: ignore[arg-type]
            seen["person_take"] += 1

        assert await _authors(o, task_id, workers) == m.authors(), (step, op, m)
        assert await _round(o, task_id) == m.round, step
        after = await _records(o, task_id)
        assert before <= after, (step, "a record was lost")
        before = after

    # The sequence must have reached every kind of step, or it proved nothing.
    assert all(seen.values()), seen


async def test_a_run_nobody_can_name_never_realigns_a_task_into_a_state_that_closes_work(
    _embedder: None,
) -> None:
    """theory/Close.sym, ``REALIGNU_NEVER_CLOSES``: a dispatched run bound to
    no assistant (its principal nobody can name) moves a task to a project
    whose workflow has a same-named state that closes work; the task goes to
    that workflow's initial state, and the move is recorded as one whose
    principal is not named.

    Observed failing on 2026-12-08 with ``counterpart_state`` allowing a
    state that closes work."""
    from mycelium_core.models.project_profile import ProjectProfile
    from mycelium_core.services.taxonomy import create_project

    o = await _org()
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        b = await wf_svc.create_workflow(
            s,
            org_id=o.org,
            actor_id=o.user,
            name=f"b-{uuid.uuid4().hex[:8]}",
            states=[
                wf_svc.StateSpec(name="queued", ord=0, is_initial=True),
                wf_svc.StateSpec(name="working", ord=1, closes_work=True),
                wf_svc.StateSpec(name="closed", ord=2, is_terminal=True),
            ],
            transitions=[("queued", "working"), ("working", "closed")],
        )
        project = await create_project(s, org_id=o.org, actor_id=o.user, name="b-project")
        version = (
            await s.execute(
                select(ProjectProfile.version).where(ProjectProfile.tag_id == project.id)
            )
        ).scalar_one()
        await wf_svc.set_project_workflow(
            s,
            org_id=o.org,
            actor_id=o.user,
            project_tag_id=project.id,
            workflow_id=b.id,
            expected_version=version,
        )
        queued = next(st.id for st in await wf_svc.get_states(s, b.id) if st.name == "queued")
    task_id = await o.task()
    await o.move(PERSON, task_id, "working")
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        from decimal import Decimal

        run = AgentRun(
            org_id=o.org,
            task_id=task_id,
            status=AgentRunStatus.running,
            steps=0,
            credits_spent=Decimal(0),
        )
        s.add(run)
        await s.flush()
        run_id = run.id
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        async with with_actor(s, actor_kind="agent_run", actor_subject_id=str(run_id)):
            # What the run's host does at its start (docs/adr/0115).
            await host_worker(s, o.org, o.user, "agent_run", str(run_id))
            await tasks_svc.attach_tag(
                s, org_id=o.org, actor_id=o.user, task_id=task_id, tag_id=project.id
            )
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        task = await tasks_svc.get_task(s, org_id=o.org, task_id=task_id)
        named = (
            await s.execute(
                select(TaskMove.principal_named).where(
                    TaskMove.task_id == task_id, TaskMove.into_state_id == queued
                )
            )
        ).scalar_one()
    assert task.state_id == queued
    assert named is False
