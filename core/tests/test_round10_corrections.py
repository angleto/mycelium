"""The tenth correction of tasks b871a510 and f17b0650, measured.

The boundary (docs/adr/0102, docs/adr/0104): a model acts only through the
server's surfaces and never holds a database connection. Whoever runs SQL as
the application's role can arm any session setting, a person's included, so
what the records of a round must withstand from such a caller is held by
privilege and by invariants, not by the caller's kind:

- ``task_moves`` is appended to, never updated nor deleted, by the
  application, and the authors of a round are read from it alone: the take
  a lease's insert writes, the moves, the handoffs;
- ``task_leases`` is never deleted by the application;
- ``task_escalations`` is never deleted by the application, which updates
  only the columns of a resolution, and a resolution is written once, dated
  by the database, and never undone; its words are the answer to the
  escalation's request (``decision_requests``, migration 0097), held the
  same way.

The foreign keys' actions on those tables run as their owner, so the delete
of a task, a worker or a state still reaches them; measured here, not
assumed. A decision is refused, not moved, when the task left the round the
service read; ``optimistic_update`` hands back every column the write set.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from test_escalation import asking, resolve  # type: ignore[import-not-found]
from test_task_close_check import (  # type: ignore[import-not-found]
    AGENT,
    PERSON,
    _close,
    _decide,
    _embedder,
    _in_station_checked_by,
    _Org,
    _org,
)

from mycelium_core.errors import ConflictError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.escalation import EscalationReason
from mycelium_core.models.task_lease import TaskLease
from mycelium_core.models.task_move import TaskMove
from mycelium_core.services import escalations as escalations_svc
from mycelium_core.services import tasks as tasks_svc
from mycelium_core.services import trash as trash_svc

__all__ = ["_embedder"]

# Every session setting a person's own request arms, and a model's.
WHO = pytest.mark.parametrize("who", [PERSON, AGENT], ids=["person", "model"])
PERMISSION_DENIED = "42501"


def _sqlstate(exc: BaseException) -> str | None:
    seen: BaseException | None = exc
    while seen is not None:
        state = getattr(seen, "sqlstate", None) or getattr(seen, "pgcode", None)
        if state:
            return str(state)
        seen = getattr(seen, "orig", None) or seen.__cause__
    return None


async def _refused(o: _Org, who: dict[str, str], sql: str, params: dict[str, Any]) -> str | None:
    """Run ``sql`` from a session armed as ``who``; the SQLSTATE of its
    refusal, or None when it ran."""
    try:
        async with o.session(who) as s:  # type: ignore[attr-defined]
            await s.execute(text(sql), params)
    except DBAPIError as exc:
        return _sqlstate(exc)
    return None


@pytest.fixture
def owner() -> Iterator[sa.Engine]:
    engine = sa.create_engine(os.environ["MYCELIUM_DATABASE_URL_SYNC"], future=True)
    try:
        yield engine
    finally:
        engine.dispose()


_COUNTS = {
    t: text(f"SELECT count(*) FROM {t} WHERE task_id = :t")  # noqa: S608 - a fixed table name
    for t in ("task_moves", "task_leases", "task_escalations")
}


def _count(engine: sa.Engine, table: str, task_id: uuid.UUID) -> int:
    with engine.connect() as c:
        return int(c.execute(_COUNTS[table], {"t": task_id}).scalar_one())


async def _escalated(o: _Org) -> uuid.UUID:
    task_id = await o.task()
    checker = await _in_station_checked_by(o, task_id)
    async with o.session(AGENT) as s:  # type: ignore[attr-defined]
        await escalations_svc.escalate(
            s,
            org_id=o.org,
            actor_id=o.user,
            task_id=task_id,
            reason=EscalationReason.spec,
            request=asking("the acceptance contradicts itself"),
            worker_id=checker,
        )
    return task_id


# ----- the record of a round is appended to, by privilege ----------------------


@WHO
@pytest.mark.parametrize(
    "sql",
    [
        "DELETE FROM task_moves WHERE task_id = :t",
        "UPDATE task_moves SET worker_id = NULL WHERE task_id = :t",
        "UPDATE task_moves SET work_round = work_round - 1 WHERE task_id = :t",
        "DELETE FROM task_leases WHERE task_id = :t",
    ],
    ids=["delete-moves", "unname-moves", "move-round", "delete-leases"],
)
async def test_the_record_of_a_round_is_not_rewritten_whoever_the_session_says_it_is(
    _embedder: None, who: dict[str, str], sql: str
) -> None:
    """Attacks 1 and 2 of the tenth verification, from a model's session and
    from a person's: the application's role holds no privilege to rewrite
    or delete the moves, nor to delete a lease.

    theory/Close.sym, ``STEP_GROWS`` and ``RUN_GROWS``, the database's half (the sequence in
    test_close_sequences checks the growth after every step): observed failing on 2026-12-08,
    for the moves, with DELETE and UPDATE on task_moves granted to the application's role.
    """
    o = await _org()
    task_id = await o.task()
    author = await o.worker("author")
    await o.work_and_hand_off(task_id, author)
    assert await _refused(o, who, sql, {"t": task_id}) == PERMISSION_DENIED


async def test_the_handoff_is_no_column_of_the_task(owner: sa.Engine) -> None:
    """Attack 1 cleared ``tasks.handed_over_by_worker_id`` with one UPDATE:
    a handoff is a row of ``task_moves`` now (``handoff``), and the task has
    no column left that says who authored its round."""
    with owner.connect() as c:
        cols = set(
            c.execute(
                text(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_name = 'tasks' AND table_schema = 'public'"
                )
            ).scalars()
        )
    assert "handed_over_by_worker_id" not in cols
    assert "work_round" in cols


async def test_a_handoff_is_recorded_as_a_move_of_the_round(_embedder: None) -> None:
    o = await _org()
    task_id = await o.task()
    author = await o.worker("author")
    await o.work_and_hand_off(task_id, author)
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        rows = (
            await s.execute(
                select(TaskMove.kind, TaskMove.worker_id, TaskMove.into_state_id).where(
                    TaskMove.task_id == task_id, TaskMove.kind == "handoff"
                )
            )
        ).all()
    assert [tuple(r) for r in rows] == [("handoff", author, o.states["checking"])]


async def test_a_lease_is_recorded_as_a_take(_embedder: None) -> None:
    """The insert of a lease writes its take: holder's worker, round and
    station flag; the principal only for a lease taken with a token, so a
    person's own lease names no principal and makes no worker an author."""
    o = await _org()
    task_id = await o.task()
    await o.move(PERSON, task_id, "working")
    await o.take(PERSON, task_id, None)  # type: ignore[arg-type]
    await o.release(PERSON, task_id, None)  # type: ignore[arg-type]
    w = await o.worker("w")
    await o.take(AGENT, task_id, w)
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        takes = (
            await s.execute(
                select(
                    TaskMove.worker_id,
                    TaskMove.principal_identity_id.is_(None),
                    TaskMove.mover_class,
                    TaskMove.work_round,
                    TaskMove.from_station,
                )
                .where(TaskMove.task_id == task_id, TaskMove.kind == "take")
                .order_by(TaskMove.moved_at, TaskMove.worker_id.nulls_first())
            )
        ).all()
    assert [tuple(t) for t in takes] == [
        (None, True, "person", 0, False),
        (w, False, "agent", 0, False),
    ]


