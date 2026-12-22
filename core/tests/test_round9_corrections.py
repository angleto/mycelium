"""The ninth correction of tasks b871a510 and f17b0650, measured.

A person's decision is about the round each task was in when the person
decided, and a person may revoke it; a revoked decision closes nothing
(docs/adr/0102). What waits for a person is listed oldest first, a page at a
time, with the total (docs/adr/0104). The workspace runtime is deleted only
with its workspace (migration 0063).
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from test_escalation import asking  # type: ignore[import-not-found]
from test_task_close_check import (  # type: ignore[import-not-found]
    AGENT,
    PERSON,
    REST_AGENT,
    TELEGRAM,
    _close,
    _decide,
    _embedder,
    _in_station_checked_by,
    _Org,
    _org,
)
from test_verify_round6_attacks import _run_moves_into_station  # type: ignore[import-not-found]
from tests_helpers import refusal_params

from mycelium_core.db import admin_session
from mycelium_core.errors import ConflictError, DomainError, ForbiddenError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.escalation import EscalationReason
from mycelium_core.models.identity import Identity
from mycelium_core.models.person_decision import PersonDecision, PersonDecisionTask
from mycelium_core.models.task import Task
from mycelium_core.operations import OpCtx
from mycelium_core.operations import escalation as escalation_ops
from mycelium_core.services import escalations as escalations_svc
from mycelium_core.services import identities as identities_svc
from mycelium_core.services import person_decisions as decisions_svc

__all__ = ["_embedder"]


async def _revoke(o: _Org, who: dict[str, str], decision: uuid.UUID) -> None:
    async with o.session(who) as s:  # type: ignore[attr-defined]
        await decisions_svc.revoke(s, org_id=o.org, actor_id=o.user, decision_id=decision)


# ----- a withdrawn decision closes nothing ------------------------------------


async def test_a_revoked_decision_closes_nothing(_embedder: None) -> None:
    """The property of the first round's attack, stated again: a decision
    the person withdrew does not let a model close the task. Revoked once,
    not twice; the database dates the revocation and names the person.

    theory/Close.sym, ``REVOKED_CLOSES_NOTHING``: observed failing on 2026-12-08 with
    check_for_close not reading the revocation.
    """
    o = await _org()
    task_id = await o.task()
    decision = await _decide(o, PERSON, [task_id])
    await _revoke(o, PERSON, decision)
    checker = await _in_station_checked_by(o, task_id)
    with pytest.raises(DomainError) as exc:
        await _close(o, task_id, "wontfix", checker, decision_id=decision)
    assert refusal_params(exc.value.params) == {"reason": "decision_revoked"}
    with pytest.raises(DomainError) as again:
        await _revoke(o, PERSON, decision)
    assert again.value.params == {"reason": "already_revoked"}
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        row = await s.get(PersonDecision, decision)
        me = (
            await s.execute(
                select(Identity.id).where(
                    Identity.org_id == o.org, Identity.user_id == o.user, Identity.kind == "user"
                )
            )
        ).scalar_one()
    assert row is not None and row.revoked_at is not None
    assert row.revoked_by_identity_id == me


async def test_a_decision_of_an_earlier_round_closes_nothing(_embedder: None) -> None:
    """The ninth verification's attack, at the service: the person decides
    the task is not to be done, then reopens it and asks for the work again.
    The decision is about the round it was taken in; in the new one it
    closes nothing. A decision taken in the new round does.

    theory/Close.sym, ``WONTFIX_ONLY_ON_A_LIVE_DECISION_OF_THIS_ROUND`` and
    ``REOPEN_RETIRES_THE_DECISIONS``: observed failing on 2026-12-08 with check_for_close not
    comparing the rounds.
    """
    o = await _org()
    task_id = await o.task()
    old = await _decide(o, PERSON, [task_id])
    await o.move(PERSON, task_id, "working")
    await o.move(PERSON, task_id, "closed")
    await o.move(PERSON, task_id, "working")
    author, checker = await o.worker("author"), await o.worker("checker")
    await o.take(AGENT, task_id, author)
    await o.move(AGENT, task_id, "checking", author)
    await o.take(AGENT, task_id, checker)
    with pytest.raises(DomainError) as exc:
        await _close(o, task_id, "wontfix", checker, decision_id=old)
    assert refusal_params(exc.value.params) == {"reason": "decision_of_another_round"}
    new = await _decide(o, PERSON, [task_id])
    await _close(o, task_id, "wontfix", checker, decision_id=new)


@pytest.mark.parametrize("who", [AGENT, REST_AGENT, TELEGRAM], ids=lambda w: w["actor_kind"])
async def test_no_model_revokes_a_decision(_embedder: None, who: dict[str, str]) -> None:
    """Revoking is a person's act, as deciding is: refused by the service and
    by the database to every session that is not a person's own."""
    o = await _org()
    decision = await _decide(o, PERSON, [await o.task()])
    with pytest.raises(ForbiddenError):
        await _revoke(o, who, decision)
    with pytest.raises(DBAPIError, match="revoked once, by a person"):
        async with o.session(who) as s:  # type: ignore[attr-defined]
            await s.execute(
                text("UPDATE person_decisions SET revoked_at = now() WHERE id = :d"),
                {"d": decision},
            )


