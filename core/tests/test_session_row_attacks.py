"""Adversarial checks on a session row's last exchange and on closing a
session from the page (docs/adr/0079 and docs/adr/0078, amendments of
2026-12-08), written by a verifier who did not write the feature.

Each test states what it tries to break. The two that fail on the delivered
code are the findings of the verification: a prompt delivered from the page
reaches every reader unredacted, and a late answer of one turn is stored as
the answer of the next.
"""

from __future__ import annotations

import asyncio
import uuid

import pytest
from sqlalchemy import Text, cast, func, select, text
from test_session_row import (  # type: ignore[import-not-found]  # a sibling test module, on the path pytest sets
    FIRST,
    _agent,
    _embedder,  # noqa: F401  # a fixture, used by name
    _member_of,
    _open,
    _org,
    _person,
    _row,
    _stored_turns,
    _token,
    _turn,
)

from mycelium_core.db import admin_session, tenant_session
from mycelium_core.errors import ForbiddenError, NotFoundError
from mycelium_core.models.activity_log import ActivityLog
from mycelium_core.models.agent_session import Attention
from mycelium_core.models.agent_session_message import MessageKind
from mycelium_core.models.agent_worker import AgentWorker
from mycelium_core.models.task_lease import TaskLease
from mycelium_core.models.user import User
from mycelium_core.operations import OpCtx
from mycelium_core.operations import sessions as ops
from mycelium_core.services import agent_sessions as svc
from mycelium_core.services import agent_workers as workers_svc
from mycelium_core.services import session_messages as messages_svc
from mycelium_core.services import task_leases as leases_svc
from mycelium_core.services import tasks as tasks_svc
from mycelium_core.services.auth import signup
from mycelium_core.services.memberships import add_member

#: A credential shape the hook's redaction recognises (``ghp_`` + 36).
GITHUB_PAT = "ghp_" + "Q" * 36


async def _guest_of(org: uuid.UUID, owner: uuid.UUID) -> uuid.UUID:
    async with admin_session() as s:
        r = await signup(
            s, email=f"{uuid.uuid4().hex[:10]}@example.test", password="pw-strong-123", org_name="G"
        )
        email = (await s.execute(select(User.email).where(User.id == r.user_id))).scalar_one()
    async with tenant_session(str(org), str(owner)) as s:
        await add_member(s, org_id=org, actor_id=owner, email=email, role="guest")
    return r.user_id


async def _deliver_text(
    org: uuid.UUID, user: uuid.UUID, hooks: str, sid: uuid.UUID, body: str
) -> None:
    async with _person(org, user) as s:
        await messages_svc.send(s, org_id=org, actor_id=user, session_id=sid, body=body)
    async with _token(org, user, hooks) as s:
        claimed = await messages_svc.claim(s, org_id=org, actor_id=user, session_id=sid)
    assert claimed is not None
    async with _token(org, user, hooks) as s:
        await messages_svc.record_outcome(
            s, org_id=org, actor_id=user, message_id=claimed.id, delivered=True
        )


async def _claim_close(org: uuid.UUID, user: uuid.UUID, hooks: str, sid: uuid.UUID) -> uuid.UUID:
    async with _person(org, user) as s:
        await messages_svc.request_close(s, org_id=org, actor_id=user, session_id=sid)
    async with _token(org, user, hooks) as s:
        claimed = await messages_svc.claim(
            s,
            org_id=org,
            actor_id=user,
            session_id=sid,
            kinds=frozenset({MessageKind.TEXT, MessageKind.CLOSE}),
        )
    assert claimed is not None and claimed.kind is MessageKind.CLOSE
    return claimed.id


async def _live_leases(org: uuid.UUID, user: uuid.UUID, task_id: uuid.UUID) -> int:
    async with tenant_session(str(org), str(user)) as s:
        return (
            await s.execute(
                select(func.count())
                .select_from(TaskLease)
                .where(TaskLease.task_id == task_id, TaskLease.released_at.is_(None))
            )
        ).scalar_one()


# ---------------------------------------------------------------------------
# Privacy of the stored prompt
# ---------------------------------------------------------------------------