async def test_a_handoff_that_reopens_makes_an_author_of_the_new_round(_embedder: None) -> None:
    """A handoff is recorded in the round the task enters, not the one the
    move leaves: a worker that takes finished work and hands it straight
    into a station reopens it, and is the author of the round it opened.
    Recorded with the move's own round, its handoff would name the round
    just closed, and the worker would close what it handed in."""
    from mycelium_core.models.workflow import WorkflowState, WorkflowTransition

    o = await _org()
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        wf = (
            await s.execute(
                select(WorkflowState.workflow_id).where(WorkflowState.id == o.states["closed"])
            )
        ).scalar_one()
        s.add(
            WorkflowTransition(
                org_id=o.org,
                workflow_id=wf,
                from_state_id=o.states["closed"],
                to_state_id=o.states["checking"],
            )
        )
    task_id = await o.task()
    author = await o.worker("author")
    await o.move(PERSON, task_id, "working")
    await o.move(PERSON, task_id, "closed")
    await o.take(AGENT, task_id, author)
    await o.move(AGENT, task_id, "checking", author)
    await o.take(AGENT, task_id, author)
    with pytest.raises(ConflictError) as exc:
        await _close(o, task_id, "closed", author)
    assert exc.value.code == MessageCode.LEASE_SELF_VERIFICATION


