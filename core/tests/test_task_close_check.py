"""A model declares work done only after a check by another worker.

The workflow said it in prose and nothing applied it: an agent could move
its own work to ``done``, and ``pull(transition_to=done)`` did it in one
call. ``tasks.set_state`` now asks ``task_leases.assert_may_close`` whenever
a move enters a ``closes_work`` state, and the class of the caller comes
from one place, ``services.caller``.

Each test opens its sessions with the kind and subject the real adapters
publish: ``mcp_token`` with the token as subject for MCP, ``human_api`` with
the token as subject for an agent token over REST, ``human_api`` with none
for a person, ``human_telegram`` for a Telegram turn.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from typing import Any

import pytest
from _fake_embedder import FakeEmbedder
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession
from tests_helpers import (
    a_run_nothing_started,
    contract_passed,
    handoff_if_owed,
    host_worker,
    hosted_kind,
    leave_handoff,
    refusal_params,
)

from mycelium_core.db import admin_session, tenant_session
from mycelium_core.embedder import set_embedder_override
from mycelium_core.errors import ConflictError, DomainError, ForbiddenError, NotFoundError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.activity_log import ActivityLog
from mycelium_core.models.task_lease import LeaseRelease, TaskLease
from mycelium_core.models.task_move import TaskMove
from mycelium_core.models.verification import FailureCause
from mycelium_core.models.workflow import CloseEvidence, WorkflowState
from mycelium_core.services import agent_workers as workers_svc
from mycelium_core.services import authorship
from mycelium_core.services import caller as caller_svc
from mycelium_core.services import task_leases as leases_svc
from mycelium_core.services import tasks as tasks_svc
from mycelium_core.services import workflow as wf_svc
from mycelium_core.services.auth import signup
from mycelium_core.services.verifications import CheckReport

AGENT = {"actor_kind": "mcp_token", "actor_subject_id": str(uuid.uuid4())}


def as_owner(stmt: Any, params: dict[str, Any] | None = None) -> None:
    """Write as the tables' owner what the application's role may not: a
    lease's holder or start (migration 0063 grants it only the columns a
    renewal, a release and a reported cost write), with the tables'
    triggers off as a migration restoring history would have them. For
    planting the records from before 2.6 and the passing of time, never for
    the code under test."""
    import sqlalchemy as sa

    from mycelium_core.config import get_settings

    engine = sa.create_engine(get_settings().database_url_sync)
    try:
        with engine.begin() as c:
            c.execute(text("SET LOCAL session_replication_role = replica"))
            c.execute(stmt, params or {})
    finally:
        engine.dispose()


def _takes_from_leases() -> str:
    """The statement migration 0063 records the leases on record with, as
    takes (``task_moves``): the planted legacy leases below are recorded the
    way the deploy records the real ones."""
    import importlib.util
    from pathlib import Path

    path = (
        Path(__file__).resolve().parents[1]
        / "migrations"
        / "versions"
        / "0063_moves_recorded_by_the_database.py"
    )
    spec = importlib.util.spec_from_file_location("m0063_takes", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return str(module.TAKES_FROM_LEASES).format(where="l.task_id = :t AND l.released_at IS NULL")


REST_AGENT = {"actor_kind": "human_api", "actor_subject_id": str(uuid.uuid4())}
PERSON = {"actor_kind": "human_api"}
TELEGRAM = {"actor_kind": "human_telegram"}
# The MCP stdio transport: a model holding the person's session token (task 6568cd4d).
STDIO = {"actor_kind": "human_stdio"}
# An agent sending work back from the station names why (docs/adr/0103).
SENT_BACK = CheckReport(cause=FailureCause.implementation)


@pytest.fixture
def _embedder() -> Iterator[None]:
    set_embedder_override(FakeEmbedder)
    try:
        yield
    finally:
        set_embedder_override(None)


class _Org:
    def __init__(self, org: uuid.UUID, user: uuid.UUID, states: dict[str, uuid.UUID]) -> None:
        self.org = org
        self.user = user
        self.states = states

    @asynccontextmanager
    async def session(
        self, who: dict[str, str], worker: uuid.UUID | None = None, hosted: bool = False
    ) -> AsyncIterator[AsyncSession]:
        """A session as ``who``; ``worker`` is the worker it writes as, which
        a model with a credential of its own names (docs/adr/0115).
        ``hosted`` plays a dispatched run or a Telegram turn as its host, the
        server, starts it: with the worker minted for the execution, which
        such a model writes on a task as."""
        async with tenant_session(  # type: ignore[call-overload]
            str(self.org), str(self.user), worker_id=worker, **who
        ) as s:
            kind = hosted_kind(who.get("actor_kind"))
            if hosted and kind is not None:
                key = who.get("actor_subject_id") or uuid.uuid4().hex
                await host_worker(s, self.org, self.user, kind, key)
            yield s

    async def worker(self, label: str, who: dict[str, str] = AGENT) -> uuid.UUID:
        """A worker is bound to the credential that opens it, so a test that
        acts as another credential opens it as that one."""
        async with self.session(who) as s:  # type: ignore[attr-defined]
            return (
                await workers_svc.open_worker(s, org_id=self.org, actor_id=self.user, label=label)
            ).id

    async def task(self) -> uuid.UUID:
        async with self.session(PERSON) as s:  # type: ignore[attr-defined]
            return (
                await tasks_svc.create_task(s, org_id=self.org, actor_id=self.user, title="w")
            ).id

    async def version(self, task_id: uuid.UUID) -> int:
        async with self.session(PERSON) as s:  # type: ignore[attr-defined]
            return (await tasks_svc.get_task(s, org_id=self.org, task_id=task_id)).version

    async def take(
        self,
        who: dict[str, str],
        task_id: uuid.UUID,
        worker: uuid.UUID,
        decision_id: uuid.UUID | None = None,
    ) -> None:
        async with self.session(who) as s:  # type: ignore[attr-defined]
            await leases_svc.acquire(
                s,
                org_id=self.org,
                actor_id=self.user,
                task_id=task_id,
                worker_id=worker,
                decision_id=decision_id,
            )

    async def handed_in_without_a_worker(self, who: dict[str, str], task_id: uuid.UUID) -> None:
        """Work ``who``'s credential did with no worker and handed into the
        checking station, as the possessions a model took before it had to
        name a worker are on record. A model can no longer take one
        (``task_leases._admit``) nor hold one (``Holder.holds``), so the
        record is planted: a lease taken by the person, given the credential
        and the principal a model's take wrote (``holder_token_id``,
        ``holder_identity_id``), recorded as a take as migration 0063
        records the leases on record, and handed in. ``who`` cannot hand it in
        itself any more, and is asserted refused, told that it needs a worker;
        the person's move ends the possession as a handoff, as the model's
        did."""
        from sqlalchemy import update

        async with self.session(PERSON) as s:  # type: ignore[attr-defined]
            await leases_svc.acquire(s, org_id=self.org, actor_id=self.user, task_id=task_id)
        async with self.session(who) as s:  # type: ignore[attr-defined]
            token_id = (await caller_svc.current(s)).token_id
            identity_id = await workers_svc.caller_identity(
                s, org_id=self.org, actor_id=self.user, token_id=token_id
            )
        as_owner(
            update(TaskLease)
            .where(TaskLease.task_id == task_id, TaskLease.released_at.is_(None))
            .values(holder_token_id=token_id, holder_identity_id=identity_id)
        )
        async with self.session(PERSON) as s:  # type: ignore[attr-defined]
            await s.execute(text(_takes_from_leases()), {"t": task_id})
        with pytest.raises(ForbiddenError) as refused:
            await self.move(who, task_id, "checking", None)
        assert refused.value.code == MessageCode.LEASE_NEEDS_WORKER
        await self.move(PERSON, task_id, "checking")

    async def move(
        self,
        who: dict[str, str],
        task_id: uuid.UUID,
        state: str,
        worker: uuid.UUID | None = None,
        report: CheckReport | None = None,
    ) -> int:
        version = await self.version(task_id)
        # A run or a turn moves a task as the worker its host minted.
        async with self.session(who, hosted=worker is None) as s:  # type: ignore[attr-defined]
            await handoff_if_owed(
                s,
                org_id=self.org,
                actor_id=self.user,
                task_id=task_id,
                into_state_id=self.states[state],
                worker_id=worker,
            )
            return await tasks_svc.set_state(
                s,
                org_id=self.org,
                actor_id=self.user,
                task_id=task_id,
                expected_version=version,
                state_id=self.states[state],
                worker_id=worker,
                # A close checks the contract's assertions (docs/adr/0124).
                report=await contract_passed(s, task_id, self.states[state], report),
            )

    async def release(self, who: dict[str, str], task_id: uuid.UUID, worker: uuid.UUID) -> None:
        async with self.session(who) as s:  # type: ignore[attr-defined]
            await leave_handoff(
                s, org_id=self.org, actor_id=self.user, task_id=task_id, worker_id=worker
            )
            await leases_svc.release(
                s,
                org_id=self.org,
                actor_id=self.user,
                task_id=task_id,
                reason=LeaseRelease.explicit,
                worker_id=worker,
            )

    async def work_and_hand_off(
        self, task_id: uuid.UUID, worker: uuid.UUID, decision_id: uuid.UUID | None = None
    ) -> None:
        """A worker takes the task, does it, and passes it to the checking
        station: the handoff an author makes. ``decision_id`` is the person's
        decision not to do it, which taking it for work cites while it stands
        (task 76a015d2)."""
        await self.move(PERSON, task_id, "working")
        await self.take(AGENT, task_id, worker, decision_id)
        await self.move(AGENT, task_id, "checking", worker)


async def _org() -> _Org:
    async with admin_session() as s:
        r = await signup(
            s,
            email=f"{uuid.uuid4().hex[:10]}@example.test",
            password="pw-strong-123",
            org_name="CLOSE",
        )
    async with tenant_session(str(r.org_id), str(r.user_id)) as s:
        w = await wf_svc.create_workflow(
            s,
            org_id=r.org_id,
            actor_id=r.user_id,
            name=f"stations-{uuid.uuid4().hex[:8]}",
            states=[
                wf_svc.StateSpec(name="queued", ord=0, is_initial=True),
                wf_svc.StateSpec(name="working", ord=1),
                wf_svc.StateSpec(name="checking", ord=2, checks_work=True),
                # Left to the default: terminal, so it closes work.
                wf_svc.StateSpec(name="closed", ord=3, is_terminal=True),
                wf_svc.StateSpec(name="dropped", ord=4, is_terminal=True, closes_work=False),
                # Closing states that ask for more than the check (migration
                # 0060): what duplicates it, a person's decision not to do it.
                wf_svc.StateSpec(
                    name="duplicate",
                    ord=5,
                    is_terminal=True,
                    close_evidence=CloseEvidence.duplicate_of,
                ),
                wf_svc.StateSpec(
                    name="wontfix",
                    ord=6,
                    is_terminal=True,
                    close_evidence=CloseEvidence.person_decision,
                ),
            ],
            transitions=[
                ("queued", "working"),
                ("working", "checking"),
                ("working", "closed"),
                ("working", "dropped"),
                ("checking", "closed"),
                ("checking", "working"),
                ("queued", "dropped"),
                # The person reopens finished work.
                ("closed", "working"),
                ("checking", "duplicate"),
                ("checking", "wontfix"),
                ("working", "wontfix"),
            ],
        )
        await wf_svc.set_default_workflow(s, org_id=r.org_id, actor_id=r.user_id, workflow_id=w.id)
        rows = (
            (await s.execute(select(WorkflowState).where(WorkflowState.workflow_id == w.id)))
            .scalars()
            .all()
        )
    return _Org(r.org_id, r.user_id, {row.name: row.id for row in rows})


# ----- the predicate --------------------------------------------------------


@pytest.mark.parametrize(
    ("kind", "subject", "expected"),
    [
        ("human_api", None, caller_svc.CallerClass.person),
        ("human_api", uuid.uuid4(), caller_svc.CallerClass.agent),
        ("mcp_token", uuid.uuid4(), caller_svc.CallerClass.agent),
        ("mcp_token", None, caller_svc.CallerClass.agent),
        ("agent_run", uuid.uuid4(), caller_svc.CallerClass.agent),
        ("issuer_api_key", uuid.uuid4(), caller_svc.CallerClass.agent),
        ("human_telegram", None, caller_svc.CallerClass.mediated),
        ("human_stdio", None, caller_svc.CallerClass.mediated),
        ("system", None, caller_svc.CallerClass.system),
        ("human_direct", None, caller_svc.CallerClass.system),
        ("human_direct", uuid.uuid4(), caller_svc.CallerClass.agent),
        ("something_new", None, caller_svc.CallerClass.agent),
        ("", None, caller_svc.CallerClass.agent),
        ("human_api", "not-a-uuid", caller_svc.CallerClass.agent),
    ],
)
def test_one_function_says_what_kind_of_credential_is_calling(
    kind: str, subject: object, expected: caller_svc.CallerClass
) -> None:
    assert caller_svc.classify(kind, subject).cls is expected


def test_only_an_agent_token_or_a_capability_is_a_presented_token() -> None:
    tok = uuid.uuid4()
    assert caller_svc.classify("mcp_token", tok).token_id == tok
    assert caller_svc.classify("human_api", tok).token_id == tok
    assert caller_svc.classify("agent_run", tok).token_id is None


# ----- the close guard ------------------------------------------------------


async def test_an_agent_cannot_close_work_nobody_handed_over(_embedder: None) -> None:
    """The person queued it into working; this worker took it from there and
    did it. Closing it now is closing its own work."""
    o = await _org()
    task_id = await o.task()
    w = await o.worker("author")
    await o.move(PERSON, task_id, "working")
    await o.take(AGENT, task_id, w)
    with pytest.raises(ConflictError) as exc:
        await o.move(AGENT, task_id, "closed", w)
    assert exc.value.code == MessageCode.TASK_CLOSE_REQUIRES_CHECK
    # Working is not a checking station: nothing in it is up for a check.
    assert refusal_params(exc.value.params) == {"missing": "check_station"}


async def _flag_checking(o: _Org, station: bool) -> None:
    """A person makes ``checking`` a checking station, or no longer one."""
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        checking = await s.get(WorkflowState, o.states["checking"])
        assert checking is not None
        checking.checks_work = station


async def test_a_checker_closes_nothing_from_a_state_that_is_no_longer_a_station(
    _embedder: None,
) -> None:
    """theory/Close.sym, ``MODEL_CLOSES_ONLY_OTHERS_WORK``, the station's
    conjunct (``ST a (S a)``) on its own: a checker that authored nothing
    holds the task in the station, a person makes that state no station, and
    the close is refused for the station and for nothing else. Made a
    station again, the same checker closes.

    The other tests of the station's refusal hold a worker that is also an
    author, so with the station check gone they still fail, on authorship.
    Observed failing on 2026-12-09 with the station check removed from
    assert_may_close: the close went through (verification of task
    afe570cd)."""
    o = await _org()
    task_id = await o.task()
    checker = await _in_station_checked_by(o, task_id)
    await _flag_checking(o, False)
    with pytest.raises(ConflictError) as exc:
        await o.move(AGENT, task_id, "closed", checker)
    assert exc.value.code == MessageCode.TASK_CLOSE_REQUIRES_CHECK
    assert refusal_params(exc.value.params) == {"missing": "check_station"}
    await _flag_checking(o, True)
    await o.move(AGENT, task_id, "closed", checker)


async def test_a_second_worker_closes_what_the_first_handed_off(_embedder: None) -> None:
    o = await _org()
    task_id = await o.task()
    author, checker = await o.worker("author"), await o.worker("checker")
    await o.work_and_hand_off(task_id, author)
    await o.take(AGENT, task_id, checker)
    await o.move(AGENT, task_id, "closed", checker)

    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        row = (
            await s.execute(
                select(ActivityLog)
                .where(
                    ActivityLog.entity == "task",
                    ActivityLog.entity_id == task_id,
                    ActivityLog.action == "set_state",
                )
                .order_by(ActivityLog.ts.desc(), ActivityLog.id.desc())
                .limit(1)
            )
        ).scalar_one()
    assert row.diff["check"] == {
        "checked_by_worker": str(checker),
        "handed_over_by_worker": str(author),
        "work_round": "0",
    }
    assert row.diff["worker_id"] == str(checker)


async def test_a_worker_named_only_by_the_call_hands_off_and_closes(_embedder: None) -> None:
    """The worker of the call (the REST header, a hosted run's) is the
    worker of the move when the verb names none: the author's move into the
    station is its handoff, and the checker's close finds the lease it holds.
    ``set_state`` read only its argument, so the close was refused as
    missing the lease and the handoff named no worker (verification of task
    06283377)."""
    o = await _org()
    task_id = await o.task()
    author, checker = await o.worker("author"), await o.worker("checker")
    await o.move(PERSON, task_id, "working")
    await o.take(AGENT, task_id, author)
    for worker, state in ((author, "checking"), (checker, "closed")):
        if worker == checker:
            await o.take(AGENT, task_id, checker)
        version = await o.version(task_id)
        async with o.session(AGENT, worker=worker) as s:  # type: ignore[attr-defined]
            await handoff_if_owed(
                s, org_id=o.org, actor_id=o.user, task_id=task_id, into_state_id=o.states[state]
            )
            await tasks_svc.set_state(
                s,
                org_id=o.org,
                actor_id=o.user,
                task_id=task_id,
                expected_version=version,
                state_id=o.states[state],
                report=await contract_passed(s, task_id, o.states[state], None),
            )
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        handoffs = (
            await s.execute(
                select(TaskMove.worker_id).where(
                    TaskMove.task_id == task_id, TaskMove.kind == "handoff"
                )
            )
        ).scalars()
        row = (
            await s.execute(
                select(ActivityLog)
                .where(
                    ActivityLog.entity == "task",
                    ActivityLog.entity_id == task_id,
                    ActivityLog.action == "set_state",
                )
                .order_by(ActivityLog.ts.desc(), ActivityLog.id.desc())
                .limit(1)
            )
        ).scalar_one()
    assert list(handoffs) == [author]
    assert row.diff["check"]["checked_by_worker"] == str(checker)
    assert row.diff["check"]["handed_over_by_worker"] == str(author)


async def test_the_author_cannot_take_its_work_back_and_close_it(_embedder: None) -> None:
    """theory/Close.sym, ``MODEL_CLOSES_ONLY_OTHERS_WORK``: observed failing on 2026-12-08 with
    the self-verification refusal removed from assert_may_close."""
    o = await _org()
    task_id = await o.task()
    author = await o.worker("author")
    await o.work_and_hand_off(task_id, author)
    await o.take(AGENT, task_id, author)
    with pytest.raises(ConflictError) as exc:
        await o.move(AGENT, task_id, "closed", author)
    assert exc.value.code == MessageCode.LEASE_SELF_VERIFICATION


async def test_a_worker_that_handed_off_earlier_is_still_an_author(_embedder: None) -> None:
    """Sent back for rework and handed off again by someone else: the first
    author still wrote part of it, and still may not be the one to close."""
    o = await _org()
    task_id = await o.task()
    first, second = await o.worker("first"), await o.worker("second")
    await o.work_and_hand_off(task_id, first)
    await o.take(AGENT, task_id, second)
    await o.move(AGENT, task_id, "working", second, report=SENT_BACK)
    await o.take(AGENT, task_id, second)
    await o.move(AGENT, task_id, "checking", second)
    await o.take(AGENT, task_id, first)
    with pytest.raises(ConflictError) as exc:
        await o.move(AGENT, task_id, "closed", first)
    assert exc.value.code == MessageCode.LEASE_SELF_VERIFICATION


async def test_closing_needs_the_task_held_by_the_worker_that_closes(_embedder: None) -> None:
    """theory/Close.sym, ``NO_WORKER_NO_CLOSE``: observed failing on 2026-12-08 with
    assert_may_close asking for no live lease of the closing worker."""
    o = await _org()
    task_id = await o.task()
    author, checker = await o.worker("author"), await o.worker("checker")
    await o.work_and_hand_off(task_id, author)
    # A dispatched run moves tasks it never took (it has no worker), and is
    # a model all the same.
    run = {"actor_kind": "agent_run", "actor_subject_id": str(uuid.uuid4())}
    with pytest.raises(ConflictError) as exc:
        await o.move(run, task_id, "closed")
    assert exc.value.code == MessageCode.TASK_CLOSE_REQUIRES_CHECK
    assert refusal_params(exc.value.params) == {"missing": "lease"}
    # Held, but by somebody else's worker: still not this caller's check.
    await o.take(AGENT, task_id, checker)
    other = await o.worker("other")
    with pytest.raises(ConflictError):
        await o.move(AGENT, task_id, "closed", other)


async def test_pulling_straight_into_done_is_refused(_embedder: None) -> None:
    o = await _org()
    task_id = await o.task()
    author, checker = await o.worker("author"), await o.worker("checker")
    await o.work_and_hand_off(task_id, author)
    async with o.session(AGENT) as s:  # type: ignore[attr-defined]
        with pytest.raises(ConflictError) as exc:
            await leases_svc.pull(
                s,
                org_id=o.org,
                actor_id=o.user,
                state_id=o.states["checking"],
                worker_id=checker,
                transition_to=o.states["closed"],
            )
    assert exc.value.code == MessageCode.TASK_CLOSE_REQUIRES_CHECK


async def test_a_worker_pulling_its_work_into_checking_is_its_own_handover(
    _embedder: None,
) -> None:
    """``pull(transition_to=...)`` is a take and a move, and the move is
    recorded as the puller passing the task on, like any other handoff: the
    puller may not close it, and another worker that takes it may.

    Before, the move ran before any lease existed and recorded nobody, so
    no agent at all could close a task pulled into checking.

    theory/Close.sym, ``MODEL_CLOSES_ONLY_OTHERS_WORK``: observed failing on 2026-12-08 with
    the self-verification refusal removed from assert_may_close.
    """
    o = await _org()
    task_id = await o.task()
    w = await o.worker("puller")
    await o.move(PERSON, task_id, "working")
    async with o.session(AGENT) as s:  # type: ignore[attr-defined]
        await leave_handoff(s, org_id=o.org, actor_id=o.user, task_id=task_id, worker_id=w)
        await leases_svc.pull(
            s,
            org_id=o.org,
            actor_id=o.user,
            state_id=o.states["working"],
            worker_id=w,
            transition_to=o.states["checking"],
        )
    with pytest.raises(ConflictError) as exc:
        await o.move(AGENT, task_id, "closed", w)
    assert exc.value.code == MessageCode.LEASE_SELF_VERIFICATION

    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        released = (
            await s.execute(
                select(TaskLease.release_reason).where(
                    TaskLease.task_id == task_id, TaskLease.holder_worker_id == w
                )
            )
        ).scalars()
        assert LeaseRelease.handoff.value in set(released)

    checker = await o.worker("checker")
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        # The puller still holds it in checking; it gives it back first.
        await leases_svc.release(
            s,
            org_id=o.org,
            actor_id=o.user,
            task_id=task_id,
            reason=LeaseRelease.explicit,
            require_holder=False,
        )
    await o.take(AGENT, task_id, checker)
    await o.move(AGENT, task_id, "closed", checker)


async def test_the_task_records_who_handed_it_over_even_without_a_lease_row(
    _embedder: None,
) -> None:
    """A handoff (``TaskMove``, kind ``handoff``) is read on its own, not
    only through the worker's takes. Every path that writes one today also
    writes a take, so this state is built by hand: a handoff into the
    station and nothing else, recorded as a person's so that only the
    handoff clause of ``round_author`` can refuse the author. (Until the tenth
    correction the handoff was the column ``tasks.handed_over_by_worker_id``,
    set here by an UPDATE; the record it is now is appended to.)

    theory/Close.sym, ``MODEL_CLOSES_ONLY_OTHERS_WORK``, the conjunct of the
    worker that handed the task in (``~HB a k (RND a) (S a)``): observed
    failing on 2026-12-09 with the handoff clause removed from
    ``round_author`` (verification of task afe570cd)."""
    o = await _org()
    task_id = await o.task()
    w = await o.worker("author")
    await o.move(PERSON, task_id, "working")
    await o.move(PERSON, task_id, "checking")
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        s.add(
            TaskMove(
                org_id=o.org,
                task_id=task_id,
                work_round=0,
                from_state_id=None,
                into_state_id=o.states["checking"],
                from_station=True,
                mover_class="person",
                worker_id=w,
                principal_identity_id=None,
                principal_named=True,
                kind="handoff",
            )
        )
    await o.take(AGENT, task_id, w)
    with pytest.raises(ConflictError) as exc:
        await o.move(AGENT, task_id, "closed", w)
    assert exc.value.code == MessageCode.LEASE_SELF_VERIFICATION


async def _assistant_session(o: _Org, label: str) -> tuple[dict[str, str], uuid.UUID]:
    """A session as a real assistant's MCP token: the token resolves to the
    assistant's own identity, as the adapters publish it. Returns the
    session and the assistant."""
    from mycelium_core.services import ai_assistants

    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        made = await ai_assistants.create_assistant(
            s, org_id=o.org, actor_id=o.user, label=label, scope=["tasks:read", "tasks:write"]
        )
    return await _live_token_session(o, made.assistant.id), made.assistant.id


async def _live_token_session(o: _Org, assistant_id: uuid.UUID) -> dict[str, str]:
    from mycelium_core.models.agent_token import AgentToken

    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        token_id = (
            await s.execute(
                select(AgentToken.id).where(
                    AgentToken.assistant_id == assistant_id, AgentToken.revoked_at.is_(None)
                )
            )
        ).scalar_one()
    return {"actor_kind": "mcp_token", "actor_subject_id": str(token_id)}


async def test_a_worker_answers_only_to_the_assistant_that_opened_it(_embedder: None) -> None:
    """Worker ids are visible to every member. Naming another assistant's
    worker used to be accepted, and the close recorded the caller as that
    session: the record of who checked the work could be forged."""
    o = await _org()
    task_id = await o.task()
    author = await o.worker("author")
    await o.work_and_hand_off(task_id, author)
    (alice, _), (bob, bob_id) = (
        await _assistant_session(o, "alice"),
        await _assistant_session(o, "bob"),
    )
    async with o.session(bob) as s:  # type: ignore[attr-defined]
        bobs = (await workers_svc.open_worker(s, org_id=o.org, actor_id=o.user, label="b")).id

    from mycelium_core.errors import NotFoundError
    from mycelium_core.services import ai_assistants

    with pytest.raises(NotFoundError) as exc:
        await o.take(alice, task_id, bobs)
    assert exc.value.code == MessageCode.WORKER_NOT_FOUND
    # The assistant that opened it is unaffected, and stays so when its
    # credential is replaced under the running session: the binding is to
    # the assistant's identity, not to one token.
    await o.take(bob, task_id, bobs)
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        await ai_assistants.rotate_secret(s, org_id=o.org, actor_id=o.user, assistant_id=bob_id)
    rotated = await _live_token_session(o, bob_id)
    assert rotated != bob
    with pytest.raises(NotFoundError):
        await o.move(alice, task_id, "closed", bobs)
    await o.move(rotated, task_id, "closed", bobs)


async def test_a_handoff_from_before_a_reopen_does_not_check_the_new_work(
    _embedder: None,
) -> None:
    """The person reopens checked work; the checker takes it, redoes it and
    closes it. The first round's handoff is still on record, and it says
    nothing about the second round's work, which nobody checked."""
    o = await _org()
    task_id = await o.task()
    author, checker = await o.worker("author"), await o.worker("checker")
    await o.work_and_hand_off(task_id, author)
    await o.take(AGENT, task_id, checker)
    await o.move(AGENT, task_id, "closed", checker)
    await o.move(PERSON, task_id, "working")
    await o.take(AGENT, task_id, checker)
    with pytest.raises(ConflictError) as exc:
        await o.move(AGENT, task_id, "closed", checker)
    assert refusal_params(exc.value.params) == {"missing": "check_station"}
    # The second round handed over by its own author is checkable again,
    # by a worker that authored neither round.
    await o.move(AGENT, task_id, "checking", checker)
    third = await o.worker("third")
    await o.take(AGENT, task_id, third)
    await o.move(AGENT, task_id, "closed", third)


async def _last_release(o: _Org, task_id: uuid.UUID) -> TaskLease:
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        return (
            await s.execute(
                select(TaskLease)
                .where(TaskLease.task_id == task_id, TaskLease.released_at.is_not(None))
                .order_by(TaskLease.released_at.desc())
                .limit(1)
            )
        ).scalar_one()


async def test_a_move_by_someone_else_is_not_the_holder_s_handoff(_embedder: None) -> None:
    """The owner moves a task a checker holds. Recording that as the checker's
    handoff made the checker an author of work it never passed on.

    The close at the end used to be refused for a missing handoff: the
    person's move into the station named nobody. Since docs/adr/0102 the
    checker, which held the task only in the station, is no author of it and
    closes it; the author is still refused."""
    o = await _org()
    task_id = await o.task()
    author, checker = await o.worker("author"), await o.worker("checker")
    await o.work_and_hand_off(task_id, author)
    await o.take(AGENT, task_id, checker)
    await o.move(PERSON, task_id, "working")
    assert (await _last_release(o, task_id)).release_reason == LeaseRelease.preempted.value
    # The person sends it back to checking; the checker it was taken from
    # is not an author, and this move is the person's, not a handover.
    await o.move(PERSON, task_id, "checking")
    await o.take(AGENT, task_id, author)
    with pytest.raises(ConflictError) as exc:
        await o.move(AGENT, task_id, "closed", author)
    assert exc.value.code == MessageCode.LEASE_SELF_VERIFICATION
    await o.release(AGENT, task_id, author)
    await o.take(AGENT, task_id, checker)
    await o.move(AGENT, task_id, "closed", checker)


async def test_moving_a_task_off_a_dead_session_is_not_its_handoff(_embedder: None) -> None:
    o = await _org()
    task_id = await o.task()
    dead, other = await o.worker("dead"), await o.worker("other")
    await o.move(PERSON, task_id, "working")
    await o.take(AGENT, task_id, dead)
    # The session died: its deadline passed and the sweep has not come yet.
    async with o.session({"actor_kind": "system"}) as s:  # type: ignore[attr-defined]
        await s.execute(
            TaskLease.__table__.update()
            .where(TaskLease.task_id == task_id, TaskLease.released_at.is_(None))
            .values(expires_at=TaskLease.acquired_at)
        )
    await o.move(PERSON, task_id, "checking")
    assert (await _last_release(o, task_id)).release_reason == LeaseRelease.expired.value
    # The dead session did the work, so it is an author even though it handed
    # nothing over; the other worker never held the task outside the station.
    await o.take(AGENT, task_id, dead)
    with pytest.raises(ConflictError) as exc:
        await o.move(AGENT, task_id, "closed", dead)
    assert exc.value.code == MessageCode.LEASE_SELF_VERIFICATION
    await o.release(AGENT, task_id, dead)
    await o.take(AGENT, task_id, other)
    await o.move(AGENT, task_id, "closed", other)


async def test_work_a_person_moved_into_the_station_is_closed_by_a_checker(
    _embedder: None,
) -> None:
    """The case the decision of 2026-12-07 is about: a person moved the task
    into the checking station, so no worker handed it over, and the agent
    that verified it was refused for a missing handoff (three tasks on 2.6.3).
    A worker that never held the task outside the station is no author of
    it, and closes it."""
    o = await _org()
    task_id = await o.task()
    checker = await o.worker("checker")
    await o.move(PERSON, task_id, "working")
    await o.move(PERSON, task_id, "checking")
    await o.take(AGENT, task_id, checker)
    await o.move(AGENT, task_id, "closed", checker)


async def test_a_worker_that_took_queued_work_did_it_and_closes_it_is_refused(
    _embedder: None,
) -> None:
    """The hole the handoff requirement closed, still closed without it: a
    worker takes a task from the queue, does it, a person moves it into the
    station, and the worker takes it there and closes it. It held the task
    outside a station in this round, so it is the author."""
    o = await _org()
    task_id = await o.task()
    w = await o.worker("worker")
    async with o.session(AGENT) as s:  # type: ignore[attr-defined]
        await leases_svc.pull(
            s,
            org_id=o.org,
            actor_id=o.user,
            state_id=o.states["queued"],
            worker_id=w,
            transition_to=o.states["working"],
        )
    await o.move(PERSON, task_id, "checking")
    await o.take(AGENT, task_id, w)
    with pytest.raises(ConflictError) as exc:
        await o.move(AGENT, task_id, "closed", w)
    assert exc.value.code == MessageCode.LEASE_SELF_VERIFICATION


async def test_work_a_person_handed_over_through_a_worker_is_closed_by_the_checker(
    _embedder: None,
) -> None:
    """A person who passes work into the station through a worker of their own
    is its author like any other: the work is not the model's, so the agent
    that checks it closes it."""
    o = await _org()
    task_id = await o.task()
    author = await o.worker("author", PERSON)
    checker = await o.worker("checker")
    await o.move(PERSON, task_id, "working")
    await o.take(PERSON, task_id, author)
    await o.move(PERSON, task_id, "checking", author)
    await o.take(AGENT, task_id, checker)
    await o.move(AGENT, task_id, "closed", checker)


async def test_a_person_closes_directly(_embedder: None) -> None:
    o = await _org()
    task_id = await o.task()
    await o.move(PERSON, task_id, "working")
    await o.move(PERSON, task_id, "closed")


async def test_the_server_acting_for_itself_closes_directly(_embedder: None) -> None:
    o = await _org()
    task_id = await o.task()
    await o.move({"actor_kind": "human_direct"}, task_id, "working")
    await o.move({"actor_kind": "system"}, task_id, "closed")


async def test_ending_the_work_without_doing_it_needs_no_check(_embedder: None) -> None:
    o = await _org()
    task_id = await o.task()
    w = await o.worker("triage")
    await o.take(AGENT, task_id, w)
    await o.move(AGENT, task_id, "dropped", w)


@pytest.mark.parametrize("who", [TELEGRAM, STDIO], ids=["telegram", "stdio"])
async def test_a_model_carrying_a_persons_words_does_not_close_work(
    _embedder: None, who: dict[str, str]
) -> None:
    """A Telegram turn and an MCP stdio session hold the person's identity
    and no credential of their own (task 6568cd4d): the close is a model's,
    and needs the lease a model can only take under a worker.

    theory/Close.sym, ``NO_WORKER_NO_CLOSE``: observed failing on 2026-12-08 with
    assert_may_close asking for no live lease of the closing worker."""
    o = await _org()
    task_id = await o.task()
    await o.move(PERSON, task_id, "working")
    await o.move(PERSON, task_id, "checking")
    with pytest.raises(ConflictError) as exc:
        await o.move(who, task_id, "closed")
    assert refusal_params(exc.value.params) == {"missing": "lease"}


async def test_an_agent_token_over_rest_is_an_agent(_embedder: None) -> None:
    """``human_api`` with a token as subject: what the REST adapter publishes
    for an agent token. It must take the lease and close only after a check,
    like the same token over MCP."""
    o = await _org()
    task_id = await o.task()
    w = await o.worker("rest", REST_AGENT)
    with pytest.raises(ConflictError) as exc:
        await o.move(REST_AGENT, task_id, "working", w)
    assert exc.value.code == MessageCode.LEASE_REQUIRED
    await o.take(REST_AGENT, task_id, w)
    await o.move(REST_AGENT, task_id, "working", w)
    await o.take(REST_AGENT, task_id, w)
    with pytest.raises(ConflictError):
        await o.move(REST_AGENT, task_id, "closed", w)


async def test_an_agent_token_over_rest_does_not_take_the_owner_exemption(
    _embedder: None,
) -> None:
    o = await _org()
    task_id = await o.task()
    holder, other = await o.worker("holder"), await o.worker("other", REST_AGENT)
    await o.take(AGENT, task_id, holder)
    with pytest.raises(ConflictError) as exc:
        await o.move(REST_AGENT, task_id, "working", other)
    assert exc.value.code == MessageCode.LEASE_HELD_BY_OTHER
    # The person whose workspace it is still unsticks it.
    await o.move(PERSON, task_id, "working")


# ----- the attribute is configuration -------------------------------------


async def test_closes_work_follows_terminal_unless_stated_and_survives_an_edit_that_omits_it(
    _embedder: None,
) -> None:
    o = await _org()
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        rows = {
            r.name: r
            for r in (
                await s.execute(
                    select(WorkflowState).where(WorkflowState.id.in_(list(o.states.values())))
                )
            )
            .scalars()
            .all()
        }
        assert rows["closed"].closes_work is True
        assert rows["dropped"].closes_work is False
        assert rows["working"].closes_work is False
        wf_id = rows["closed"].workflow_id
        # An editor that does not know the attribute saves the workflow back.
        await wf_svc.update_workflow(
            s,
            org_id=o.org,
            actor_id=o.user,
            workflow_id=wf_id,
            name="renamed",
            states=[
                wf_svc.StateEdit(
                    id=r.id,
                    name=r.name,
                    ord=r.ord,
                    is_initial=r.is_initial,
                    is_terminal=r.is_terminal,
                )
                for r in rows.values()
            ]
            + [wf_svc.StateEdit(name="abandoned", ord=9, is_terminal=True)],
            # Every state keeps a way to a terminal one, which an edit must.
            transitions=[("queued", "working"), ("working", "checking"), ("checking", "closed")],
        )
        after = {
            r.name: r.closes_work
            for r in (
                await s.execute(select(WorkflowState).where(WorkflowState.workflow_id == wf_id))
            )
            .scalars()
            .all()
        }
    assert after["dropped"] is False, "an edit that omitted the flag reset it"
    assert after["closed"] is True
    assert after["abandoned"] is True, "a new terminal state closes work unless stated"


async def test_a_new_workspace_is_born_with_done_closing_work(_embedder: None) -> None:
    async with admin_session() as s:
        r = await signup(
            s,
            email=f"{uuid.uuid4().hex[:10]}@example.test",
            password="pw-strong-123",
            org_name="FRESH",
        )
    async with tenant_session(str(r.org_id), str(r.user_id)) as s:
        flags = {
            st.name: st.closes_work
            for st in (await s.execute(select(WorkflowState))).scalars().all()
        }
    assert flags == {"todo": False, "in_progress": False, "done": True}


async def test_the_guard_itself_refuses_a_lease_held_by_another_worker(_embedder: None) -> None:
    """``set_state`` refuses a task held by someone else before it reaches the
    close guard, so the guard's own holder check is invisible through it. It
    is called directly here because ``pull`` skips that first check
    (``_lease_checked``) and the guard is all that stands on that path."""
    o = await _org()
    task_id = await o.task()
    author, holder, other = (
        await o.worker("author"),
        await o.worker("holder"),
        await o.worker("other"),
    )
    await o.work_and_hand_off(task_id, author)
    await o.take(AGENT, task_id, holder)
    async with o.session(AGENT) as s:  # type: ignore[attr-defined]
        with pytest.raises(ConflictError) as exc:
            await leases_svc.assert_may_close(
                s,
                org_id=o.org,
                task_id=task_id,
                into_state_id=o.states["closed"],
                worker_id=other,
            )
        assert exc.value.params == {"missing": "lease"}
        assert await leases_svc.assert_may_close(
            s,
            org_id=o.org,
            task_id=task_id,
            into_state_id=o.states["closed"],
            worker_id=holder,
        ) == {
            "checked_by_worker": str(holder),
            "handed_over_by_worker": str(author),
            "work_round": "0",
        }


# ----- the other askers ----------------------------------------------------


@pytest.mark.parametrize(
    ("who", "expected"),
    [
        (REST_AGENT, "agent"),
        (AGENT, "agent"),
        (PERSON, "human"),
        (TELEGRAM, "human"),
        (STDIO, "human"),
        ({"actor_kind": "system"}, "system"),
    ],
)
async def test_the_bus_counts_an_agent_token_over_rest_as_an_agent(
    who: dict[str, str], expected: str
) -> None:
    from mycelium_core.services import event_bus

    o = await _org()
    async with o.session(who) as s:  # type: ignore[attr-defined]
        assert await event_bus.session_actor_kind(s) == expected


async def test_the_digest_marks_a_move_by_an_agent_token_over_rest_as_an_agent_s(
    _embedder: None,
) -> None:
    import datetime as dt

    from mycelium_core.services import work_digest

    o = await _org()
    by_person, by_rest_agent = await o.task(), await o.task()
    w = await o.worker("rest", REST_AGENT)
    await o.move(PERSON, by_person, "working")
    await o.take(REST_AGENT, by_rest_agent, w)
    await o.move(REST_AGENT, by_rest_agent, "working", w)
    now = dt.datetime.now(dt.UTC)
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        d = await work_digest.digest(
            s,
            org_id=o.org,
            actor_id=o.user,
            start_from=now - dt.timedelta(hours=1),
            start_to=now + dt.timedelta(hours=1),
        )
    moves = {
        t.task_id: [e.via_agent for e in t.events if e.kind.value == "state_changed"]
        for t in d.tasks
    }
    assert moves[by_person] == [False]
    assert moves[by_rest_agent] == [True]


# ----- the workflow is the person's -------------------------------------------


@pytest.mark.parametrize(
    "who", [AGENT, REST_AGENT, TELEGRAM, STDIO], ids=["mcp", "rest", "telegram", "stdio"]
)
async def test_a_model_cannot_rewrite_the_workflow_that_guards_it(
    _embedder: None, who: dict[str, str]
) -> None:
    """Clearing ``closes_work`` on the closing state, or making the initial
    state a closing one, would let an agent close its own work with no
    check. Every workflow write is refused to a model, so none of them is
    the way round."""
    o = await _org()
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        wf_id = (
            await s.execute(
                select(WorkflowState.workflow_id).where(WorkflowState.id == o.states["closed"])
            )
        ).scalar_one()
        states = (
            (await s.execute(select(WorkflowState).where(WorkflowState.workflow_id == wf_id)))
            .scalars()
            .all()
        )
        edits = [
            wf_svc.StateEdit(
                id=st.id,
                name=st.name,
                ord=st.ord,
                is_initial=st.is_initial,
                is_terminal=st.is_terminal,
                closes_work=False,
            )
            for st in states
        ]
    writes = {
        "update": lambda s: wf_svc.update_workflow(
            s,
            org_id=o.org,
            actor_id=o.user,
            workflow_id=wf_id,
            name="weakened",
            states=edits,
            transitions=[("queued", "working"), ("working", "checking"), ("checking", "closed")],
        ),
        "create": lambda s: wf_svc.create_workflow(
            s,
            org_id=o.org,
            actor_id=o.user,
            name="mine",
            states=[
                wf_svc.StateSpec(name="a", is_initial=True),
                wf_svc.StateSpec(name="b", ord=1, is_terminal=True),
            ],
            transitions=[("a", "b")],
        ),
        "delete": lambda s: wf_svc.delete_workflow(
            s, org_id=o.org, actor_id=o.user, workflow_id=wf_id
        ),
        "default": lambda s: wf_svc.set_default_workflow(
            s, org_id=o.org, actor_id=o.user, workflow_id=wf_id
        ),
        "project": lambda s: wf_svc.set_project_workflow(
            s,
            org_id=o.org,
            actor_id=o.user,
            project_tag_id=uuid.uuid4(),
            workflow_id=None,
            expected_version=1,
        ),
    }
    for name, write in writes.items():
        async with o.session(who) as s:  # type: ignore[attr-defined]
            with pytest.raises(ForbiddenError) as exc:
                await write(s)
            assert exc.value.code == MessageCode.WORKFLOW_PERSON_ONLY, name
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        closes = (
            await s.execute(
                select(WorkflowState.closes_work).where(WorkflowState.id == o.states["closed"])
            )
        ).scalar_one()
    assert closes is True
    # The person edits it.
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        await writes["update"](s)


async def test_no_tool_writes_a_workflow() -> None:
    """Writing a workflow is a person's act and no MCP caller is known to be
    the person (task 6568cd4d): the writers only propose, for the person to
    confirm, on every transport."""
    from mycelium_core.mcp_scopes import VALID_SCOPE_KEYS
    from mycelium_mcp import server as mcp_server
    from mycelium_mcp.op_tools import PROPOSE_NOTE
    from mycelium_mcp.tool_scopes import TOOL_SCOPES

    assert "workflows:write" not in VALID_SCOPE_KEYS
    listed = {t.name: t for t in await mcp_server.mcp.list_tools()}
    for tool in (
        "create_workflow",
        "update_workflow",
        "delete_workflow",
        "set_default_workflow",
        "set_project_workflow",
    ):
        assert TOOL_SCOPES[tool] == "person:propose", tool
        assert (listed[tool].description or "").startswith(PROPOSE_NOTE), tool


async def test_a_pull_into_a_working_state_is_not_work_handed_over_for_a_check(
    _embedder: None,
) -> None:
    """The ordinary pull, queued into working in one call, is the puller
    passing the task on, into a working state and not a checking station:
    once the puller lets go, another worker that takes the task and closes
    it from working has checked nothing."""
    o = await _org()
    task_id = await o.task()
    w1, w2 = await o.worker("w1"), await o.worker("w2")
    async with o.session(AGENT) as s:  # type: ignore[attr-defined]
        pulled, _ = await leases_svc.pull(
            s,
            org_id=o.org,
            actor_id=o.user,
            state_id=o.states["queued"],
            worker_id=w1,
            transition_to=o.states["working"],
        )
    assert pulled.id == task_id
    async with o.session(AGENT) as s:  # type: ignore[attr-defined]
        await leave_handoff(s, org_id=o.org, actor_id=o.user, task_id=task_id, worker_id=w1)
        await leases_svc.release(
            s,
            org_id=o.org,
            actor_id=o.user,
            task_id=task_id,
            reason=LeaseRelease.explicit,
            worker_id=w1,
        )
    await o.take(AGENT, task_id, w2)
    with pytest.raises(ConflictError) as exc:
        await o.move(AGENT, task_id, "closed", w2)
    assert exc.value.code == MessageCode.TASK_CLOSE_REQUIRES_CHECK
    assert refusal_params(exc.value.params) == {"missing": "check_station"}
    # Passed on for a check, the same task closes.
    await o.move(AGENT, task_id, "checking", w2)
    w3 = await o.worker("w3")
    await o.take(AGENT, task_id, w3)
    await o.move(AGENT, task_id, "closed", w3)


async def test_a_model_closes_only_its_own_worker_and_a_person_any(_embedder: None) -> None:
    """Closing a worker frees what it holds. Another assistant closing it
    freed bob's task and, after a pull, recorded bob as having handed over
    work he never passed on."""
    from mycelium_core.errors import NotFoundError

    o = await _org()
    task_id = await o.task()
    (alice, _), (bob, _) = (
        await _assistant_session(o, "alice"),
        await _assistant_session(o, "bob"),
    )
    bobs = await o.worker("b", bob)
    await o.move(PERSON, task_id, "working")
    await o.take(bob, task_id, bobs)
    async with o.session(alice) as s:  # type: ignore[attr-defined]
        with pytest.raises(NotFoundError) as exc:
            await workers_svc.close_worker(s, org_id=o.org, actor_id=o.user, worker_id=bobs)
    assert exc.value.code == MessageCode.WORKER_NOT_FOUND
    async with o.session(REST_AGENT) as s:  # type: ignore[attr-defined]
        with pytest.raises(NotFoundError):
            await workers_svc.close_worker(s, org_id=o.org, actor_id=o.user, worker_id=bobs)
    async with o.session(bob) as s:  # type: ignore[attr-defined]
        assert (await leases_svc.live_lease(s, task_id=task_id)) is not None
    # The person clears a session that is stuck, whoever opened it.
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        _, freed = await workers_svc.close_worker(s, org_id=o.org, actor_id=o.user, worker_id=bobs)
    assert freed == [task_id]


async def test_two_bare_tokens_of_one_person_do_not_share_workers(_embedder: None) -> None:
    """A bare token (the CLI's) has no identity of its own, only the
    person's, which every other credential of theirs shares. Binding on that
    identity let one such token act under the other's worker."""
    from mycelium_core.errors import NotFoundError

    o = await _org()
    task_id = await o.task()
    token_a = {"actor_kind": "human_api", "actor_subject_id": str(uuid.uuid4())}
    token_b = {"actor_kind": "human_api", "actor_subject_id": str(uuid.uuid4())}
    a = await o.worker("a", token_a)
    await o.move(PERSON, task_id, "working")
    with pytest.raises(NotFoundError) as exc:
        await o.take(token_b, task_id, a)
    assert exc.value.code == MessageCode.WORKER_NOT_FOUND
    # Nor does a caller with no token at all, a Telegram turn for one.
    with pytest.raises(NotFoundError):
        await o.take(TELEGRAM, task_id, a)
    await o.take(token_a, task_id, a)


async def test_a_session_without_a_token_uses_only_a_worker_no_token_opened(
    _embedder: None,
) -> None:
    from mycelium_core.errors import NotFoundError

    o = await _org()
    task_id = await o.task()
    mine = await o.worker("person", PERSON)
    an_agents = await o.worker("agent", AGENT)
    await o.move(PERSON, task_id, "working")
    with pytest.raises(NotFoundError):
        await o.take(REST_AGENT, task_id, mine)
    # The other direction: no token may not speak as a session a token opened.
    for who in (PERSON, TELEGRAM):
        with pytest.raises(NotFoundError):
            await o.take(who, task_id, an_agents)
    await o.take(PERSON, task_id, mine)


async def test_a_checking_station_is_stated_and_never_ends_the_work(_embedder: None) -> None:
    """Which state checks is the workflow's to say. A terminal or closing one
    cannot: the close would accept a handoff into the state it is entering.
    An edit that leaves the attribute out keeps it."""
    from mycelium_core.errors import DomainError

    o = await _org()
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        for bad in (
            wf_svc.StateSpec(name="end", ord=1, is_terminal=True, checks_work=True),
            wf_svc.StateSpec(name="end", ord=1, closes_work=True, checks_work=True),
        ):
            with pytest.raises(DomainError) as exc:
                await wf_svc.create_workflow(
                    s,
                    org_id=o.org,
                    actor_id=o.user,
                    name=f"bad-{uuid.uuid4().hex[:6]}",
                    states=[wf_svc.StateSpec(name="start", ord=0, is_initial=True), bad],
                    transitions=[("start", "end")],
                )
            assert exc.value.code == MessageCode.WORKFLOW_INVALID
        rows = {
            r.name: r
            for r in (
                await s.execute(
                    select(WorkflowState).where(WorkflowState.id.in_(list(o.states.values())))
                )
            ).scalars()
        }
        assert rows["checking"].checks_work is True
        assert rows["working"].checks_work is False
        wf_id = rows["checking"].workflow_id
        await wf_svc.update_workflow(
            s,
            org_id=o.org,
            actor_id=o.user,
            workflow_id=wf_id,
            name="renamed",
            states=[
                wf_svc.StateEdit(
                    id=r.id,
                    name=r.name,
                    ord=r.ord,
                    is_initial=r.is_initial,
                    is_terminal=r.is_terminal,
                )
                for r in sorted(rows.values(), key=lambda r: r.ord)
            ],
            transitions=[("queued", "working"), ("working", "checking"), ("checking", "closed")],
        )
        await s.refresh(rows["checking"])
        assert rows["checking"].checks_work is True


async def test_a_state_flagged_later_does_not_turn_an_old_pull_into_a_check(
    _embedder: None,
) -> None:
    """Whether a state is a station is read when the task enters it, and
    whether a lease was held in one when it was taken. Read at the close, a
    person flagging ``working`` after the fact turned the work done in it
    into checking, and its author could close it."""
    o = await _org()
    task_id = await o.task()
    w1, w2 = await o.worker("w1"), await o.worker("w2")
    async with o.session(AGENT) as s:  # type: ignore[attr-defined]
        await leases_svc.pull(
            s,
            org_id=o.org,
            actor_id=o.user,
            state_id=o.states["queued"],
            worker_id=w1,
            transition_to=o.states["working"],
        )
    async with o.session(AGENT) as s:  # type: ignore[attr-defined]
        await leave_handoff(s, org_id=o.org, actor_id=o.user, task_id=task_id, worker_id=w1)
        await leases_svc.release(
            s,
            org_id=o.org,
            actor_id=o.user,
            task_id=task_id,
            reason=LeaseRelease.explicit,
            worker_id=w1,
        )
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        working = await s.get(WorkflowState, o.states["working"])
        assert working is not None
        working.checks_work = True
    # w1 did the work while ``working`` was no station: it is the author, and
    # the flag set since does not turn its lease into a check.
    await o.take(AGENT, task_id, w1)
    with pytest.raises(ConflictError) as exc:
        await o.move(AGENT, task_id, "closed", w1)
    assert exc.value.code == MessageCode.LEASE_SELF_VERIFICATION
    # A worker that did none of it, taking it at what is now a station, checks.
    await o.release(AGENT, task_id, w1)
    await o.take(AGENT, task_id, w2)
    await o.move(AGENT, task_id, "closed", w2)


async def test_a_model_with_no_token_of_its_own_has_no_worker(_embedder: None) -> None:
    """A Telegram turn and a dispatched run act for the person with no token.
    Bound on "no token", they shared the person's workers, acted under them
    and closed them, and two runs shared each other's."""
    from mycelium_core.errors import NotFoundError

    o = await _org()
    task_id = await o.task()
    run = {"actor_kind": "agent_run", "actor_subject_id": str(uuid.uuid4())}
    for who in (TELEGRAM, run):
        with pytest.raises(ForbiddenError) as refused:
            await o.worker("mine", who)
        assert refused.value.code == MessageCode.WORKER_NEEDS_CREDENTIAL
    persons = await o.worker("person", PERSON)
    await o.move(PERSON, task_id, "working")
    for who in (TELEGRAM, run):
        with pytest.raises(NotFoundError):
            await o.take(who, task_id, persons)
        async with o.session(who) as s:  # type: ignore[attr-defined]
            with pytest.raises(NotFoundError):
                await workers_svc.close_worker(s, org_id=o.org, actor_id=o.user, worker_id=persons)
    await o.take(PERSON, task_id, persons)


async def test_another_member_s_worker_is_not_found(_embedder: None) -> None:
    """The credential is compared only once the person is: two people's
    sessions without a token look alike on every other column."""
    from mycelium_core.errors import NotFoundError
    from mycelium_core.services.memberships import add_member

    o = await _org()
    task_id = await o.task()
    email = f"{uuid.uuid4().hex[:10]}@example.test"
    async with admin_session() as s:
        await signup(s, email=email, password="pw-strong-123", org_name="throwaway")
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        member = await add_member(s, org_id=o.org, actor_id=o.user, email=email, role="member")
    async with tenant_session(str(o.org), str(member), **PERSON) as s:  # type: ignore[arg-type]
        theirs = (
            await workers_svc.open_worker(s, org_id=o.org, actor_id=member, label="theirs")
        ).id
    await o.move(PERSON, task_id, "working")
    with pytest.raises(NotFoundError):
        await o.take(PERSON, task_id, theirs)


# ----- the round, the verifier and what a close names (docs/adr/0102) -------


async def _comment(o: _Org, who: dict[str, str], task_id: uuid.UUID, body: str) -> uuid.UUID:
    async with o.session(who) as s:  # type: ignore[attr-defined]
        return (
            await tasks_svc.add_comment(
                s, org_id=o.org, actor_id=o.user, task_id=task_id, body=body
            )
        ).id


async def _person_identity(o: _Org) -> uuid.UUID:
    from mycelium_core.services import identities as identities_svc

    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        return (await identities_svc.ensure_for_user(s, org_id=o.org, user_id=o.user)).id


async def _agent_identity(o: _Org) -> uuid.UUID:
    from mycelium_core.services import ai_assistants
    from mycelium_core.services import identities as identities_svc

    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        made = await ai_assistants.create_assistant(
            s, org_id=o.org, actor_id=o.user, label="verifier", scope=["tasks:read"]
        )
        return (
            await identities_svc.ensure_for_ai_assistant(
                s, org_id=o.org, assistant_id=made.assistant.id
            )
        ).id


async def _set_verifier(
    o: _Org, who: dict[str, str], task_id: uuid.UUID, verifier: uuid.UUID | None
) -> None:
    version = await o.version(task_id)
    worker = await o.worker("verifier", who) if who is AGENT else None
    async with o.session(who, worker) as s:  # type: ignore[attr-defined]
        await tasks_svc.set_verifier(
            s,
            org_id=o.org,
            actor_id=o.user,
            task_id=task_id,
            expected_version=version,
            verifier_id=verifier,
        )


async def _in_station_checked_by(
    o: _Org, task_id: uuid.UUID, decision_id: uuid.UUID | None = None
) -> uuid.UUID:
    """A task an author handed into the station, taken by a checker."""
    author, checker = await o.worker("author"), await o.worker("checker")
    await o.work_and_hand_off(task_id, author, decision_id)
    await o.take(AGENT, task_id, checker)
    return checker


async def _last_move(o: _Org, task_id: uuid.UUID) -> ActivityLog:
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        return (
            await s.execute(
                select(ActivityLog)
                .where(
                    ActivityLog.entity == "task",
                    ActivityLog.entity_id == task_id,
                    ActivityLog.action == "set_state",
                )
                .order_by(ActivityLog.ts.desc(), ActivityLog.id.desc())
                .limit(1)
            )
        ).scalar_one()


async def _close(
    o: _Org,
    task_id: uuid.UUID,
    state: str,
    worker: uuid.UUID,
    *,
    duplicate_of: uuid.UUID | None = None,
    decision_id: uuid.UUID | None = None,
) -> None:
    version = await o.version(task_id)
    async with o.session(AGENT) as s:  # type: ignore[attr-defined]
        await tasks_svc.set_state(
            s,
            org_id=o.org,
            actor_id=o.user,
            task_id=task_id,
            expected_version=version,
            state_id=o.states[state],
            worker_id=worker,
            duplicate_of=duplicate_of,
            decision_id=decision_id,
            report=await contract_passed(s, task_id, o.states[state], None),
        )


async def _decide(
    o: _Org, who: dict[str, str], task_ids: list[uuid.UUID], reason: str = "not worth doing"
) -> uuid.UUID:
    """A decision that the tasks are not to be done, recorded in ``who``'s
    session (``person_decisions.decide``)."""
    from mycelium_core.models.person_decision import DecisionKind
    from mycelium_core.services import person_decisions as decisions_svc

    async with o.session(who) as s:  # type: ignore[attr-defined]
        return (
            await decisions_svc.decide(
                s,
                org_id=o.org,
                actor_id=o.user,
                kind=DecisionKind.wontfix,
                task_ids=task_ids,
                reason=reason,
            )
        ).row.id


async def _words_decide_nothing(o: _Org, body: str) -> None:
    """Text is never a decision (eighth verification of task b871a510): a
    person's comment and a person's decision about another task, both with
    ``body`` (``{code}`` is the victim's code), do not let a model close the
    victim as wontfix, and the model cannot record a decision of its own."""
    from mycelium_core.errors import ForbiddenError

    victim, other = await o.task(), await o.task()
    checker = await _in_station_checked_by(o, victim)
    text = body.format(code=victim.hex[:8])
    comment = await _comment(o, PERSON, other, text)
    decision = await _decide(o, PERSON, [other], text)
    for cited, why in ((comment, "decision_not_found"), (decision, "decision_not_about_the_task")):
        with pytest.raises(DomainError) as exc:
            await _close(o, victim, "wontfix", checker, decision_id=cited)
        assert refusal_params(exc.value.params) == {"reason": why}, text
    with pytest.raises(ForbiddenError):
        await _decide(o, AGENT, [victim], text)


async def test_a_person_as_verifier_keeps_the_close_for_the_person(_embedder: None) -> None:
    """A person named as verifier asked to check the work: the checker that
    did not author it is refused all the same, and the person closes.

    theory/Close.sym, ``MODEL_CLOSES_ONLY_OTHERS_WORK``, the verifier's
    conjunct (``~VP a``): observed failing on 2026-12-09 with the refusal of
    a person as verifier removed from assert_may_close (verification of task
    afe570cd)."""
    o = await _org()
    task_id = await o.task()
    checker = await _in_station_checked_by(o, task_id)
    await _set_verifier(o, PERSON, task_id, await _person_identity(o))
    with pytest.raises(ConflictError) as exc:
        await o.move(AGENT, task_id, "closed", checker)
    assert exc.value.code == MessageCode.TASK_CLOSE_VERIFIER_IS_PERSON
    # Every close, not only ``done``: the person's check is of the task.
    with pytest.raises(ConflictError) as exc:
        await _close(o, task_id, "duplicate", checker, duplicate_of=await o.task())
    assert exc.value.code == MessageCode.TASK_CLOSE_VERIFIER_IS_PERSON
    await o.move(PERSON, task_id, "closed")


async def test_a_model_names_a_person_as_verifier_but_never_removes_one(
    _embedder: None,
) -> None:
    """An agent sets the person as verifier when the person asks it to; it
    may not clear or replace them, or it could clear its own way to the
    close. The person can."""
    o = await _org()
    task_id = await o.task()
    person, agent = await _person_identity(o), await _agent_identity(o)
    await _set_verifier(o, AGENT, task_id, person)
    with pytest.raises(ForbiddenError) as exc:
        await _set_verifier(o, AGENT, task_id, None)
    assert exc.value.code == MessageCode.TASK_VERIFIER_PERSON_ONLY
    with pytest.raises(ForbiddenError):
        await _set_verifier(o, AGENT, task_id, agent)
    await _set_verifier(o, PERSON, task_id, agent)
    # An agent verifier is no person's request: a model may change it.
    await _set_verifier(o, AGENT, task_id, None)


async def test_an_agent_as_verifier_does_not_stop_the_close(_embedder: None) -> None:
    o = await _org()
    task_id = await o.task()
    checker = await _in_station_checked_by(o, task_id)
    await _set_verifier(o, PERSON, task_id, await _agent_identity(o))
    await o.move(AGENT, task_id, "closed", checker)


async def test_the_assignee_is_not_the_verifier(_embedder: None) -> None:
    """Measured on 2026-12-07: 4 of the 24 tasks in verify had the person as
    assignee, inherited from the work. Reading the assignee as the verifier
    would have stopped them; it is not read."""
    o = await _org()
    task_id = await o.task()
    person = await _person_identity(o)
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        task = await tasks_svc.get_task(s, org_id=o.org, task_id=task_id)
        assert task.assignee_id == person
        assert task.verifier_id is None
    checker = await _in_station_checked_by(o, task_id)
    await o.move(AGENT, task_id, "closed", checker)


async def test_a_duplicate_is_closed_naming_the_task_it_duplicates(_embedder: None) -> None:
    o = await _org()
    task_id, original = await o.task(), await o.task()
    checker = await _in_station_checked_by(o, task_id)
    with pytest.raises(ConflictError) as exc:
        await o.move(AGENT, task_id, "duplicate", checker)
    assert refusal_params(exc.value.params) == {"missing": "duplicate_of"}
    with pytest.raises(DomainError) as derr:
        await _close(o, task_id, "duplicate", checker, duplicate_of=task_id)
    assert refusal_params(derr.value.params) == {"reason": "duplicate_of_itself"}
    with pytest.raises(DomainError) as derr:
        await _close(o, task_id, "duplicate", checker, duplicate_of=uuid.uuid4())
    assert refusal_params(derr.value.params) == {"reason": "duplicate_of_not_found"}
    await _close(o, task_id, "duplicate", checker, duplicate_of=original)
    assert (await _last_move(o, task_id)).diff["check"]["duplicate_of"] == str(original)


async def test_naming_what_the_state_does_not_ask_for_is_refused(_embedder: None) -> None:
    o = await _org()
    task_id, other = await o.task(), await o.task()
    checker = await _in_station_checked_by(o, task_id)
    with pytest.raises(DomainError) as exc:
        await _close(o, task_id, "closed", checker, duplicate_of=other)
    assert refusal_params(exc.value.params) == {"reason": "duplicate_of_not_asked"}
    by_person = await _decide(o, PERSON, [task_id], "a decision nobody asked for")
    with pytest.raises(DomainError) as exc:
        await _close(o, task_id, "duplicate", checker, decision_id=by_person)
    assert refusal_params(exc.value.params) == {"reason": "decision_not_asked"}
    with pytest.raises(DomainError) as exc:
        await _close(o, task_id, "working", checker, duplicate_of=other)
    assert refusal_params(exc.value.params) == {"reason": "not_a_close"}


async def test_wontfix_needs_a_decision_a_person_recorded(_embedder: None) -> None:
    """Abandoning the whole scope is the person's to decide: the checker
    cites the decision the person recorded. A model recording one, even
    under the person's account, is refused, by the service and by the
    database; a comment is no decision at all (eighth verification of
    b871a510: the decision is an act, not a text)."""
    from sqlalchemy import text
    from sqlalchemy.exc import DBAPIError

    from mycelium_core.errors import ForbiddenError

    o = await _org()
    task_id = await o.task()
    checker = await _in_station_checked_by(o, task_id)
    with pytest.raises(ConflictError) as exc:
        await o.move(AGENT, task_id, "wontfix", checker)
    assert refusal_params(exc.value.params) == {"missing": "person_decision"}
    for model in (AGENT, REST_AGENT, {"actor_kind": "human_telegram"}):
        with pytest.raises(ForbiddenError) as forbidden:
            await _decide(o, model, [task_id])
        assert forbidden.value.code == MessageCode.PERSON_DECISION_PERSON_ONLY
    person = await _person_identity(o)
    # Past the service: the database admits a decision only from a session
    # acting as the person it names.
    for model in (AGENT, REST_AGENT, {"actor_kind": "human_telegram"}):
        with pytest.raises(DBAPIError, match="written by the person who decides"):
            async with o.session(model) as s:  # type: ignore[attr-defined]
                await s.execute(
                    text(
                        "INSERT INTO person_decisions (id, org_id, decided_by_identity_id, kind, "
                        "reason) VALUES (gen_random_uuid(), :o, :p, 'wontfix', 'drop')"
                    ),
                    {"o": o.org, "p": person},
                )
    by_comment = await _comment(o, PERSON, task_id, "drop it, the new design supersedes it")
    with pytest.raises(DomainError) as derr:
        await _close(o, task_id, "wontfix", checker, decision_id=by_comment)
    assert derr.value.code == MessageCode.TASK_CLOSE_EVIDENCE_INVALID
    assert refusal_params(derr.value.params) == {"reason": "decision_not_found"}
    decided = await _decide(o, PERSON, [task_id], "the new design supersedes it")
    await _close(o, task_id, "wontfix", checker, decision_id=decided)
    check = (await _last_move(o, task_id)).diff["check"]
    assert check["decision_id"] == str(decided)
    assert check["decided_by_identity_id"] == str(person)


async def test_a_person_closes_as_wontfix_freely(_embedder: None) -> None:
    o = await _org()
    task_id = await o.task()
    await o.move(PERSON, task_id, "working")
    await o.move(PERSON, task_id, "wontfix")


async def test_a_reopen_starts_a_round_the_earlier_author_may_check(
    _embedder: None,
) -> None:
    """The author of the first round's work did none of the second's: after
    the person reopens the task and another worker redoes it, the first
    author checks it. The second round's author may not."""
    o = await _org()
    task_id = await o.task()
    first, second = await o.worker("first"), await o.worker("second")
    checker = await o.worker("checker")
    await o.work_and_hand_off(task_id, first)
    await o.take(AGENT, task_id, checker)
    await o.move(AGENT, task_id, "closed", checker)
    await o.move(PERSON, task_id, "working")
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        assert (await tasks_svc.get_task(s, org_id=o.org, task_id=task_id)).work_round == 1
    await o.take(AGENT, task_id, second)
    await o.move(AGENT, task_id, "checking", second)
    await o.take(AGENT, task_id, second)
    with pytest.raises(ConflictError) as exc:
        await o.move(AGENT, task_id, "closed", second)
    assert exc.value.code == MessageCode.LEASE_SELF_VERIFICATION
    await o.release(AGENT, task_id, second)
    await o.take(AGENT, task_id, first)
    await o.move(AGENT, task_id, "closed", first)


async def test_a_rejection_does_not_make_the_checker_an_author(_embedder: None) -> None:
    """A checker that sends the work back held the task only in the station:
    it checks the rework. Sending it back is not a reopen, so the author of
    the work is still its author."""
    o = await _org()
    task_id = await o.task()
    author, checker = await o.worker("author"), await o.worker("checker")
    await o.work_and_hand_off(task_id, author)
    await o.take(AGENT, task_id, checker)
    await o.move(AGENT, task_id, "working", checker, report=SENT_BACK)
    await o.take(AGENT, task_id, author)
    await o.move(AGENT, task_id, "checking", author)
    await o.take(AGENT, task_id, checker)
    await o.move(AGENT, task_id, "closed", checker)


async def test_the_same_model_behind_a_second_worker_is_not_seen(_embedder: None) -> None:
    """The declared limit (docs/adr/0072, 0102): the guard tells workers
    apart, not models. One credential opens a second worker and checks the
    first one's work, and the close goes through."""
    o = await _org()
    task_id = await o.task()
    first, second = await o.worker("same-model-1"), await o.worker("same-model-2")
    await o.work_and_hand_off(task_id, first)
    await o.take(AGENT, task_id, second)
    await o.move(AGENT, task_id, "closed", second)


async def test_the_queue_of_a_station_skips_the_round_s_author(_embedder: None) -> None:
    """``pull`` reads the same rule as the close (``round_author``), so it does
    not hand a worker a task the close would refuse it."""
    from mycelium_core.errors import NotFoundError

    o = await _org()
    task_id = await o.task()
    w = await o.worker("author")
    await o.move(PERSON, task_id, "working")
    await o.take(AGENT, task_id, w)
    await o.release(AGENT, task_id, w)
    await o.move(PERSON, task_id, "checking")
    async with o.session(AGENT) as s:  # type: ignore[attr-defined]
        with pytest.raises(NotFoundError):
            await leases_svc.pull(
                s, org_id=o.org, actor_id=o.user, state_id=o.states["checking"], worker_id=w
            )
    other = await o.worker("other")
    async with o.session(AGENT) as s:  # type: ignore[attr-defined]
        task, _ = await leases_svc.pull(
            s, org_id=o.org, actor_id=o.user, state_id=o.states["checking"], worker_id=other
        )
    assert task.id == task_id


# ----- work held with no worker (verification of b871a510) ----------------


async def test_a_model_takes_only_under_a_worker(_embedder: None) -> None:
    """A model names a worker to take a task, by acquire and by pull; a
    person's own session takes without one (third verification of
    b871a510: work done with no worker belongs to no session)."""
    o = await _org()
    task_id = await o.task()
    await o.move(PERSON, task_id, "working")
    for who in (AGENT, REST_AGENT, TELEGRAM, STDIO):
        with pytest.raises(ForbiddenError) as exc:
            await o.take(who, task_id, None)  # type: ignore[arg-type]
        assert exc.value.code == MessageCode.LEASE_NEEDS_WORKER
        async with o.session(who) as s:  # type: ignore[attr-defined]
            with pytest.raises(ForbiddenError):
                await leases_svc.pull(
                    s, org_id=o.org, actor_id=o.user, state_id=o.states["working"]
                )
    await o.take(PERSON, task_id, None)  # type: ignore[arg-type]


async def test_work_without_a_worker_binds_its_principal(_embedder: None) -> None:
    """A lease with no worker on record makes an author of every worker of
    its principal, whatever token opens it: another token of the same person
    is the same principal, and the old test that let it check the work
    (``..._binds_only_its_own_credential``) asserted the hole a reissued CLI
    login went through (third verification of b871a510). An assistant is
    another principal and checks it; a person's own lease, taken with no
    token, makes no worker an author.

    theory/Close.sym, ``RC_KEEPS`` and ``MODEL_CLOSES_ONLY_OTHERS_WORK``: observed failing on
    2026-12-08 with round_author ignoring a take with no worker, and again with the self-
    verification refusal removed from assert_may_close.
    """
    o = await _org()
    task_id = await o.task()
    await o.move(PERSON, task_id, "working")
    await o.handed_in_without_a_worker(AGENT, task_id)
    same_person = await o.worker("same person", REST_AGENT)
    await o.take(REST_AGENT, task_id, same_person)
    with pytest.raises(ConflictError) as exc:
        await o.move(REST_AGENT, task_id, "closed", same_person)
    # No principal but the author's can check yet, so the round is the
    # person's (theory/Close.sym ``NO_OTHER_GOES_TO_PERSON``, docs/adr/0124);
    # once the assistant exists it is not, and the self-verification refusal
    # below is the one left.
    assert exc.value.code == MessageCode.TASK_CLOSE_NEEDS_PERSON
    await o.release(REST_AGENT, task_id, same_person)
    bot, _ = await _assistant_session(o, "bot")
    other = await o.worker("assistant", bot)
    await o.take(bot, task_id, other)
    await o.move(bot, task_id, "closed", other)

    by_person = await o.task()
    await o.move(PERSON, by_person, "working")
    await o.take(PERSON, by_person, None)  # type: ignore[arg-type]
    await o.move(PERSON, by_person, "checking")
    checker = await o.worker("checker")
    await o.take(AGENT, by_person, checker)
    await o.move(AGENT, by_person, "closed", checker)


# ----- a decision is about the task it closes (verification of b871a510) --


async def test_a_decision_counts_for_the_tasks_it_lists_and_no_other(
    _embedder: None,
) -> None:
    """Which tasks a decision is about is the list the person submitted:
    one decision closes every task it lists (the route of a set of
    closes), and none it does not, whatever its reason says. A decision of
    another workspace is not found; nobody adds a task to a decision after
    it was recorded, the person included (third to seventh verifications
    of b871a510 read the task from a comment's text, and each found a way
    to name one the person had not decided about)."""
    from sqlalchemy import text
    from sqlalchemy.exc import DBAPIError

    o = await _org()
    listed, also, unlisted = await o.task(), await o.task(), await o.task()
    decided = await _decide(o, PERSON, [listed, also], f"drop @{unlisted.hex[:8]} too")
    for task_id in (listed, also):
        checker = await _in_station_checked_by(o, task_id, decided)
        await _close(o, task_id, "wontfix", checker, decision_id=decided)
    checker = await _in_station_checked_by(o, unlisted)
    with pytest.raises(DomainError) as exc:
        await _close(o, unlisted, "wontfix", checker, decision_id=decided)
    assert refusal_params(exc.value.params) == {"reason": "decision_not_about_the_task"}
    for who in (PERSON, AGENT):
        with pytest.raises(DBAPIError, match="written with it"):
            async with o.session(who) as s:  # type: ignore[attr-defined]
                await s.execute(
                    text(
                        "INSERT INTO person_decision_tasks (org_id, decision_id, task_id) "
                        "VALUES (:o, :d, :t)"
                    ),
                    {"o": o.org, "d": decided, "t": unlisted},
                )
    # Nor is it rewritten: the application may not update or delete it.
    for sql in (
        "UPDATE person_decisions SET reason = 'keep it' WHERE id = :d",
        "DELETE FROM person_decision_tasks WHERE decision_id = :d",
    ):
        with pytest.raises(DBAPIError, match="permission denied"):
            async with o.session(PERSON) as s:  # type: ignore[attr-defined]
                await s.execute(text(sql), {"d": decided})

    other = await _org()
    foreign = await _decide(other, PERSON, [await other.task()])
    with pytest.raises(DomainError) as exc:
        await _close(o, unlisted, "wontfix", checker, decision_id=foreign)
    assert refusal_params(exc.value.params) == {"reason": "decision_not_found"}


async def _run_moves(o: _Org, task_id: uuid.UUID, state: str, principal: uuid.UUID | None) -> None:
    """A dispatched run of the task moves it, holding nothing, as
    ``agent_runtime._run_tool('set_task_state')`` does. ``principal`` is the
    one ``agent_runtime.start_run`` fixes on the run, which also mints the
    run's worker; None is a run nothing started, so nothing minted it a
    worker either. Such a run writes on a task only with the rule that asks
    a model for a worker off (the rollback docs/adr/0115 names), or did
    before migration 0079: that is how its move is on record, with no
    worker. Minting it one here played a run nobody can produce, a hosted
    worker acting for nobody, once the move recorded the worker of the
    call (verification of task 06283377): ``tests_helpers.a_run_nothing_started``."""
    from contextlib import nullcontext

    from mycelium_core.db import with_actor
    from mycelium_core.models.agent_run import AgentRun, AgentRunStatus

    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        run = AgentRun(
            org_id=o.org,
            task_id=task_id,
            status=AgentRunStatus.running,
            principal_identity_id=principal,
        )
        s.add(run)
        await s.flush()
        run_id = run.id
    version = await o.version(task_id)
    with a_run_nothing_started() if principal is None else nullcontext():
        async with o.session(PERSON) as s:  # type: ignore[attr-defined]
            async with with_actor(s, actor_kind="agent_run", actor_subject_id=str(run_id)):
                if principal is not None:
                    # What the run's host does at its start (docs/adr/0115).
                    await host_worker(s, o.org, o.user, "agent_run", str(run_id))
                await handoff_if_owed(
                    s, org_id=o.org, actor_id=o.user, task_id=task_id, into_state_id=o.states[state]
                )
                await tasks_svc.set_state(
                    s,
                    org_id=o.org,
                    actor_id=o.user,
                    task_id=task_id,
                    expected_version=version,
                    state_id=o.states[state],
                    report=await contract_passed(s, task_id, o.states[state], None),
                )


async def test_a_move_a_model_made_holding_nothing_makes_its_principal_an_author(
    _embedder: None,
) -> None:
    """Authorship is read from the moves as well as the leases (``TaskMove``,
    fifth verification of b871a510). A run of a task assigned to assistant
    ``bot`` moves it into the station holding nothing: the run acts for
    ``bot``, so no worker of ``bot`` closes it, and another assistant does.
    A run of a task no assistant is assigned to acts for nobody the server
    can name: no model closes that round, a person does. A Telegram turn
    acts for the person: an agent token of the person does not close it.

    The principal is the run's, fixed at its start: a reassignment after the
    move changes nothing. A run of a task bound to no assistant acts for the
    workspace's runtime, so another model checks it. A run nothing started
    acts for nobody: no worker is its author, the close answers
    ``task.close_needs_person``, the queue skips the task and the person is
    told (sixth verification of task b871a510).

    theory/Close.sym, ``RECORDED_MOVE_KEEPS``: observed failing on 2026-12-08 with round_author
    reading takes only, not a model's moves; it fails too with round_needs_person answering
    never.
    """
    from sqlalchemy import update

    from mycelium_core.models.identity import Identity
    from mycelium_core.models.task import Task
    from mycelium_core.services import escalations as escalations_svc
    from mycelium_core.services import identities as identities_svc

    o = await _org()
    bot, bot_id = await _assistant_session(o, "bot")
    other, _ = await _assistant_session(o, "other")

    assigned = await o.task()
    await o.move(PERSON, assigned, "working")
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        ident = (
            await s.execute(select(Identity.id).where(Identity.ai_assistant_id == bot_id))
        ).scalar_one()
        await s.execute(update(Task).where(Task.id == assigned).values(assignee_id=ident))
    await _run_moves(o, assigned, "checking", ident)
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        await s.execute(update(Task).where(Task.id == assigned).values(assignee_id=None))
    own = await o.worker("own", bot)
    await o.take(bot, assigned, own)
    with pytest.raises(ConflictError) as exc:
        await o.move(bot, assigned, "closed", own)
    assert exc.value.code == MessageCode.LEASE_SELF_VERIFICATION
    await o.release(bot, assigned, own)
    checker = await o.worker("checker", other)
    await o.take(other, assigned, checker)
    await o.move(other, assigned, "closed", checker)

    by_runtime = await o.task()
    await o.move(PERSON, by_runtime, "working")
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        runtime = await identities_svc.workspace_runtime(s, org_id=o.org, owner_id=o.user)
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        again = await identities_svc.workspace_runtime(s, org_id=o.org, owner_id=o.user)
    assert again == runtime
    await _run_moves(o, by_runtime, "checking", runtime)
    stranger = await o.worker("stranger", other)
    await o.take(other, by_runtime, stranger)
    await o.move(other, by_runtime, "closed", stranger)

    unnamed = await o.task()
    await o.move(PERSON, unnamed, "working")
    await _run_moves(o, unnamed, "checking", None)
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        assert await escalations_svc.round_is_a_persons(s, task_id=unnamed)
        waiting = await escalations_svc.waiting_for_a_person(s, org_id=o.org, actor_id=o.user)
    assert (unnamed, [], True) in [(t.id, r, p) for t, r, p in waiting]
    anyone = await o.worker("anyone", other)
    with pytest.raises(NotFoundError):
        async with o.session(other) as s:  # type: ignore[attr-defined]
            await leases_svc.pull(
                s, org_id=o.org, actor_id=o.user, state_id=o.states["checking"], worker_id=anyone
            )
    # It stops nothing: a model takes it, and is told the close is a person's.
    await o.take(other, unnamed, anyone)
    with pytest.raises(ConflictError) as exc:
        await o.move(other, unnamed, "closed", anyone)
    assert exc.value.code == MessageCode.TASK_CLOSE_NEEDS_PERSON
    await o.release(other, unnamed, anyone)
    await o.move(PERSON, unnamed, "closed")
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        assert not await escalations_svc.round_is_a_persons(s, task_id=unnamed)

    by_turn = await o.task()
    await o.move(PERSON, by_turn, "working")
    await o.move(TELEGRAM, by_turn, "checking")
    late = await o.worker("late")
    await o.take(AGENT, by_turn, late)
    with pytest.raises(ConflictError) as exc:
        await o.move(AGENT, by_turn, "closed", late)
    assert exc.value.code == MessageCode.LEASE_SELF_VERIFICATION
    await o.release(AGENT, by_turn, late)
    assistant = await o.worker("assistant", bot)
    await o.take(bot, by_turn, assistant)
    await o.move(bot, by_turn, "closed", assistant)


async def test_a_persons_move_makes_no_worker_an_author(_embedder: None) -> None:
    """A person's move is the person's work, recorded but read by no
    worker's authorship: the person moves the task through ``working`` into
    the station, and an agent token of the same person, the same principal,
    checks it."""
    o = await _org()
    task_id = await o.task()
    await o.move(PERSON, task_id, "working")
    await o.move(PERSON, task_id, "checking")
    checker = await o.worker("checker")
    await o.take(AGENT, task_id, checker)
    await o.move(AGENT, task_id, "closed", checker)


async def test_a_move_out_of_a_station_is_a_check_not_work(_embedder: None) -> None:
    """A model sending the work back from the station is not its author by
    that move: the move is recorded as leaving a station, and the rework is
    checked by the worker that sent it back."""
    o = await _org()
    task_id = await o.task()
    author = await o.worker("author")
    await o.move(PERSON, task_id, "working")
    await o.take(AGENT, task_id, author)
    await o.move(AGENT, task_id, "checking", author)
    bot, _ = await _assistant_session(o, "bot")
    checker = await o.worker("checker", bot)
    await o.take(bot, task_id, checker)
    await o.move(bot, task_id, "working", checker, SENT_BACK)
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        authors = await _authors(s, task_id)
    assert checker not in authors and author in authors


async def _authors(s: object, task_id: uuid.UUID) -> list[uuid.UUID]:
    from mycelium_core.services import verifications as verifications_svc

    return [
        a.worker_id
        for a in await verifications_svc.round_authors(s, task_id=task_id)  # type: ignore[arg-type]
    ]


async def test_a_change_of_workflow_never_puts_a_task_into_a_state_that_closes_work(
    _embedder: None,
) -> None:
    """A task moved to a project whose workflow has a same-named state that
    closes work goes to that workflow's initial state instead, whoever moves
    it, a person included: closing work is a move the close guard asks
    about, and a change of workflow asks nothing (fifth verification of
    b871a510; theory/Close.sym, REALIGN). A state that closes work still
    maps to its counterpart. The realignment is recorded as a move by
    whoever caused it (``TaskMove``).

    theory/Close.sym, ``REALIGN_NEVER_CLOSES`` (the AGENT pass) and ``REALIGNP_NEVER_CLOSES``
    (the PERSON pass): observed failing on 2026-12-08 with counterpart_state allowing a state
    that closes work.
    """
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
        states = {st.name: st for st in await wf_svc.get_states(s, b.id)}
    for who in (AGENT, PERSON):
        task_id = await o.task()
        await o.move(PERSON, task_id, "working")
        worker = await o.worker("realign") if who is AGENT else None
        async with o.session(who, worker) as s:  # type: ignore[attr-defined]
            await tasks_svc.attach_tag(
                s, org_id=o.org, actor_id=o.user, task_id=task_id, tag_id=project.id
            )
        async with o.session(PERSON) as s:  # type: ignore[attr-defined]
            task = await tasks_svc.get_task(s, org_id=o.org, task_id=task_id)
        assert task.state_id == states["queued"].id, who
        async with o.session(PERSON) as s:  # type: ignore[attr-defined]
            moves = (
                await s.execute(
                    select(TaskMove.mover_class, TaskMove.from_station).where(
                        TaskMove.task_id == task_id, TaskMove.into_state_id == task.state_id
                    )
                )
            ).all()
        # The realignment is a move like any other, recorded with its mover.
        assert [tuple(m) for m in moves] == [("agent" if who is AGENT else "person", False)], who
    done = await o.task()
    await o.move(PERSON, done, "working")
    await o.move(PERSON, done, "closed")
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        await tasks_svc.attach_tag(
            s, org_id=o.org, actor_id=o.user, task_id=done, tag_id=project.id
        )
        task = await tasks_svc.get_task(s, org_id=o.org, task_id=done)
    assert task.state_id == states["closed"].id


async def test_a_lease_a_model_took_with_no_worker_is_given_back_by_its_principal(
    _embedder: None,
) -> None:
    """A lease a model's credential took with no worker, before a worker was
    required, is held by nobody now. Its principal is told the work needs a
    worker when it renews it or moves the task under it, never that it holds
    nothing or that the person holds it; it gives the lease back with any of
    its tokens, and taking the task again under a worker replaces it. Another
    principal is refused all of it."""
    o = await _org()
    task_id = await o.task()
    await o.move(PERSON, task_id, "working")
    await _plant_workerless(o, AGENT, task_id)
    for door in ("renew", "move"):
        with pytest.raises(ForbiddenError) as exc:
            if door == "renew":
                async with o.session(REST_AGENT) as s:  # type: ignore[attr-defined]
                    await leases_svc.renew(s, org_id=o.org, actor_id=o.user, task_id=task_id)
            else:
                await o.move(REST_AGENT, task_id, "checking", None)
        assert exc.value.code == MessageCode.LEASE_NEEDS_WORKER, door
    bot, _ = await _assistant_session(o, "bot")
    with pytest.raises(ForbiddenError) as exc:
        async with o.session(bot) as s:  # type: ignore[attr-defined]
            await leases_svc.release(
                s, org_id=o.org, actor_id=o.user, task_id=task_id, reason=LeaseRelease.explicit
            )
    assert exc.value.code == MessageCode.LEASE_NOT_HELD
    async with o.session(REST_AGENT) as s:  # type: ignore[attr-defined]
        await leave_handoff(s, org_id=o.org, actor_id=o.user, task_id=task_id)
        given = await leases_svc.release(
            s, org_id=o.org, actor_id=o.user, task_id=task_id, reason=LeaseRelease.explicit
        )
    assert given is not None

    again = await o.task()
    await o.move(PERSON, again, "working")
    await _plant_workerless(o, AGENT, again)
    w = await o.worker("w", REST_AGENT)
    await o.take(REST_AGENT, again, w)
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        live = await leases_svc.live_lease(s, task_id=again)
    assert live is not None and live.holder_worker_id == w


async def _plant_workerless(o: _Org, who: dict[str, str], task_id: uuid.UUID) -> None:
    """A lease ``who``'s credential holds with no worker, as on record from
    before 2.6: taken by the person, given the credential and principal,
    and recorded as a take as migration 0063 records it."""
    from sqlalchemy import update

    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        await leases_svc.acquire(s, org_id=o.org, actor_id=o.user, task_id=task_id)
    async with o.session(who) as s:  # type: ignore[attr-defined]
        token_id = (await caller_svc.current(s)).token_id
        identity_id = await workers_svc.caller_identity(
            s, org_id=o.org, actor_id=o.user, token_id=token_id
        )
    as_owner(
        update(TaskLease)
        .where(TaskLease.task_id == task_id, TaskLease.released_at.is_(None))
        .values(holder_token_id=token_id, holder_identity_id=identity_id)
    )
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        await s.execute(text(_takes_from_leases()), {"t": task_id})


async def _comment_on_a_note(o: _Org, text: str, body: str) -> uuid.UUID:
    from mycelium_core.models.note import NoteKind
    from mycelium_core.services import annotations as annotations_svc
    from mycelium_core.services import note_parts as note_parts_svc
    from mycelium_core.services import notes as notes_svc

    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        note = await notes_svc.create_note(
            s, org_id=o.org, actor_id=o.user, kind=NoteKind.text, text=text
        )
        part = (await note_parts_svc.list_parts(s, org_id=o.org, note_id=note.id))[0]
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        return (
            await annotations_svc.create_comment(
                s, org_id=o.org, actor_id=o.user, doc_kind="note_part", doc_id=part.id, body=body
            )
        ).id


async def test_the_record_names_the_decision_not_its_words(_embedder: None) -> None:
    """The activity row of the move and the record of the check name the
    decision and who made it, not its reason, which may speak of other
    tasks and other projects."""
    from mycelium_core.models.verification import Verification

    o = await _org()
    task_id = await o.task()
    checker = await _in_station_checked_by(o, task_id)
    decided = await _decide(o, PERSON, [task_id], "drop it, superseded by the new design")
    await _close(o, task_id, "wontfix", checker, decision_id=decided)
    check = (await _last_move(o, task_id)).diff["check"]
    assert check["decision_id"] == str(decided)
    assert check["decided_by_identity_id"] == str(await _person_identity(o))
    assert "superseded" not in str(check)
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        row = (
            await s.execute(select(Verification).where(Verification.task_id == task_id))
        ).scalar_one()
    assert row.decision_id == decided


# ----- the original of a duplicate holds the work (verification of b871a510)


async def test_two_concurrent_duplicates_of_each_other_close_one(_embedder: None) -> None:
    """Two checkers close A as a duplicate of B and B as a duplicate of A, in
    two transactions open at once. The first holds both rows until it
    commits; the second waits for them, then reads A closed as a duplicate,
    and is refused: one task keeps the work."""
    import asyncio

    o = await _org()
    a, b = await o.task(), await o.task()
    checker_a = await _in_station_checked_by(o, a)
    checker_b = await _in_station_checked_by(o, b)
    va, vb = await o.version(a), await o.version(b)
    first_moved = asyncio.Event()

    async def first() -> None:
        async with o.session(AGENT) as s:  # type: ignore[attr-defined]
            await tasks_svc.set_state(
                s,
                org_id=o.org,
                actor_id=o.user,
                task_id=a,
                expected_version=va,
                state_id=o.states["duplicate"],
                worker_id=checker_a,
                duplicate_of=b,
                report=await contract_passed(s, a, o.states["duplicate"], None),
            )
            first_moved.set()
            # Long enough for the second to reach the rows and wait on them.
            await asyncio.sleep(0.5)

    async def second() -> str:
        await first_moved.wait()
        try:
            async with o.session(AGENT) as s:  # type: ignore[attr-defined]
                await tasks_svc.set_state(
                    s,
                    org_id=o.org,
                    actor_id=o.user,
                    task_id=b,
                    expected_version=vb,
                    state_id=o.states["duplicate"],
                    worker_id=checker_b,
                    duplicate_of=a,
                    report=await contract_passed(s, b, o.states["duplicate"], None),
                )
        except DomainError as exc:
            return str(exc.params.get("reason"))
        return "closed"

    _, outcome = await asyncio.gather(first(), second())
    assert outcome == "duplicate_of_closed"


async def test_a_duplicate_names_an_original_that_holds_the_work(_embedder: None) -> None:
    """A task closed as wontfix holds no work, so nothing is its duplicate
    (the mutual duplicate is test_two_tasks_cannot_each_be_the_duplicate_of_
    the_other); a task closed as done holds it, and is."""
    o = await _org()
    dropped, finished = await o.task(), await o.task()
    checker = await _in_station_checked_by(o, dropped)
    decision = await _decide(o, PERSON, [dropped], "not doing this")
    await _close(o, dropped, "wontfix", checker, decision_id=decision)
    checker = await _in_station_checked_by(o, finished)
    await o.move(AGENT, finished, "closed", checker)

    task_id = await o.task()
    checker = await _in_station_checked_by(o, task_id)
    with pytest.raises(DomainError) as exc:
        await _close(o, task_id, "duplicate", checker, duplicate_of=dropped)
    assert refusal_params(exc.value.params) == {"reason": "duplicate_of_closed"}
    await _close(o, task_id, "duplicate", checker, duplicate_of=finished)


async def test_an_archived_task_is_not_an_original(_embedder: None) -> None:
    """An archived task is out of every view that lists work by default, the
    web's original picker included, so the server refuses it as an original
    with its own reason, as it refuses a deleted one; unarchived, it is one
    again."""
    o = await _org()
    original = await o.task()
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        await tasks_svc.archive_task(
            s,
            org_id=o.org,
            actor_id=o.user,
            task_id=original,
            expected_version=await o.version(original),
        )
    task_id = await o.task()
    checker = await _in_station_checked_by(o, task_id)
    with pytest.raises(DomainError) as exc:
        await _close(o, task_id, "duplicate", checker, duplicate_of=original)
    assert refusal_params(exc.value.params) == {"reason": "duplicate_of_archived"}
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        await tasks_svc.archive_task(
            s,
            org_id=o.org,
            actor_id=o.user,
            task_id=original,
            expected_version=await o.version(original),
            archived=False,
        )
    await _close(o, task_id, "duplicate", checker, duplicate_of=original)


async def test_the_database_records_every_move_whatever_wrote_it(_embedder: None) -> None:
    """Every change of ``tasks.state_id`` is recorded by the database
    (``trg_tasks_record_move``, migration 0063), so a path written later
    cannot forget it (sixth verification of b871a510). A write the service
    did not arm is a model's work with no worker armed for the move and a
    principal nobody named: only a person closes that round. What the service arms is for
    one task and one write: it is spent by the first, and not inherited by
    a write of another task."""
    from sqlalchemy import update

    from mycelium_core.models.task import Task

    o = await _org()
    task_id = await o.task()
    other = await o.task()
    # The model's session names a worker, as every write of a model with a
    # credential of its own on a task must (docs/adr/0115); naming one is
    # not arming a move, so the move still records none.
    unarmed = await o.worker("unarmed")
    async with o.session(AGENT, unarmed) as s:  # type: ignore[attr-defined]
        await s.execute(update(Task).where(Task.id == task_id).values(state_id=o.states["working"]))
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        await s.execute(update(Task).where(Task.id == other).values(state_id=o.states["working"]))
    worker = await o.worker("armed")
    async with o.session(AGENT, worker) as s:  # type: ignore[attr-defined]
        await leases_svc.arm_move(s, org_id=o.org, actor_id=o.user, task_id=task_id)
        await s.execute(update(Task).where(Task.id == other).values(state_id=o.states["checking"]))
        await s.execute(
            update(Task).where(Task.id == task_id).values(state_id=o.states["checking"])
        )
        await s.execute(update(Task).where(Task.id == task_id).values(state_id=o.states["working"]))
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        rows = (
            await s.execute(
                select(
                    TaskMove.task_id,
                    TaskMove.mover_class,
                    TaskMove.worker_id,
                    TaskMove.principal_named,
                    TaskMove.from_station,
                ).where(TaskMove.task_id.in_([task_id, other]))
            )
        ).all()
    got = sorted((str(r[0]), r[1], str(r[2]), r[3], r[4]) for r in rows)
    want = sorted(
        (str(t), c, str(w), n, f)
        for t, c, w, n, f in (
            (task_id, "agent", None, False, False),
            (other, "person", None, False, False),
            (other, "agent", None, False, False),
            (task_id, "agent", worker, True, False),
            (task_id, "agent", None, False, True),
        )
    )
    assert got == want


async def test_the_worker_a_move_names_is_the_callers_whatever_the_setting(
    _embedder: None,
) -> None:
    """With possession not required of agents, a move still names only the
    caller's own open worker: the move is recorded under it, and another
    caller's worker would become the author of work it never did (sixth
    verification of b871a510)."""
    from mycelium_core.config import get_settings

    o = await _org()
    task_id = await o.task()
    foreign = await o.worker("foreign", REST_AGENT)
    settings = get_settings()
    settings.task_lease_required_for_agents = False
    try:
        with pytest.raises(NotFoundError):
            await o.move(AGENT, task_id, "working", foreign)
        own = await o.worker("own")
        await o.move(AGENT, task_id, "working", own)
    finally:
        settings.task_lease_required_for_agents = True


async def test_each_reason_waits_on_its_own(_embedder: None) -> None:
    """An escalation is one reason, with its own question. A person answers
    one question at a time and the others stay open. A round only a person may
    close is no escalation: it shows beside them, read from the moves, and
    stays until the round ends (seventh and eighth verifications of task
    f17b0650).

    theory/Escalate.sym, ``RES_LEAVES_THE_OTHERS``: observed failing on 2026-12-08 with resolve
    closing every open reason.
    """
    from mycelium_core.models.escalation import EscalationReason
    from mycelium_core.operations import OpCtx
    from mycelium_core.operations import escalation as escalation_ops
    from mycelium_core.services import decision_requests as requests_svc
    from mycelium_core.services import escalations as escalations_svc
    from mycelium_core.services.decision_requests import OptionIn, RequestIn

    def reasons(rows: list[Any]) -> set[str]:
        return {r.reason for r in rows}

    o = await _org()
    task_id = await o.task()
    await o.move(PERSON, task_id, "working")
    await _run_moves(o, task_id, "checking", None)
    checker = await o.worker("checker")
    await o.take(AGENT, task_id, checker)
    async with o.session(AGENT) as s:  # type: ignore[attr-defined]
        await escalations_svc.escalate(
            s,
            org_id=o.org,
            actor_id=o.user,
            task_id=task_id,
            reason=EscalationReason.scope,
            request=RequestIn(
                context="The task holds two features.",
                question="Is it split in two?",
                options=[
                    OptionIn(label="Split it", consequence="Two tasks, one per feature."),
                    OptionIn(label="Keep it whole", consequence="Nothing changes."),
                ],
                recommended="Split it",
                recommendation="Each half ships on its own.",
                admits_other=True,
            ),
            worker_id=checker,
        )
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        first = await escalations_svc.open_for(s, task_id=task_id)
        await escalations_svc.set_budget(
            s, org_id=o.org, actor_id=o.user, task_id=task_id, tokens=0, credits=None, seconds=None
        )
        both = await escalations_svc.open_all(s, task_id=task_id)
    assert first is not None and first.reason == EscalationReason.scope.value
    assert reasons(both) == {"scope", "budget"}
    assert all("also" not in r.detail for r in both)
    with pytest.raises(ConflictError) as exc:
        await o.take(AGENT, task_id, checker)
    assert exc.value.code == MessageCode.TASK_ESCALATED

    answered: list[Any] = []

    async def resolve(reason: EscalationReason) -> None:
        async with o.session(PERSON) as s:  # type: ignore[attr-defined]
            esc = next(
                e
                for e in await escalations_svc.open_all(s, task_id=task_id)
                if e.reason == reason.value
            )
            row = await requests_svc.of_escalation(s, esc.id)
            answered.append(
                await requests_svc.answer(
                    s,
                    org_id=o.org,
                    actor_id=o.user,
                    request_id=row.id,
                    digest=row.digest,
                    other="ok",
                )
            )

    await resolve(EscalationReason.scope)
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        assert reasons(await escalations_svc.open_all(s, task_id=task_id)) == {"budget"}
        await escalations_svc.set_budget(
            s,
            org_id=o.org,
            actor_id=o.user,
            task_id=task_id,
            tokens=None,
            credits=None,
            seconds=None,
        )
    await resolve(EscalationReason.budget)

    async def shown() -> escalation_ops.EscalationStateOut:
        async with o.session(PERSON) as s:  # type: ignore[attr-defined]
            return await escalation_ops.escalations(
                OpCtx(session=s, org_id=o.org, actor_id=o.user),
                escalation_ops.TaskEscalationsIn(task_id=task_id),
            )

    # What every surface reads: the task does not wait, its round shows.
    now = await shown()
    assert now.waiting is False and now.round_is_a_persons is True
    assert [e for e in now.escalations if e.resolved_at is None] == []
    with pytest.raises(ConflictError) as refused:
        async with o.session(PERSON) as s:  # type: ignore[attr-defined]
            await requests_svc.answer(
                s,
                org_id=o.org,
                actor_id=o.user,
                request_id=answered[-1].id,
                digest=answered[-1].digest,
                other="again",
            )
    assert refused.value.code == MessageCode.DECISION_ALREADY_ANSWERED
    # It stops no check: the checker takes the task again.
    await o.take(AGENT, task_id, checker)
    await o.release(AGENT, task_id, checker)

    # Out of the station the round is still the person's (ninth
    # verification of f17b0650); it ends when a person closes the work.
    await o.move(PERSON, task_id, "working")
    assert (await shown()).round_is_a_persons is True
    await o.move(PERSON, task_id, "checking")
    await o.move(PERSON, task_id, "closed")
    assert (await shown()).round_is_a_persons is False


async def test_work_nobody_can_be_named_for_makes_no_worker_its_author(_embedder: None) -> None:
    """A run nothing started acts for nobody: no worker is an author of its
    work (``round_author``), the round is a person's to close
    (``round_needs_person``), and a check of it records no author and says
    the authors are not known, rather than naming every worker of the
    workspace (sixth verification of b871a510 and 17559804).

    theory/Close.sym, ``RU_KEEPS``: work recorded for nobody makes no worker an author and
    leaves the round to a person. Observed failing on 2026-12-08 with round_needs_person
    answering never.
    """
    from mycelium_core.models.agent_worker import AgentWorker
    from mycelium_core.models.task import Task
    from mycelium_core.models.verification import Verification

    o = await _org()
    task_id = await o.task()
    await o.move(PERSON, task_id, "working")
    await _run_moves(o, task_id, "checking", None)
    checker = await o.worker("checker")
    bystander = await o.worker("bystander")
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        authors = (
            await s.execute(
                select(AgentWorker.id)
                .select_from(Task)
                .join(AgentWorker, AgentWorker.org_id == Task.org_id)
                .where(Task.id == task_id, authorship.round_author(AgentWorker.id))
            )
        ).all()
        needs_person = (
            await s.execute(select(authorship.round_needs_person()).where(Task.id == task_id))
        ).scalar_one()
    assert authors == [] and needs_person
    await o.take(AGENT, task_id, checker)
    await o.move(AGENT, task_id, "working", checker, SENT_BACK)
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        row = (
            await s.execute(select(Verification).where(Verification.task_id == task_id))
        ).scalar_one()
    assert row.author_worker_ids == [] and row.authors_known is False
    assert bystander not in row.author_worker_ids


async def test_a_round_waits_for_the_person_in_any_state_until_a_person_closes_it(
    _embedder: None,
) -> None:
    """A round only a person closes waits for them in any state but one that
    closes the work: a person's edit making the station a plain state keeps
    it on the view (the eighth correction took it off, and the ninth
    verification found the round gone from the person's sight once the task
    left the station). A person closing the work takes it off."""
    from mycelium_core.models.workflow import WorkflowState
    from mycelium_core.services import escalations as escalations_svc

    o = await _org()
    task_id = await o.task()
    await o.move(PERSON, task_id, "working")
    await _run_moves(o, task_id, "checking", None)

    async def flag(station: bool) -> bool:
        async with o.session(PERSON) as s:  # type: ignore[attr-defined]
            rows = (
                (
                    await s.execute(
                        select(WorkflowState).where(WorkflowState.id.in_(list(o.states.values())))
                    )
                )
                .scalars()
                .all()
            )
            await wf_svc.update_workflow(
                s,
                org_id=o.org,
                actor_id=o.user,
                workflow_id=rows[0].workflow_id,
                name="edited",
                states=[
                    wf_svc.StateEdit(
                        id=r.id,
                        name=r.name,
                        ord=r.ord,
                        is_initial=r.is_initial,
                        is_terminal=r.is_terminal,
                        checks_work=station if r.name == "checking" else None,
                    )
                    for r in sorted(rows, key=lambda r: r.ord)
                ],
                transitions=[
                    ("queued", "working"),
                    ("working", "checking"),
                    ("checking", "closed"),
                ],
            )
        async with o.session(PERSON) as s:  # type: ignore[attr-defined]
            waiting = await escalations_svc.waiting_for_a_person(s, org_id=o.org, actor_id=o.user)
        return task_id in {t.id for t, _, _ in waiting}

    assert await flag(True)
    assert await flag(False)
    await o.move(PERSON, task_id, "closed")
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        waiting = await escalations_svc.waiting_for_a_person(s, org_id=o.org, actor_id=o.user)
    assert task_id not in {t.id for t, _, _ in waiting}


async def test_the_workspace_runtime_is_nobody_s_to_assign_list_or_mint_for(
    _embedder: None,
) -> None:
    """The runtime is the server's: no task is assigned to it, no picker or
    listing offers it, and the database refuses it a token and a scope
    whatever door writes them (seventh verification of task b871a510)."""
    from sqlalchemy import text
    from sqlalchemy.exc import DBAPIError

    from mycelium_core.errors import DomainError
    from mycelium_core.models.identity import Identity
    from mycelium_core.services import actors as actors_svc
    from mycelium_core.services import agent_tokens as tokens_svc
    from mycelium_core.services import ai_assistants as assistants_svc
    from mycelium_core.services import identities as identities_svc

    o = await _org()
    task_id = await o.task()
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        runtime = await identities_svc.workspace_runtime(s, org_id=o.org, owner_id=o.user)
        ident = (await s.execute(select(Identity).where(Identity.id == runtime))).scalar_one()
        assistant_id = ident.ai_assistant_id
        handle = ident.handle
        listed = await assistants_svc.list_assistants(s, org_id=o.org, user_id=o.user)
        actors = await actors_svc.list_actors(s, org_id=o.org, limit=500)
        handles = await identities_svc.list_handles(s, org_id=o.org, limit=500)
        bindable = await identities_svc.identity_is_bindable(s, org_id=o.org, identity_id=runtime)
    assert assistant_id is not None
    assert assistant_id not in {a.id for a in listed}
    assert handle not in {a.handle for a in actors}
    assert handle not in handles
    assert not bindable
    for values in ({"assignee_id": runtime}, {"assignee_handle": handle}):
        with pytest.raises(DomainError) as exc:
            async with o.session(PERSON) as s:  # type: ignore[attr-defined]
                await tasks_svc.update_task(
                    s,
                    org_id=o.org,
                    actor_id=o.user,
                    task_id=task_id,
                    expected_version=await o.version(task_id),
                    values=values,
                )
        assert exc.value.code == MessageCode.AI_ASSISTANT_WORKSPACE_RUNTIME, values

    with pytest.raises(DBAPIError, match="takes no token"):
        async with o.session(PERSON) as s:  # type: ignore[attr-defined]
            await tokens_svc.mint(
                s, org_id=o.org, actor_id=o.user, name="runtime", assistant_id=assistant_id
            )
    with pytest.raises(DBAPIError, match="workspace_runtime_unscoped"):
        async with o.session(PERSON) as s:  # type: ignore[attr-defined]
            await s.execute(
                text("UPDATE ai_assistants SET scope = '[\"tasks:read\"]'::jsonb WHERE id = :a"),
                {"a": assistant_id},
            )