async def test_a_prompt_delivered_from_the_page_is_redacted_like_a_typed_one(
    _embedder: None,  # noqa: F811  # the imported fixture, requested by name
) -> None:
    """A prompt typed in the terminal is redacted on the machine before it
    is sent (the hook). The same prompt written in the page's composer
    becomes the turn's prompt on the server, from the message body, and
    ``TurnOut.prompt`` promises it is "redacted on the machine". Whoever
    reads the row (any member, and their agents over MCP) must not read a
    credential the hook would have removed."""
    org, user = await _org()
    other = await _member_of(org, user)
    hooks = str(uuid.uuid4())
    sid, _ = await _open(org, user, hooks)

    await _deliver_text(org, user, hooks, sid, f"usa {GITHUB_PAT} per il push")

    row = await _row(org, other, sid)
    assert row is not None and row.turn is not None and row.turn.prompt is not None
    assert GITHUB_PAT not in row.turn.prompt


async def test_a_guest_does_not_read_the_last_exchange(_embedder: None) -> None:  # noqa: F811
    org, user = await _org()
    guest = await _guest_of(org, user)
    hooks = str(uuid.uuid4())
    sid, _ = await _open(org, user, hooks)
    await _turn(org, user, hooks, sid, prompt="riservato")
    async with _person(org, guest) as s:
        with pytest.raises(ForbiddenError):
            await ops.list_(OpCtx(session=s, org_id=org, actor_id=guest), ops.SessionsListIn())


async def test_a_workspace_the_session_is_not_in_does_not_read_it(_embedder: None) -> None:  # noqa: F811
    org, user = await _org()
    org2, user2 = await _org()
    hooks = str(uuid.uuid4())
    sid, _ = await _open(org, user, hooks)
    await _turn(org, user, hooks, sid, prompt="riservato")
    async with _person(org2, user2) as s:
        page = await ops.list_(OpCtx(session=s, org_id=org2, actor_id=user2), ops.SessionsListIn())
    assert sid not in {r.session_id for r in page.sessions}
    # And by RLS, below the service: the row is invisible from the other org.
    async with tenant_session(str(org2), str(user2)) as s:
        n = (
            await s.execute(
                text("SELECT count(*) FROM agent_session_exchanges WHERE session_id = :s"),
                {"s": sid},
            )
        ).scalar_one()
    assert n == 0


async def test_the_prompt_and_the_answer_leave_no_copy_in_the_activity_log(
    _embedder: None,  # noqa: F811
) -> None:
    """Only the last is kept: five turns leave one row, and no prompt or
    answer text is copied into the activity log on the way."""
    org, user = await _org()
    hooks = str(uuid.uuid4())
    sid, _ = await _open(org, user, hooks)
    marker = uuid.uuid4().hex
    for i in range(5):
        await _turn(org, user, hooks, sid, prompt=f"prompt-{marker}-{i}")
        await _turn(org, user, hooks, sid, reply=f"reply-{marker}-{i}")
    await _deliver_text(org, user, hooks, sid, f"page-{marker}")
    assert await _stored_turns(org, user, sid) == 1
    async with tenant_session(str(org), str(user)) as s:
        copies = (
            await s.execute(
                select(func.count())
                .select_from(ActivityLog)
                .where(ActivityLog.org_id == org, cast(ActivityLog.diff, Text).contains(marker))
            )
        ).scalar_one()
    assert copies == 0


async def test_an_oversized_prompt_and_answer_are_bounded_by_the_server(
    _embedder: None,  # noqa: F811
) -> None:
    """The hook clips; a host that does not is clipped by the service, and the
    database refuses anything longer whatever writes it."""
    org, user = await _org()
    hooks = str(uuid.uuid4())
    sid, _ = await _open(org, user, hooks)
    await _turn(org, user, hooks, sid, prompt="p" * 50_000)
    await _turn(org, user, hooks, sid, reply="r" * 50_000)
    row = await _row(org, user, sid)
    assert row is not None and row.turn is not None
    assert row.turn.prompt is not None and len(row.turn.prompt) == 4000
    assert row.turn.reply is not None and len(row.turn.reply) == 16000
    with pytest.raises(Exception, match="ck_agent_session_exchanges_prompt"):
        async with tenant_session(str(org), str(user)) as s:
            await s.execute(
                text(
                    "UPDATE agent_session_exchanges SET prompt = repeat('x', 4001) "
                    "WHERE session_id = :s"
                ),
                {"s": sid},
            )