async def test_a_checker_that_passed_the_task_to_another_station_still_checks_this_one(
    _embedder: None,
) -> None:
    """A handoff makes an author of the station it entered, not of the round:
    a checker that takes the task in one station and passes it to another
    did no work outside a station, and when a person brings the task back to
    the first, that checker may close it. Reading every handoff of the round
    would make it an author of work it only checked."""
    from mycelium_core.models.workflow import WorkflowState, WorkflowTransition

    o = await _org()
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        wf = (
            await s.execute(
                select(WorkflowState.workflow_id).where(WorkflowState.id == o.states["checking"])
            )
        ).scalar_one()
        review = WorkflowState(org_id=o.org, workflow_id=wf, name="review", ord=7, checks_work=True)
        s.add(review)
        await s.flush()
        o.states["review"] = review.id
        for a, b in (("checking", "review"), ("review", "checking")):
            s.add(
                WorkflowTransition(
                    org_id=o.org,
                    workflow_id=wf,
                    from_state_id=o.states[a],
                    to_state_id=o.states[b],
                )
            )
    task_id = await o.task()
    author = await o.worker("author")
    checker = await o.worker("checker")
    await o.work_and_hand_off(task_id, author)
    await o.take(AGENT, task_id, checker)
    await o.move(AGENT, task_id, "review", checker)
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        handoffs = (
            await s.execute(
                select(TaskMove.worker_id, TaskMove.into_state_id)
                .where(TaskMove.task_id == task_id, TaskMove.kind == "handoff")
                .order_by(TaskMove.moved_at)
            )
        ).all()
    assert [tuple(h) for h in handoffs] == [
        (author, o.states["checking"]),
        (checker, o.states["review"]),
    ]
    await o.move(PERSON, task_id, "checking")
    await o.take(AGENT, task_id, checker)
    await _close(o, task_id, "closed", checker)


@pytest.mark.parametrize("how", ["deleted", "rewritten"])
async def test_a_lease_gone_or_rewritten_leaves_its_holder_an_author(
    _embedder: None, owner: sa.Engine, how: str
) -> None:
    """The authorship a possession gives is read from its take, not from the
    lease: a lease deleted or rewritten (by the owner: the application may
    do neither) leaves its holder an author. The work here is the take
    alone: a person moves the task in and out, so no move and no handoff of
    the author's is on record.

    theory/Close.sym, ``RW_KEEPS``: observed failing on 2026-12-08, deleted and rewritten, with
    round_author ignoring a take recorded under the closing worker.
    """
    o = await _org()
    task_id = await o.task()
    author = await o.worker("author")
    await o.move(PERSON, task_id, "working")
    await o.take(AGENT, task_id, author)
    await o.move(PERSON, task_id, "checking")
    if how == "deleted":
        with owner.begin() as c:
            c.execute(text("DELETE FROM task_leases WHERE task_id = :t"), {"t": task_id})
    else:
        # The one rewrite of a holder left to any session: the foreign key
        # emptying a worker that is gone.
        with owner.begin() as c:
            c.execute(
                text("UPDATE task_leases SET holder_worker_id = NULL WHERE task_id = :t"),
                {"t": task_id},
            )
    await o.take(AGENT, task_id, author)
    with pytest.raises(ConflictError) as exc:
        await _close(o, task_id, "closed", author)
    assert exc.value.code == MessageCode.LEASE_SELF_VERIFICATION


# ----- the spend of a task is never taken back ---------------------------------