async def test_a_revocation_is_not_undone_nor_rewritten(_embedder: None) -> None:
    """From the application's role, a person cannot restore a revoked
    decision, date a revocation or date it again, or touch any other
    column."""
    o = await _org()
    decision = await _decide(o, PERSON, [await o.task()])
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        when, now = (
            await s.execute(
                text(
                    "UPDATE person_decisions SET revoked_at = now() - interval '1 day' "
                    "WHERE id = :d RETURNING revoked_at, now()"
                ),
                {"d": decision},
            )
        ).one()
    assert when == now
    with pytest.raises(DBAPIError, match="revoked once, by a person"):
        async with o.session(PERSON) as s:  # type: ignore[attr-defined]
            await s.execute(
                text(
                    "UPDATE person_decisions SET revoked_at = now() + interval '1 day' "
                    "WHERE id = :d"
                ),
                {"d": decision},
            )
    with pytest.raises(DBAPIError, match="revoked once, by a person"):
        async with o.session(PERSON) as s:  # type: ignore[attr-defined]
            await s.execute(
                text("UPDATE person_decisions SET revoked_at = NULL WHERE id = :d"),
                {"d": decision},
            )
    with pytest.raises(DBAPIError, match="permission denied"):
        async with o.session(PERSON) as s:  # type: ignore[attr-defined]
            await s.execute(
                text("UPDATE person_decisions SET revoked_by_identity_id = NULL WHERE id = :d"),
                {"d": decision},
            )


async def test_a_decision_is_about_the_round_the_database_reads(_embedder: None) -> None:
    """The round a decision records for a task is the task's own when the
    person decided: an insert that names another round is refused, not
    rewritten. (The ninth correction rewrote it to the task's round, and a
    reopen committed between the service's read and the insert moved the
    decision onto work the person had not seen: tenth verification.)"""
    o = await _org()
    task_id = await o.task()
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        me = (
            await s.execute(
                select(Identity.id).where(
                    Identity.org_id == o.org, Identity.user_id == o.user, Identity.kind == "user"
                )
            )
        ).scalar_one()
        d = uuid.uuid4()
        await s.execute(
            text(
                "INSERT INTO person_decisions (id, org_id, decided_by_identity_id, kind, reason) "
                "VALUES (:i, :o, :p, 'wontfix', 'drop it')"
            ),
            {"i": d, "o": o.org, "p": me},
        )
        current = (await s.execute(select(Task.work_round).where(Task.id == task_id))).scalar_one()
        link = text(
            "INSERT INTO person_decision_tasks (org_id, decision_id, task_id, work_round) "
            "VALUES (:o, :d, :t, :r)"
        )
        with pytest.raises(ConflictError) as exc:
            async with s.begin_nested():
                await s.execute(link, {"o": o.org, "d": d, "t": task_id, "r": current + 99})
        assert exc.value.code == MessageCode.PERSON_DECISION_ROUND_CHANGED
        await s.execute(link, {"o": o.org, "d": d, "t": task_id, "r": current})
        recorded = (
            await s.execute(
                select(PersonDecisionTask.work_round).where(PersonDecisionTask.decision_id == d)
            )
        ).scalar_one()
    assert recorded == current