# ---------------------------------------------------------------------------
# Only the last turn, and never a mix of two
# ---------------------------------------------------------------------------


async def test_a_late_answer_of_the_previous_turn_is_not_stored_as_the_answer_of_the_next(
    _embedder: None,  # noqa: F811
) -> None:
    """The hooks run asynchronously and the server orders by arrival (ADR
    0079, limits). The limit it states is an answer that arrives before the
    prompt of its own turn. The other order is not stated: turn 1's Stop is
    slow, the person types turn 2 at once, and turn 1's answer lands after
    turn 2's prompt. The row then shows turn 2's prompt answered by turn
    1's answer, finished, while the session works on turn 2."""
    org, user = await _org()
    hooks = str(uuid.uuid4())
    sid, _ = await _open(org, user, hooks)
    await _turn(org, user, hooks, sid, prompt="turno uno: misura la latenza")
    await _turn(org, user, hooks, sid, prompt="turno due: correggi il difetto")
    await _turn(org, user, hooks, sid, reply="risposta al turno uno: 42 ms")

    row = await _row(org, user, sid)
    assert row is not None and row.turn is not None
    assert (row.turn.prompt, row.turn.reply) != (
        "turno due: correggi il difetto",
        "risposta al turno uno: 42 ms",
    )


async def test_concurrent_prompts_on_one_session_leave_one_consistent_row(
    _embedder: None,  # noqa: F811
) -> None:
    """Eight prompts racing on one session: one row, one of the prompts, and
    no answer carried over from the turn before."""
    org, user = await _org()
    hooks = str(uuid.uuid4())
    sid, _ = await _open(org, user, hooks)
    await _turn(org, user, hooks, sid, prompt="primo")
    await _turn(org, user, hooks, sid, reply=FIRST)
    prompts = [f"concorrente {i}" for i in range(8)]
    await asyncio.gather(*(_turn(org, user, hooks, sid, prompt=p) for p in prompts))
    assert await _stored_turns(org, user, sid) == 1
    row = await _row(org, user, sid)
    assert row is not None and row.turn is not None
    assert row.turn.prompt in prompts
    assert row.turn.reply is None and row.turn.reply_at is None


# ---------------------------------------------------------------------------
# Closing
# ---------------------------------------------------------------------------


async def test_a_close_outcome_reported_twice_closes_once_and_frees_the_task_for_another(
    _embedder: None,  # noqa: F811
) -> None:
    org, user = await _org()
    hooks, agent, agent2 = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
    sid, key = await _open(org, user, hooks)
    async with _token(org, user, agent) as s:
        w = await workers_svc.open_worker(s, org_id=org, actor_id=user, label="cc", join_key=key)
    async with _token(org, user, agent) as s:
        w_b = await workers_svc.open_worker(s, org_id=org, actor_id=user, label="cc2", join_key=key)
    async with tenant_session(str(org), str(user)) as s:
        t1 = await tasks_svc.create_task(s, org_id=org, actor_id=user, title="held 1")
        t2 = await tasks_svc.create_task(s, org_id=org, actor_id=user, title="held 2")
    async with _agent(org, user, agent, w.id) as s:
        await leases_svc.acquire(s, org_id=org, actor_id=user, task_id=t1.id, worker_id=w.id)
    async with _agent(org, user, agent, w_b.id) as s:
        await leases_svc.acquire(s, org_id=org, actor_id=user, task_id=t2.id, worker_id=w_b.id)
    await _turn(org, user, hooks, sid, prompt="Fallo.")

    msg = await _claim_close(org, user, hooks, sid)
    for _ in range(2):
        async with _token(org, user, hooks) as s:
            out = await messages_svc.record_outcome(
                s, org_id=org, actor_id=user, message_id=msg, delivered=True
            )
        assert out.status == "delivered"

    assert await _row(org, user, sid) is None
    assert await _live_leases(org, user, t1.id) == 0
    assert await _live_leases(org, user, t2.id) == 0
    async with tenant_session(str(org), str(user)) as s:
        closes = (
            await s.execute(
                select(func.count())
                .select_from(ActivityLog)
                .where(
                    ActivityLog.entity == "agent_session",
                    ActivityLog.entity_id == sid,
                    ActivityLog.action == "close",
                )
            )
        ).scalar_one()
        for wid in (w.id, w_b.id):
            worker = await s.get(AgentWorker, wid)
            assert worker is not None and worker.closed_at is not None
    assert closes == 1

    # The task is free: another session takes it at once.
    async with _token(org, user, agent2) as s:
        w2 = await workers_svc.open_worker(s, org_id=org, actor_id=user, label="next")
    async with _agent(org, user, agent2, w2.id) as s:
        lease = await leases_svc.acquire(
            s, org_id=org, actor_id=user, task_id=t1.id, worker_id=w2.id
        )
    assert lease.holder_worker_id == w2.id