async def _held(o: _Org) -> tuple[uuid.UUID, uuid.UUID]:
    """A task a model's worker holds; the task and the lease."""
    task_id = await o.task()
    await o.move(PERSON, task_id, "working")
    await o.take(AGENT, task_id, await o.worker("w"))
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        lease_id = (
            await s.execute(select(TaskLease.id).where(TaskLease.task_id == task_id))
        ).scalar_one()
    return task_id, lease_id


@WHO
@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE task_leases SET acquired_at = now() WHERE id = :l",
        "UPDATE task_leases SET task_id = gen_random_uuid() WHERE id = :l",
        "UPDATE task_leases SET holder_worker_id = NULL WHERE id = :l",
        "UPDATE task_leases SET holder_identity_id = NULL WHERE id = :l",
        "UPDATE task_leases SET work_round = work_round + 1 WHERE id = :l",
    ],
    ids=["restart", "retask", "unhold", "unname", "reround"],
)
async def test_a_lease_s_holder_task_and_start_are_not_the_application_s_to_write(
    _embedder: None, who: dict[str, str], sql: str
) -> None:
    """The application updates a lease's deadline, its release and its
    costs, the columns the code writes (measured), and nothing else."""
    o = await _org()
    _, lease_id = await _held(o)
    assert await _refused(o, who, sql, {"l": lease_id}) == PERMISSION_DENIED


@WHO
@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE task_leases SET cost_tokens = 5 WHERE id = :l",
        "UPDATE task_leases SET cost_tokens = NULL WHERE id = :l",
        "UPDATE task_leases SET cost_credits = 0.5 WHERE id = :l",
        "UPDATE task_leases SET cost_credits = NULL WHERE id = :l",
        "UPDATE task_leases SET released_at = NULL, release_reason = NULL WHERE id = :l",
        "UPDATE task_leases SET released_at = released_at + interval '1 hour' WHERE id = :l",
        "UPDATE task_leases SET release_reason = 'handoff' WHERE id = :l",
        "UPDATE task_leases SET expires_at = now() + interval '1 day' WHERE id = :l",
    ],
    ids=[
        "lower-tokens",
        "drop-tokens",
        "lower-credits",
        "drop-credits",
        "revive",
        "redate",
        "reason",
        "renew-released",
    ],
)
async def test_a_spent_lease_is_not_taken_back(
    _embedder: None, who: dict[str, str], sql: str
) -> None:
    """A released lease with its costs reported: no session lowers or drops a
    cost, revives the lease, or rewrites, redates or renews its release."""
    o = await _org()
    _, lease_id = await _held(o)
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        await s.execute(
            text(
                "UPDATE task_leases SET released_at = now(), release_reason = 'explicit',"
                " cost_tokens = 10, cost_credits = 1 WHERE id = :l"
            ),
            {"l": lease_id},
        )
    assert await _refused(o, who, sql, {"l": lease_id}) == PERMISSION_DENIED


@WHO
@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE task_leases SET cost_tokens = -1 WHERE id = :l",
        "UPDATE task_leases SET cost_credits = -1 WHERE id = :l",
    ],
    ids=["tokens", "credits"],
)
async def test_a_cost_is_not_negative(_embedder: None, who: dict[str, str], sql: str) -> None:
    o = await _org()
    _, lease_id = await _held(o)
    assert await _refused(o, who, sql, {"l": lease_id}) == PERMISSION_DENIED