# ----- the view, a page at a time ---------------------------------------------


async def test_the_view_pages_oldest_first_with_its_total(_embedder: None) -> None:
    """Every task that waits is on exactly one page, oldest first; each page
    says how many there are in all and whether more follow."""
    o = await _org()
    first = await o.task()
    await _run_moves_into_station(o, first, None)
    escalated = []
    for _ in range(4):
        t = await o.task()
        async with o.session(PERSON) as s:  # type: ignore[attr-defined]
            await escalations_svc.escalate(
                s,
                org_id=o.org,
                actor_id=o.user,
                task_id=t,
                reason=EscalationReason.scope,
                request=asking("split it"),
            )
        escalated.append(t)

    seen: list[uuid.UUID] = []
    cursor: str | None = None
    pages = 0
    while True:
        async with o.session(PERSON) as s:  # type: ignore[attr-defined]
            got = await escalation_ops.waiting_for_person(
                OpCtx(session=s, org_id=o.org, actor_id=o.user),
                escalation_ops.WaitingIn(limit=2, cursor=cursor),
            )
        pages += 1
        assert pages <= 3, "the cursor does not advance"
        assert got.total == 5
        seen += [t.task_id for t in got.tasks]
        assert got.truncated == (got.next_cursor is not None)
        if got.next_cursor is None:
            break
        cursor = got.next_cursor
    assert pages == 3
    assert seen == [first, *escalated]
    with pytest.raises(DomainError):
        async with o.session(PERSON) as s:  # type: ignore[attr-defined]
            await escalation_ops.waiting_for_person(
                OpCtx(session=s, org_id=o.org, actor_id=o.user),
                escalation_ops.WaitingIn(cursor="not-a-cursor"),
            )


# ----- the runtime goes only with its workspace -------------------------------


@pytest.mark.parametrize(
    "who",
    [PERSON, AGENT, {"actor_kind": "system"}],
    ids=lambda w: w["actor_kind"],
)
async def test_no_session_deletes_the_runtime(_embedder: None, who: dict[str, str]) -> None:
    """A DELETE aimed at the runtime is refused to every session that arms
    a caller, a person and the system included."""
    o = await _org()
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        await identities_svc.workspace_runtime(s, org_id=o.org, owner_id=o.user)
    with pytest.raises(DBAPIError, match="deleted only with its workspace"):
        async with o.session(who) as s:  # type: ignore[attr-defined]
            await s.execute(
                text("DELETE FROM ai_assistants WHERE is_workspace_runtime AND org_id = :o"),
                {"o": o.org},
            )


async def test_a_connection_that_names_no_caller_deletes_the_runtime(_embedder: None) -> None:
    """The owner's connection, as a migration uses it, names no caller and
    is not judged: it deletes the runtime."""
    import os

    import sqlalchemy as sa

    o = await _org()
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        await identities_svc.workspace_runtime(s, org_id=o.org, owner_id=o.user)
    engine = sa.create_engine(os.environ["MYCELIUM_DATABASE_URL_SYNC"], future=True)
    try:
        with engine.begin() as conn:
            gone = conn.execute(
                sa.text("DELETE FROM ai_assistants WHERE is_workspace_runtime AND org_id = :o"),
                {"o": o.org},
            ).rowcount
    finally:
        engine.dispose()
    assert gone == 1