async def test_a_close_whose_session_already_ended_still_frees_what_its_agents_held(
    _embedder: None,  # noqa: F811
) -> None:
    """The usual order (the docstring of close_on_request): killing the
    process runs SessionEnd, which closes the row before the relay reports.
    The workers must still be closed and the leases freed."""
    org, user = await _org()
    hooks, agent = str(uuid.uuid4()), str(uuid.uuid4())
    sid, key = await _open(org, user, hooks)
    async with _token(org, user, agent) as s:
        w = await workers_svc.open_worker(s, org_id=org, actor_id=user, label="cc", join_key=key)
    async with tenant_session(str(org), str(user)) as s:
        t = await tasks_svc.create_task(s, org_id=org, actor_id=user, title="held")
    async with _agent(org, user, agent, w.id) as s:
        await leases_svc.acquire(s, org_id=org, actor_id=user, task_id=t.id, worker_id=w.id)
    msg = await _claim_close(org, user, hooks, sid)
    async with _token(org, user, hooks) as s:
        await svc.close_session(s, org_id=org, actor_id=user, session_id=sid)
    assert await _live_leases(org, user, t.id) == 1  # SessionEnd alone frees nothing
    async with _token(org, user, hooks) as s:
        await messages_svc.record_outcome(
            s, org_id=org, actor_id=user, message_id=msg, delivered=True
        )
    assert await _live_leases(org, user, t.id) == 0


async def test_a_turn_racing_a_close_leaves_no_exchange_on_the_closed_session(
    _embedder: None,  # noqa: F811
) -> None:
    org, user = await _org()
    hooks = str(uuid.uuid4())
    sid, _ = await _open(org, user, hooks)
    await _turn(org, user, hooks, sid, prompt="primo")
    msg = await _claim_close(org, user, hooks, sid)

    async def close() -> None:
        async with _token(org, user, hooks) as s:
            await messages_svc.record_outcome(
                s, org_id=org, actor_id=user, message_id=msg, delivered=True
            )

    async def late_turn() -> None:
        try:
            await _turn(org, user, hooks, sid, reply="risposta tardiva")
        except NotFoundError:
            pass  # the close won: the session is no longer open to report on

    await asyncio.gather(close(), late_turn(), late_turn())
    assert await _stored_turns(org, user, sid) == 0
    assert await _row(org, user, sid) is None


async def test_neither_another_member_nor_another_credential_closes_a_session(
    _embedder: None,  # noqa: F811
) -> None:
    """A close is asked by the person who opened the session and reported by
    the credential that opened it: another member cannot ask, another
    credential of the same person cannot report it done."""
    org, user = await _org()
    other = await _member_of(org, user)
    hooks = str(uuid.uuid4())
    sid, _ = await _open(org, user, hooks)
    async with _person(org, other) as s:
        with pytest.raises(NotFoundError):
            await messages_svc.request_close(s, org_id=org, actor_id=other, session_id=sid)
    msg = await _claim_close(org, user, hooks, sid)
    stranger = str(uuid.uuid4())
    async with _token(org, user, stranger) as s:
        with pytest.raises(NotFoundError):
            await messages_svc.record_outcome(
                s, org_id=org, actor_id=user, message_id=msg, delivered=True
            )
    async with _token(org, user, stranger) as s:
        with pytest.raises(NotFoundError):
            await svc.close_session(s, org_id=org, actor_id=user, session_id=sid)
    async with _token(org, user, stranger) as s:
        with pytest.raises(NotFoundError):
            await svc.report(
                s,
                org_id=org,
                actor_id=user,
                session_id=sid,
                attention=Attention.YOUR_TURN,
                reply="parole messe in bocca",
            )
    assert await _row(org, user, sid) is not None