async def test_a_cost_goes_up_and_a_release_is_dated_no_earlier_than_now(
    _embedder: None,
) -> None:
    """What the application may still write moves the spend forward only: a
    cost raised, and a release dated by the database when the caller names
    an earlier time, so the seconds a possession held are not shortened."""
    o = await _org()
    _, lease_id = await _held(o)
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        await s.execute(
            text("UPDATE task_leases SET cost_tokens = 10 WHERE id = :l"), {"l": lease_id}
        )
        await s.execute(
            text("UPDATE task_leases SET cost_tokens = 20 WHERE id = :l"), {"l": lease_id}
        )
        await s.execute(
            text(
                "UPDATE task_leases SET released_at = acquired_at - interval '1 hour',"
                " release_reason = 'explicit' WHERE id = :l"
            ),
            {"l": lease_id},
        )
        row = (
            await s.execute(
                text(
                    "SELECT cost_tokens, released_at >= now(), released_at >= acquired_at"
                    " FROM task_leases WHERE id = :l"
                ),
                {"l": lease_id},
            )
        ).one()
    assert tuple(row) == (20, True, True)


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE task_leases SET acquired_at = acquired_at + interval '1 hour' WHERE id = :l",
        "UPDATE task_leases SET task_id = :other WHERE id = :l",
        "UPDATE task_leases SET holder_worker_id = :worker WHERE id = :l",
    ],
    ids=["restart", "retask", "rehold"],
)
async def test_the_trigger_holds_a_lease_where_the_privilege_does_not(
    _embedder: None, owner: sa.Engine, sql: str
) -> None:
    """The privilege binds the application's role; the trigger binds every
    session, the owner's maintenance included: a lease's start, task and
    worker do not change, but for the foreign key emptying a worker that is
    gone (``test_a_lease_gone_or_rewritten_leaves_its_holder_an_author``)."""
    o = await _org()
    _, lease_id = await _held(o)
    params = {"l": lease_id, "other": await o.task(), "worker": await o.worker("other")}
    with pytest.raises(DBAPIError) as refused, owner.begin() as c:
        c.execute(text(sql), params)
    assert _sqlstate(refused.value) == PERMISSION_DENIED


@WHO
async def test_a_lease_is_born_held_and_not_in_the_future(
    _embedder: None, who: dict[str, str]
) -> None:
    """An insert writes a live lease whose start is no later than the
    database's now: a lease inserted released, or starting tomorrow, would
    count less than it held. Since the thirteenth correction the start is
    not the application's to name at all (the code names none, and the
    grant follows it): the insert that names it is refused, and the one
    that does not is born now."""
    o = await _org()
    task_id = await o.task()
    await o.move(PERSON, task_id, "working")
    insert = (
        "INSERT INTO task_leases (id, org_id, task_id, holder_user_id, state_id,{start}"
        " expires_at, released_at, release_reason)"
        " VALUES (gen_random_uuid(), :o, :t, :u, :s,{tomorrow}"
        " now() + interval '2 days', {released})"
    )
    named = {"start": " acquired_at,", "tomorrow": " now() + interval '1 day',"}
    unnamed = {"start": "", "tomorrow": ""}
    params = {"o": o.org, "t": task_id, "u": o.user, "s": o.states["working"]}
    for start in (named, unnamed):
        refused = await _refused(
            o, who, insert.format(released="now() + interval '3 days', 'explicit'", **start), params
        )
        assert refused == PERMISSION_DENIED
    assert (
        await _refused(o, who, insert.format(released="NULL, NULL", **named), params)
        == PERMISSION_DENIED
    )
    assert await _refused(o, who, insert.format(released="NULL, NULL", **unnamed), params) is None
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        future = (
            await s.execute(
                text("SELECT acquired_at > now() FROM task_leases WHERE task_id = :t"),
                {"t": task_id},
            )
        ).scalar_one()
    assert future is False


# ----- the foreign keys still reach the records --------------------------------


async def test_the_delete_of_a_task_takes_its_records_with_it(
    _embedder: None, owner: sa.Engine
) -> None:
    """The application's role holds no DELETE on the moves, the leases or
    the escalations; the delete of a task, from that role (a person
    emptying the trash), still removes them: the foreign keys' actions run
    as the tables' owner. Measured, not assumed."""
    o = await _org()
    task_id = await _escalated(o)
    await _answered(o, task_id)
    tables = ("task_moves", "task_leases", "task_escalations")
    assert all(_count(owner, t, task_id) > 0 for t in tables)
    version = await o.version(task_id)
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        await tasks_svc.soft_delete_task(
            s, org_id=o.org, actor_id=o.user, task_id=task_id, expected_version=version
        )
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        await trash_svc.empty_trash(s, org_id=o.org, actor_id=o.user)
    assert [_count(owner, t, task_id) for t in tables] == [0, 0, 0]