async def test_the_runtime_goes_with_its_workspace(_embedder: None) -> None:
    """Deleting a workspace takes its runtime with it: the cascade is not a
    delete aimed at it."""
    from mycelium_core.models.ai_assistant import AiAssistant
    from mycelium_core.services.auth import create_org_for_user, delete_org_for_user

    o = await _org()
    async with admin_session() as s:
        second = await create_org_for_user(s, user_id=o.user, name="Second")
    from mycelium_core.db import tenant_session

    async with tenant_session(str(second), str(o.user)) as s:
        await identities_svc.workspace_runtime(s, org_id=second, owner_id=o.user)
    async with admin_session() as s:
        await delete_org_for_user(s, user_id=o.user, org_id=second)
    async with tenant_session(str(second), str(o.user)) as s:
        left = (await s.execute(select(AiAssistant.id).where(AiAssistant.org_id == second))).all()
    assert left == []


async def test_a_model_does_not_delete_the_runtime_through_its_owner(_embedder: None) -> None:
    """The application role may delete a user row; from a model's session,
    the cascade to the runtime is refused all the same."""
    o = await _org()
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        await identities_svc.workspace_runtime(s, org_id=o.org, owner_id=o.user)
    with pytest.raises(DBAPIError, match="deleted only with its workspace"):
        async with o.session(AGENT) as s:  # type: ignore[attr-defined]
            await s.execute(text("DELETE FROM users WHERE id = :u"), {"u": o.user})


# ----- a model's writes keep the round in front of the person -----------------


@pytest.mark.parametrize(
    "write",
    [
        "state_id = :closed",
        "state_id = :dropped",
        "work_round = work_round + 1",
        "is_archived = true",
        "deleted_at = now()",
    ],
)
async def test_no_model_write_takes_the_round_off_the_view(_embedder: None, write: str) -> None:
    """Out of the station, in a round only a person closes: from a model's
    session no write closes the work, starts a new round, archives or
    deletes the task, whatever door reaches the table. Moving it to a state
    that ends without closing the work keeps it on the view, and is let
    through.

    theory/Escalate.sym, ``HIDDEN_ONLY_BY_A_PERSON``, for a model's move
    (``VMSET``): observed failing on 2026-12-11 with trg_tasks_waiting_guard
    disabled, for the close, the archive and the delete (second verification
    of task afe570cd, which asked the README's row of the move for its test).
    """
    o = await _org()
    task_id = await o.task()
    await _run_moves_into_station(o, task_id, None)
    await o.move(PERSON, task_id, "working")
    # A model writes on a task as a worker of its own (docs/adr/0115).
    agent_worker = await o.worker("raw")
    args = {"t": task_id, "closed": o.states["closed"], "dropped": o.states["dropped"]}
    stmt = text(f"UPDATE tasks SET {write} WHERE id = :t")  # noqa: S608 - the list above
    if write == "state_id = :dropped":
        async with o.session(AGENT, agent_worker) as s:  # type: ignore[attr-defined]
            await s.execute(stmt, args)
        async with o.session(PERSON) as s:  # type: ignore[attr-defined]
            waiting = await escalations_svc.waiting_for_a_person(s, org_id=o.org, actor_id=o.user)
        assert task_id in {t.id for t, _, _ in waiting}
        return
    if write == "work_round = work_round + 1":
        # Since the eleventh correction a round moves only with a reopen, for
        # every session (``tasks_round_only_on_reopen``), before the waiting
        # guard is asked.
        with pytest.raises(DBAPIError, match="new round by a reopen"):
            async with o.session(AGENT, agent_worker) as s:  # type: ignore[attr-defined]
                await s.execute(stmt, args)
        return
    with pytest.raises(ConflictError) as exc:
        async with o.session(AGENT, agent_worker) as s:  # type: ignore[attr-defined]
            await s.execute(stmt, args)
    assert exc.value.code == MessageCode.TASK_CLOSE_NEEDS_PERSON