async def test_the_delete_of_a_worker_empties_its_moves(_embedder: None, owner: sa.Engine) -> None:
    """``task_moves.worker_id`` is SET NULL when its worker is deleted, an
    UPDATE the application's role may not make: the foreign key's action
    makes it, as the owner."""
    o = await _org()
    task_id = await o.task()
    author = await o.worker("author")
    await o.work_and_hand_off(task_id, author)
    with owner.connect() as c:
        assert c.execute(
            text("SELECT count(*) FROM task_moves WHERE worker_id = :w"), {"w": author}
        ).scalar_one()
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        await s.execute(text("DELETE FROM agent_workers WHERE id = :w"), {"w": author})
    with owner.connect() as c:
        assert (
            c.execute(
                text("SELECT count(*) FROM task_moves WHERE worker_id = :w"), {"w": author}
            ).scalar_one()
            == 0
        )


# ----- an escalation is resolved once, and kept --------------------------------


@WHO
@pytest.mark.parametrize(
    "sql",
    [
        "DELETE FROM task_escalations WHERE task_id = :t",
        "UPDATE task_escalations SET reason = 'scope' WHERE task_id = :t",
        "UPDATE task_escalations SET work_round = work_round + 1 WHERE task_id = :t",
    ],
    ids=["delete", "reason", "round"],
)
async def test_an_escalation_is_not_deleted_nor_rewritten_whoever_the_session_says_it_is(
    _embedder: None, who: dict[str, str], sql: str
) -> None:
    """Attack 3 of the tenth verification, by privilege: no DELETE, and no
    UPDATE but of the resolution's columns, from any session."""
    o = await _org()
    task_id = await _escalated(o)
    assert await _refused(o, who, sql, {"t": task_id}) == PERMISSION_DENIED


# The request of the task's escalation holds the question and its answer
# since the escalation's own proposal and resolution were dropped (migration
# 0097). An answer written straight to the row, as a caller holding a
# connection would, sets every column the answer's CHECK asks for.
_ANSWER_DATED = (
    "UPDATE decision_requests SET state = 'answered', answered_via = 'other', "
    "answer_text = 'ok', channel = 'person_session', answered_at = '2000-01-01', "
    "answered_by_identity_id = :me "
    "WHERE escalation_id IN (SELECT id FROM task_escalations WHERE task_id = :t)"
)
_ANSWER_BY_NOBODY = (
    "UPDATE decision_requests SET state = 'answered', answered_via = 'other', "
    "answer_text = 'ok', channel = 'person_session', answered_at = now(), "
    "answered_by_identity_id = NULL "
    "WHERE escalation_id IN (SELECT id FROM task_escalations WHERE task_id = :t)"
)
_ANSWER_AS_THE_RAISER = (
    "UPDATE decision_requests SET state = 'answered', answered_via = 'other', "
    "answer_text = 'ok', channel = 'person_session', answered_at = now(), "
    "answered_by_identity_id = (SELECT raised_by_identity_id FROM task_escalations "
    "WHERE task_id = :t) "
    "WHERE escalation_id IN (SELECT id FROM task_escalations WHERE task_id = :t)"
)


async def _answered(o: _Org, task_id: uuid.UUID) -> None:
    """The person answers the request of the task's escalation, through the
    service; the database closes the escalation."""
    await resolve(o, task_id, who=PERSON)


@WHO
@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE task_escalations SET resolved_at = NULL, resolved_by_identity_id = NULL "
        "WHERE task_id = :t",
        "UPDATE decision_requests SET state = 'open', answered_via = NULL, answer_text = NULL, "
        "channel = NULL, answered_at = NULL, answered_by_identity_id = NULL WHERE "
        "escalation_id IN (SELECT id FROM task_escalations WHERE task_id = :t)",
        "UPDATE decision_requests SET answer_text = 'something else' WHERE "
        "escalation_id IN (SELECT id FROM task_escalations WHERE task_id = :t)",
        "UPDATE decision_requests SET question = 'another question' WHERE "
        "escalation_id IN (SELECT id FROM task_escalations WHERE task_id = :t)",
        "UPDATE task_escalations SET resolved_at = now() - interval '1 day' WHERE task_id = :t",
        "UPDATE decision_requests SET answered_at = now() - interval '1 day' WHERE "
        "escalation_id IN (SELECT id FROM task_escalations WHERE task_id = :t)",
        "UPDATE task_escalations SET resolved_by_identity_id = gen_random_uuid() "
        "WHERE task_id = :t",
        "UPDATE decision_requests SET answered_by_identity_id = gen_random_uuid() "
        "WHERE "
        "escalation_id IN (SELECT id FROM task_escalations WHERE task_id = :t)",
    ],
    ids=[
        "undo",
        "undo-answer",
        "rewrite",
        "rewrite-question",
        "redate",
        "redate-answer",
        "reattribute",
        "reattribute-answer",
    ],
)
async def test_a_resolution_is_not_undone_nor_rewritten_whoever_the_session_says_it_is(
    _embedder: None, who: dict[str, str], sql: str
) -> None:
    """A resolved escalation stays as the person resolved it: the triggers
    refuse to undo, repeat, redate or reattribute it, or to rewrite the
    answer or the question it answered, from any session, a person's
    included. The words of the resolution are the request's answer since
    migration 0097, so the request is attacked as the escalation is."""
    o = await _org()
    task_id = await _escalated(o)
    await _answered(o, task_id)
    assert await _refused(o, who, sql, {"t": task_id}) == PERMISSION_DENIED


async def test_a_resolution_is_dated_by_the_database(_embedder: None) -> None:
    """Whatever date the answer names, the answer and the resolution it
    closes carry the transaction's."""
    o = await _org()
    task_id = await _escalated(o)
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        me = await escalations_svc.workers_svc.caller_identity(
            s, org_id=o.org, actor_id=o.user, token_id=None
        )
        now = (await s.execute(text("SELECT now()"))).scalar_one()
        await s.execute(text(_ANSWER_DATED), {"me": me, "t": task_id})
        got = (
            await s.execute(
                text(
                    "SELECT e.resolved_at, r.answered_at FROM task_escalations e "
                    "JOIN decision_requests r ON r.escalation_id = e.id WHERE e.task_id = :t"
                ),
                {"t": task_id},
            )
        ).one()
    assert tuple(got) == (now, now)


async def test_a_resolution_names_who_resolved_it(_embedder: None) -> None:
    """The CHECK lets a resolved escalation lose its resolver (the identity
    deleted); the trigger asks for one at the resolution itself. An answer
    naming nobody closes the escalation with nobody, and is refused with it."""
    o = await _org()
    task_id = await _escalated(o)
    with pytest.raises(DBAPIError) as exc:
        async with o.session(PERSON) as s:  # type: ignore[attr-defined]
            await s.execute(text(_ANSWER_BY_NOBODY), {"t": task_id})
    assert _sqlstate(exc.value) == "23514"  # check_violation
    assert "a resolution names who resolved it" in str(exc.value)


async def test_an_escalation_does_not_close_before_its_request_is_answered(
    _embedder: None,
) -> None:
    """The escalation's mark is not written past its question: closing it
    straight, naming a resolver, is refused while its request is open."""
    o = await _org()
    task_id = await _escalated(o)
    with pytest.raises(DBAPIError) as exc:
        async with o.session(PERSON) as s:  # type: ignore[attr-defined]
            me = await escalations_svc.workers_svc.caller_identity(
                s, org_id=o.org, actor_id=o.user, token_id=None
            )
            await s.execute(
                text(
                    "UPDATE task_escalations SET resolved_at = now(), "
                    "resolved_by_identity_id = :me WHERE task_id = :t"
                ),
                {"me": me, "t": task_id},
            )
    assert _sqlstate(exc.value) == "23514"  # check_violation
    assert "resolved by the answer to its request" in str(exc.value)


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE task_escalations SET resolved_at = now(), "
        "resolved_by_identity_id = raised_by_identity_id WHERE task_id = :t",
        _ANSWER_AS_THE_RAISER,
    ],
    ids=["escalation", "request"],
)
async def test_a_model_session_does_not_resolve_an_escalation(_embedder: None, sql: str) -> None:
    """The triggers also refuse a resolution to a session armed as a model,
    whether it closes the escalation or answers its request: a second line
    behind the service (attack 3 of the tenth verification, as written), not
    a bound on whoever arms the settings."""
    o = await _org()
    task_id = await _escalated(o)
    assert await _refused(o, AGENT, sql, {"t": task_id}) == PERMISSION_DENIED


async def test_the_resolver_gone_leaves_the_resolution(_embedder: None, owner: sa.Engine) -> None:
    """The delete of the identity that resolved an escalation empties
    ``resolved_by_identity_id`` and the request's ``answered_by_identity_id``
    (their foreign keys, as the owner): the triggers let that through, and
    the escalation stays resolved, its answer kept."""
    o = await _org()
    task_id = await _escalated(o)
    await _answered(o, task_id)
    with owner.connect() as c:
        me = c.execute(
            text("SELECT resolved_by_identity_id FROM task_escalations WHERE task_id = :t"),
            {"t": task_id},
        ).scalar_one()
    assert me is not None
    with owner.begin() as c:
        c.execute(text("DELETE FROM identities WHERE id = :i"), {"i": me})
    with owner.connect() as c:
        row = c.execute(
            text(
                "SELECT e.resolved_at IS NOT NULL, e.resolved_by_identity_id, r.state, "
                "r.answer_text, r.answered_by_identity_id FROM task_escalations e "
                "JOIN decision_requests r ON r.escalation_id = e.id WHERE e.task_id = :t"
            ),
            {"t": task_id},
        ).one()
    assert tuple(row) == (True, None, "answered", "carry on", None)


# ----- a decision is of the round the person saw -------------------------------


async def test_a_reopen_racing_a_decision_is_refused_with_its_code(
    _embedder: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The service reads each task's round, then links it at that round;
    a reopen committed in between leaves the task in another round, and the
    database refuses the link (``task.decision_round_changed``): nothing is
    recorded, rather than a decision about work the person had not seen."""
    from mycelium_core.models.person_decision import PersonDecision
    from mycelium_core.services import person_decisions as pd_mod

    o = await _org()
    task_id = await o.task()
    await o.move(PERSON, task_id, "working")
    await o.move(PERSON, task_id, "closed")
    real = pd_mod.workers_svc.caller_identity
    done: list[bool] = []

    async def reopen_then(*a: object, **k: object) -> object:
        if not done:
            done.append(True)
            await o.move(PERSON, task_id, "working")
        return await real(*a, **k)  # type: ignore[arg-type]

    monkeypatch.setattr(pd_mod.workers_svc, "caller_identity", reopen_then)
    with pytest.raises(ConflictError) as exc:
        await _decide(o, PERSON, [task_id])
    monkeypatch.setattr(pd_mod.workers_svc, "caller_identity", real)
    assert exc.value.code == MessageCode.PERSON_DECISION_ROUND_CHANGED
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        assert (
            await s.execute(select(PersonDecision.id).where(PersonDecision.org_id == o.org))
        ).first() is None
    # Decided again, it is about the round the task is in now.
    decision = await _decide(o, PERSON, [task_id])
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        recorded = (
            await s.execute(
                text("SELECT work_round FROM person_decision_tasks WHERE decision_id = :d"),
                {"d": decision},
            )
        ).scalar_one()
    assert recorded == 1


# ----- what a versioned write sets, the session holds --------------------------


async def test_the_held_instance_reads_every_column_the_write_set(_embedder: None) -> None:
    """``updated_at`` is set by the write without being named (``onupdate``)
    and read back with the version and the named columns."""
    o = await _org()
    task_id = await o.task()
    await asyncio.sleep(0.01)
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        held = await tasks_svc.get_task(s, org_id=o.org, task_id=task_id)
        before = held.updated_at
        await tasks_svc.update_task(
            s,
            org_id=o.org,
            actor_id=o.user,
            task_id=task_id,
            expected_version=held.version,
            values={"title": "renamed"},
        )
        in_db = (
            await s.execute(text("SELECT updated_at FROM tasks WHERE id = :t"), {"t": task_id})
        ).scalar_one()
    assert held.updated_at == in_db != before
