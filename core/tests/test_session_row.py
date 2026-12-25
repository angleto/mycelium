"""What a session row says about its last turn, and closing a session from
the page (docs/adr/0079 and docs/adr/0078, amendments of 2026-12-08),
against Postgres.

Each test pins one of the things the row was built to answer, and the
failure that answer replaced:

- the last exchange: only the last, overwritten at every turn, gone when
  the session closes;
- the tasks the session touched in its last turn, held or not: moving a task
  into a checking station releases its lease, and the row used to say "no
  task" for a session that had just delivered one;
- a person's seen mark, which moves a finished session out of the group
  that waits for them, and only for them;
- the close a person asks for, carried out by the relay and finished by the
  server, which closes the session and frees what its agents held.

The hooks' and the relay's credential is an ``mcp_token`` subject; the
agent's MCP connector is another; a person on the web is ``human_api`` with
no subject.
"""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import Iterator

import pytest
from _fake_embedder import FakeEmbedder
from sqlalchemy import func, select
from tests_helpers import handoff_if_owed

from mycelium_core.db import admin_session, tenant_session
from mycelium_core.embedder import set_embedder_override
from mycelium_core.errors import ForbiddenError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.agent_session import Attention
from mycelium_core.models.agent_session_exchange import AgentSessionExchange, AgentSessionSeen
from mycelium_core.models.agent_session_message import MessageKind
from mycelium_core.models.agent_worker import AgentWorker
from mycelium_core.models.task_lease import LeaseRelease, TaskLease
from mycelium_core.models.user import User
from mycelium_core.models.workflow import WorkflowState
from mycelium_core.operations import OpCtx
from mycelium_core.operations import sessions as ops
from mycelium_core.services import agent_sessions as svc
from mycelium_core.services import agent_workers as workers_svc
from mycelium_core.services import session_messages as messages_svc
from mycelium_core.services import task_leases as leases_svc
from mycelium_core.services import tasks as tasks_svc
from mycelium_core.services import workflow as wf_svc
from mycelium_core.services.auth import signup
from mycelium_core.services.memberships import add_member

CC = "claude_code"

FIRST = (
    "Stato: il gate è verde e il branch è pushato.\n\n"
    "Ho misurato tre casi e corretto il difetto.\n\n"
    "Lancio la CI adesso, o aspetti il secondo branch?"
)
SECOND = "Stato: CI lanciata, niente aspetta te.\n\nTi scrivo quando finisce."


@pytest.fixture
def _embedder() -> Iterator[None]:
    set_embedder_override(FakeEmbedder)
    try:
        yield
    finally:
        set_embedder_override(None)


def _email() -> str:
    return f"{uuid.uuid4().hex[:10]}@example.test"


async def _org() -> tuple[uuid.UUID, uuid.UUID]:
    async with admin_session() as s:
        r = await signup(s, email=_email(), password="pw-strong-123", org_name="ROW")
    return r.org_id, r.user_id


async def _member_of(org: uuid.UUID, owner: uuid.UUID) -> uuid.UUID:
    async with admin_session() as s:
        r = await signup(s, email=_email(), password="pw-strong-123", org_name="Other")
        email = (await s.execute(select(User.email).where(User.id == r.user_id))).scalar_one()
    async with tenant_session(str(org), str(owner)) as s:
        await add_member(s, org_id=org, actor_id=owner, email=email, role="member")
    return r.user_id


def _token(org: uuid.UUID, user: uuid.UUID, token: str):  # type: ignore[no-untyped-def]  # an async context manager factory, typed by tenant_session
    return tenant_session(str(org), str(user), actor_kind="mcp_token", actor_subject_id=token)


def _agent(org: uuid.UUID, user: uuid.UUID, token: str, worker_id: uuid.UUID):  # type: ignore[no-untyped-def]  # as above
    """A model's session that names its worker, as every write by a model on
    a task must (docs/adr/0115)."""
    return tenant_session(
        str(org), str(user), actor_kind="mcp_token", actor_subject_id=token, worker_id=worker_id
    )


def _person(org: uuid.UUID, user: uuid.UUID):  # type: ignore[no-untyped-def]  # as above
    return tenant_session(str(org), str(user), actor_kind="human_api")


async def _open(org: uuid.UUID, user: uuid.UUID, hooks: str) -> tuple[uuid.UUID, str]:
    async with _token(org, user, hooks) as s:
        row, key = await svc.open_session(
            s,
            org_id=org,
            actor_id=user,
            agent=CC,
            host_ref=uuid.uuid4().hex,
            project="humus",
            machine="lab",
            accepts_messages=True,
        )
        return row.id, key


async def _turn(
    org: uuid.UUID,
    user: uuid.UUID,
    hooks: str,
    sid: uuid.UUID,
    *,
    prompt: str | None = None,
    reply: str | None = None,
    turn: str | None = None,
    ends: bool | None = None,
) -> None:
    """One report as the hooks send it: a prompt with ``working``, an answer
    with ``your_turn``; ``ends`` forces the end of a turn with no answer.
    ``turn`` is the key the hooks name the turn with."""
    ending = reply is not None if ends is None else ends
    async with _token(org, user, hooks) as s:
        await svc.report(
            s,
            org_id=org,
            actor_id=user,
            session_id=sid,
            attention=Attention.YOUR_TURN if ending else Attention.WORKING,
            prompt=prompt,
            reply=reply,
            turn=turn,
        )


async def _row(org: uuid.UUID, user: uuid.UUID, sid: uuid.UUID) -> ops.SessionRowOut | None:
    """The row the page draws, through the operation the page calls."""
    async with _person(org, user) as s:
        page = await ops.list_(OpCtx(session=s, org_id=org, actor_id=user), ops.SessionsListIn())
    return next((r for r in page.sessions if r.session_id == sid), None)


async def _stored_turns(org: uuid.UUID, user: uuid.UUID, sid: uuid.UUID) -> int:
    async with tenant_session(str(org), str(user)) as s:
        return (
            await s.execute(
                select(func.count())
                .select_from(AgentSessionExchange)
                .where(AgentSessionExchange.session_id == sid)
            )
        ).scalar_one()


# ---------------------------------------------------------------------------
# The last exchange
# ---------------------------------------------------------------------------


async def test_the_row_shows_the_last_exchange_only_and_forgets_it_at_the_close(
    _embedder: None,
) -> None:
    org, user = await _org()
    hooks = str(uuid.uuid4())
    sid, _ = await _open(org, user, hooks)

    await _turn(org, user, hooks, sid, prompt="Correggi il difetto e misura.")
    running = await _row(org, user, sid)
    assert running is not None and running.turn is not None
    assert running.turn.prompt == "Correggi il difetto e misura."
    assert running.turn.reply is None

    await _turn(org, user, hooks, sid, reply=FIRST)
    after = await _row(org, user, sid)
    assert after is not None and after.turn is not None
    assert after.turn.prompt == "Correggi il difetto e misura."
    assert after.turn.status == "Stato: il gate è verde e il branch è pushato."
    assert after.turn.ask == "Lancio la CI adesso, o aspetti il secondo branch?"
    assert after.turn.asks is True
    assert after.turn.reply == FIRST

    # The next turn replaces the last, it does not sit beside it.
    await _turn(org, user, hooks, sid, prompt="Lanciala.")
    nxt = await _row(org, user, sid)
    assert nxt is not None and nxt.turn is not None
    assert nxt.turn.prompt == "Lanciala."
    assert nxt.turn.reply is None and nxt.turn.status is None
    await _turn(org, user, hooks, sid, reply=SECOND)
    done = await _row(org, user, sid)
    assert done is not None and done.turn is not None
    assert done.turn.reply == SECOND
    assert done.turn.status == "Stato: CI lanciata, niente aspetta te."
    assert done.turn.asks is False
    assert await _stored_turns(org, user, sid) == 1

    async with _token(org, user, hooks) as s:
        await svc.close_session(s, org_id=org, actor_id=user, session_id=sid)

    assert await _row(org, user, sid) is None
    assert await _stored_turns(org, user, sid) == 0


async def test_a_host_that_does_not_redact_is_redacted_by_the_server(_embedder: None) -> None:
    """The server redacts what it stores whatever the host did: a host that
    sends a prompt as typed, token included, does not put the token on the
    row every member reads."""
    org, user = await _org()
    hooks = str(uuid.uuid4())
    sid, _ = await _open(org, user, hooks)
    token = "ghp_" + "Z" * 36
    await _turn(org, user, hooks, sid, prompt=f"fai il push con {token}")
    row = await _row(org, user, sid)
    assert row is not None and row.turn is not None
    assert row.turn.prompt == "fai il push con [redacted]"


async def test_a_session_the_machine_no_longer_lists_forgets_its_turn(_embedder: None) -> None:
    """The other two close paths keep nothing either: the reconcile here,
    the idle sweep through the same helper."""
    org, user = await _org()
    hooks = str(uuid.uuid4())
    sid, _ = await _open(org, user, hooks)
    await _turn(org, user, hooks, sid, prompt="Fai il deploy.")
    async with tenant_session(str(org), str(user)) as s:
        from sqlalchemy import text

        await s.execute(
            text(
                "UPDATE agent_sessions SET last_seen_at = now() - interval '1 hour' WHERE id = :s"
            ),
            {"s": sid},
        )
    async with _token(org, user, hooks) as s:
        r = await svc.reconcile(s, org_id=org, actor_id=user, agent=CC, machine="lab", alive=[])
    assert r.closed == [sid]
    assert await _stored_turns(org, user, sid) == 0


async def test_a_message_delivered_from_the_page_is_the_prompt_of_the_turn(
    _embedder: None,
) -> None:
    org, user = await _org()
    hooks = str(uuid.uuid4())
    sid, _ = await _open(org, user, hooks)
    await _turn(org, user, hooks, sid, prompt="vecchio prompt")
    await _turn(org, user, hooks, sid, reply=FIRST)

    async with _person(org, user) as s:
        await messages_svc.send(s, org_id=org, actor_id=user, session_id=sid, body="Lanciala.")
    async with _token(org, user, hooks) as s:
        claimed = await messages_svc.claim(s, org_id=org, actor_id=user, session_id=sid)
    assert claimed is not None
    async with _token(org, user, hooks) as s:
        await messages_svc.record_outcome(
            s, org_id=org, actor_id=user, message_id=claimed.id, delivered=True
        )

    row = await _row(org, user, sid)
    assert row is not None and row.turn is not None
    assert row.turn.prompt == "Lanciala."
    assert row.turn.reply is None


async def test_an_answer_is_stored_only_under_the_turn_it_names(_embedder: None) -> None:
    """Turn 1's Stop is slow and lands after turn 2's prompt: its answer and
    its your_turn belong to a turn the row no longer shows, and neither is
    recorded. Turn 2's own answer is."""
    org, user = await _org()
    hooks = str(uuid.uuid4())
    sid, _ = await _open(org, user, hooks)
    await _turn(org, user, hooks, sid, prompt="turno uno", turn="k1")
    await _turn(org, user, hooks, sid, prompt="turno due", turn="k2")
    await _turn(org, user, hooks, sid, reply="risposta uno", turn="k1")
    row = await _row(org, user, sid)
    assert row is not None and row.turn is not None
    assert (row.turn.prompt, row.turn.reply) == ("turno due", None)
    assert row.attention is Attention.WORKING

    await _turn(org, user, hooks, sid, ends=True, turn="k1")
    row = await _row(org, user, sid)
    assert row is not None and row.attention is Attention.WORKING

    await _turn(org, user, hooks, sid, reply="risposta due", turn="k2")
    row = await _row(org, user, sid)
    assert row is not None and row.turn is not None
    assert (row.turn.prompt, row.turn.reply) == ("turno due", "risposta due")
    assert row.attention is Attention.YOUR_TURN


async def test_an_answer_that_arrives_before_its_prompt_is_kept_when_the_prompt_comes(
    _embedder: None,
) -> None:
    """A turn shorter than the hook's start: the Stop reaches the server
    first. The prompt naming the same turn completes the row instead of
    replacing the answer."""
    org, user = await _org()
    hooks = str(uuid.uuid4())
    sid, _ = await _open(org, user, hooks)
    await _turn(org, user, hooks, sid, reply=FIRST, turn="k1")
    await _turn(org, user, hooks, sid, prompt="breve", turn="k1")
    row = await _row(org, user, sid)
    assert row is not None and row.turn is not None
    assert (row.turn.prompt, row.turn.reply) == ("breve", FIRST)


async def test_the_delivery_of_a_page_message_does_not_replace_the_hooks_turn(
    _embedder: None,
) -> None:
    """The host's prompt hook fires for a message written into the session
    (measured on Claude Code 2.1.340) and may reach the server before the
    relay reports the delivery. The delivery names no turn: replacing the
    hook's turn with it would drop the answer the hook's Stop names."""
    org, user = await _org()
    hooks = str(uuid.uuid4())
    sid, _ = await _open(org, user, hooks)
    async with _person(org, user) as s:
        await messages_svc.send(s, org_id=org, actor_id=user, session_id=sid, body="Lanciala.")
    async with _token(org, user, hooks) as s:
        claimed = await messages_svc.claim(s, org_id=org, actor_id=user, session_id=sid)
    assert claimed is not None
    await _turn(org, user, hooks, sid, prompt="Lanciala.", turn="k-page")
    async with _token(org, user, hooks) as s:
        await messages_svc.record_outcome(
            s, org_id=org, actor_id=user, message_id=claimed.id, delivered=True
        )
    await _turn(org, user, hooks, sid, reply=SECOND, turn="k-page")
    row = await _row(org, user, sid)
    assert row is not None and row.turn is not None
    assert (row.turn.prompt, row.turn.reply) == ("Lanciala.", SECOND)


async def test_a_host_that_names_no_turn_keeps_its_answer_unless_two_prompts_cross(
    _embedder: None,
) -> None:
    """Without a key the server pairs an answer only when one prompt is
    open: the ordinary turn keeps its answer, a crossed one loses it, and
    the next ordinary turn pairs again."""
    org, user = await _org()
    hooks = str(uuid.uuid4())
    sid, _ = await _open(org, user, hooks)
    await _turn(org, user, hooks, sid, prompt="uno")
    await _turn(org, user, hooks, sid, reply="risposta uno")
    row = await _row(org, user, sid)
    assert row is not None and row.turn is not None and row.turn.reply == "risposta uno"

    await _turn(org, user, hooks, sid, prompt="due")
    await _turn(org, user, hooks, sid, prompt="tre")
    await _turn(org, user, hooks, sid, reply="risposta due")
    row = await _row(org, user, sid)
    assert row is not None and row.turn is not None
    assert (row.turn.prompt, row.turn.reply) == ("tre", None)
    assert row.attention is Attention.WORKING

    await _turn(org, user, hooks, sid, prompt="quattro")
    await _turn(org, user, hooks, sid, reply="risposta quattro")
    row = await _row(org, user, sid)
    assert row is not None and row.turn is not None
    assert (row.turn.prompt, row.turn.reply) == ("quattro", "risposta quattro")


async def _page_message(
    org: uuid.UUID, user: uuid.UUID, hooks: str, sid: uuid.UUID, body: str
) -> None:
    """A message written on the page, claimed by the relay and delivered."""
    async with _person(org, user) as s:
        await messages_svc.send(s, org_id=org, actor_id=user, session_id=sid, body=body)
    async with _token(org, user, hooks) as s:
        claimed = await messages_svc.claim(s, org_id=org, actor_id=user, session_id=sid)
    assert claimed is not None
    async with _token(org, user, hooks) as s:
        await messages_svc.record_outcome(
            s, org_id=org, actor_id=user, message_id=claimed.id, delivered=True
        )


async def test_two_typed_prompts_with_the_same_text_are_two_turns(_embedder: None) -> None:
    """Only the delivery of a page message and the host's report of it are
    one turn. Two prompts the host reports, even with the same text, are
    two, and an answer arriving after both may be the first one's."""
    org, user = await _org()
    hooks = str(uuid.uuid4())
    sid, _ = await _open(org, user, hooks)
    await _turn(org, user, hooks, sid, prompt="continua")
    await _turn(org, user, hooks, sid, prompt="continua")
    await _turn(org, user, hooks, sid, reply="risposta al primo")
    row = await _row(org, user, sid)
    assert row is not None and row.turn is not None
    assert (row.turn.prompt, row.turn.reply) == ("continua", None)
    assert row.attention is Attention.WORKING


async def test_the_hosts_report_of_a_page_message_is_absorbed_once(_embedder: None) -> None:
    """The delivery and the host's report of the same text are one turn;
    a third report of that text, before any end, is a second turn crossing
    the first, so the answer after it is dropped."""
    org, user = await _org()
    hooks = str(uuid.uuid4())
    sid, _ = await _open(org, user, hooks)
    await _page_message(org, user, hooks, sid, "rilancia i test")
    await _turn(org, user, hooks, sid, prompt="rilancia i test")
    await _turn(org, user, hooks, sid, prompt="rilancia i test")
    await _turn(org, user, hooks, sid, reply="rilanciati")
    row = await _row(org, user, sid)
    assert row is not None and row.turn is not None
    assert (row.turn.prompt, row.turn.reply) == ("rilancia i test", None)
    assert row.attention is Attention.WORKING


async def test_a_keyless_host_that_reports_a_page_message_first_keeps_its_answer(
    _embedder: None,
) -> None:
    """The other order of the two reports of one turn: the host's prompt
    hook reaches the server before the relay's report of the delivery."""
    org, user = await _org()
    hooks = str(uuid.uuid4())
    sid, _ = await _open(org, user, hooks)
    async with _person(org, user) as s:
        await messages_svc.send(s, org_id=org, actor_id=user, session_id=sid, body="scrivi")
    async with _token(org, user, hooks) as s:
        claimed = await messages_svc.claim(s, org_id=org, actor_id=user, session_id=sid)
    assert claimed is not None
    await _turn(org, user, hooks, sid, prompt="scrivi")
    async with _token(org, user, hooks) as s:
        await messages_svc.record_outcome(
            s, org_id=org, actor_id=user, message_id=claimed.id, delivered=True
        )
    await _turn(org, user, hooks, sid, reply="scritto")
    row = await _row(org, user, sid)
    assert row is not None and row.turn is not None
    assert (row.turn.prompt, row.turn.reply) == ("scrivi", "scritto")
    assert row.attention is Attention.YOUR_TURN


async def test_an_end_without_an_answer_closes_the_turn_for_the_next_page_message(
    _embedder: None,
) -> None:
    """What the released CLI sends at Stop, with a page message's turn
    open: the end closes it, so the next page message is one open turn,
    not a second one crossing the first, and a host that does send answers
    has the next one paired."""
    org, user = await _org()
    hooks = str(uuid.uuid4())
    sid, _ = await _open(org, user, hooks)
    await _page_message(org, user, hooks, sid, "primo")
    await _turn(org, user, hooks, sid, ends=True)
    await _page_message(org, user, hooks, sid, "secondo")
    await _turn(org, user, hooks, sid, prompt="secondo")
    await _turn(org, user, hooks, sid, reply="fatto il secondo")
    row = await _row(org, user, sid)
    assert row is not None and row.turn is not None
    assert (row.turn.prompt, row.turn.reply) == ("secondo", "fatto il secondo")
    assert row.attention is Attention.YOUR_TURN


# ---------------------------------------------------------------------------
# What the session touched in its last turn
# ---------------------------------------------------------------------------


async def _stations(org: uuid.UUID, user: uuid.UUID) -> dict[str, uuid.UUID]:
    """A workflow with a checking station, the shape this was measured on:
    a move into it gives the lease back."""
    async with tenant_session(str(org), str(user)) as s:
        w = await wf_svc.create_workflow(
            s,
            org_id=org,
            actor_id=user,
            name=f"stations-{uuid.uuid4().hex[:8]}",
            states=[
                wf_svc.StateSpec(name="todo", ord=0, is_initial=True),
                wf_svc.StateSpec(name="in_progress", ord=1),
                wf_svc.StateSpec(name="verify", ord=2, checks_work=True),
                wf_svc.StateSpec(name="done", ord=3, is_terminal=True),
            ],
            transitions=[
                ("todo", "in_progress"),
                ("in_progress", "verify"),
                ("verify", "done"),
                ("verify", "todo"),
            ],
        )
        await wf_svc.set_default_workflow(s, org_id=org, actor_id=user, workflow_id=w.id)
        rows = (
            (await s.execute(select(WorkflowState).where(WorkflowState.workflow_id == w.id)))
            .scalars()
            .all()
        )
    return {r.name: r.id for r in rows}


async def _deliver(
    org: uuid.UUID,
    user: uuid.UUID,
    agent: str,
    worker_id: uuid.UUID,
    states: dict[str, uuid.UUID],
    title: str,
) -> uuid.UUID:
    """The agent takes a task, works it, and moves it to verify."""
    async with tenant_session(str(org), str(user)) as s:
        task = await tasks_svc.create_task(s, org_id=org, actor_id=user, title=title)
        task_id = task.id
    async with _agent(org, user, agent, worker_id) as s:
        await leases_svc.acquire(s, org_id=org, actor_id=user, task_id=task_id, worker_id=worker_id)
    async with _agent(org, user, agent, worker_id) as s:
        t = await tasks_svc.get_task(s, org_id=org, task_id=task_id)
        t = await tasks_svc.set_state(
            s,
            org_id=org,
            actor_id=user,
            task_id=task_id,
            expected_version=t.version,
            state_id=states["in_progress"],
            worker_id=worker_id,
        )
    async with _agent(org, user, agent, worker_id) as s:
        await leases_svc.acquire(s, org_id=org, actor_id=user, task_id=task_id, worker_id=worker_id)
        t = await tasks_svc.get_task(s, org_id=org, task_id=task_id)
        await handoff_if_owed(
            s,
            org_id=org,
            actor_id=user,
            task_id=task_id,
            into_state_id=states["verify"],
            worker_id=worker_id,
        )
        await tasks_svc.set_state(
            s,
            org_id=org,
            actor_id=user,
            task_id=task_id,
            expected_version=t.version,
            state_id=states["verify"],
            worker_id=worker_id,
        )
    return task_id


async def test_a_session_that_delivered_shows_the_task_after_its_lease_is_released(
    _embedder: None,
) -> None:
    org, user = await _org()
    states = await _stations(org, user)
    hooks, agent = str(uuid.uuid4()), str(uuid.uuid4())
    sid, key = await _open(org, user, hooks)
    async with _token(org, user, agent) as s:
        w = await workers_svc.open_worker(s, org_id=org, actor_id=user, label="cc", join_key=key)
    before = await _deliver(org, user, agent, w.id, states, "Delivered in an earlier turn")

    await _turn(org, user, hooks, sid, prompt="Consegna il task.")
    task_id = await _deliver(org, user, agent, w.id, states, "Fix the sweep")
    await _turn(org, user, hooks, sid, reply="Stato: consegnato in verify.")

    async with tenant_session(str(org), str(user)) as s:
        live = (
            await s.execute(
                select(func.count())
                .select_from(TaskLease)
                .where(TaskLease.task_id == task_id, TaskLease.released_at.is_(None))
            )
        ).scalar_one()
    assert live == 0  # the move gave the lease back: "held" has nothing to say

    row = await _row(org, user, sid)
    assert row is not None
    assert row.held == []
    assert [(t.task_id, t.title, t.state) for t in row.touched] == [
        (task_id, "Fix the sweep", "verify")
    ]
    # Touched before the turn began: not this turn's work.
    assert before not in {t.task_id for t in row.touched}
    assert row.touched_more == 0


async def test_a_session_that_only_edited_a_task_shows_it(_embedder: None) -> None:
    """An edit is a touch: a session that rewrote a task's description and
    moved nothing in this turn has that task on its row, from the write
    attributed to its worker (docs/adr/0115)."""
    org, user = await _org()
    hooks, agent = str(uuid.uuid4()), str(uuid.uuid4())
    sid, key = await _open(org, user, hooks)
    async with _token(org, user, agent) as s:
        w = await workers_svc.open_worker(s, org_id=org, actor_id=user, label="cc", join_key=key)
    async with tenant_session(str(org), str(user)) as s:
        task = await tasks_svc.create_task(s, org_id=org, actor_id=user, title="Spec")
        task_id, version = task.id, task.version
    async with tenant_session(str(org), str(user)) as s:
        other = await tasks_svc.create_task(s, org_id=org, actor_id=user, title="Untouched")
    # Taken before the turn: the lease is no act of this turn, so the edit
    # is the only thing that can put the task on the row.
    async with _agent(org, user, agent, w.id) as s:
        await leases_svc.acquire(s, org_id=org, actor_id=user, task_id=task_id, worker_id=w.id)
    await _turn(org, user, hooks, sid, prompt="Riscrivi la descrizione.")
    async with _agent(org, user, agent, w.id) as s:
        await tasks_svc.update_task(
            s,
            org_id=org,
            actor_id=user,
            task_id=task_id,
            expected_version=version,
            values={"description": "Asserzioni numerate."},
        )
    await _turn(org, user, hooks, sid, reply="Stato: descrizione riscritta.")

    row = await _row(org, user, sid)
    assert row is not None
    assert [t.task_id for t in row.touched] == [task_id]
    assert other.id not in {t.task_id for t in row.touched}


async def test_each_session_counts_from_its_own_turn(_embedder: None) -> None:
    """Two sessions read in one query: the earlier turn of one must not let
    the other show what it did before its own turn began."""
    org, user = await _org()
    states = await _stations(org, user)
    hooks, agent_a, agent_b = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
    a, key_a = await _open(org, user, hooks)
    b, key_b = await _open(org, user, hooks)
    async with _token(org, user, agent_a) as s:
        await workers_svc.open_worker(s, org_id=org, actor_id=user, label="a", join_key=key_a)
    async with _token(org, user, agent_b) as s:
        wb = await workers_svc.open_worker(s, org_id=org, actor_id=user, label="b", join_key=key_b)
    await _turn(org, user, hooks, a, prompt="Turno di a.")
    earlier = await _deliver(org, user, agent_b, wb.id, states, "before b's turn")
    await _turn(org, user, hooks, b, prompt="Turno di b.")
    later = await _deliver(org, user, agent_b, wb.id, states, "in b's turn")

    row_b = await _row(org, user, b)
    assert row_b is not None
    assert [t.task_id for t in row_b.touched] == [later]
    assert earlier not in {t.task_id for t in row_b.touched}


async def test_the_row_lists_three_touched_tasks_furthest_along_first_and_counts_the_rest(
    _embedder: None,
) -> None:
    org, user = await _org()
    states = await _stations(org, user)
    hooks, agent = str(uuid.uuid4()), str(uuid.uuid4())
    sid, key = await _open(org, user, hooks)
    async with _token(org, user, agent) as s:
        w = await workers_svc.open_worker(s, org_id=org, actor_id=user, label="cc", join_key=key)
    await _turn(org, user, hooks, sid, prompt="Lavora la coda.")
    delivered = [await _deliver(org, user, agent, w.id, states, f"d{i}") for i in range(3)]
    async with tenant_session(str(org), str(user)) as s:
        started = await tasks_svc.create_task(s, org_id=org, actor_id=user, title="started")
    async with _agent(org, user, agent, w.id) as s:
        await leases_svc.acquire(s, org_id=org, actor_id=user, task_id=started.id, worker_id=w.id)

    row = await _row(org, user, sid)
    assert row is not None
    assert len(row.touched) == 3
    assert {t.task_id for t in row.touched} == set(delivered)
    assert all(t.state == "verify" for t in row.touched)
    assert row.touched_more == 1


# ---------------------------------------------------------------------------
# Seen
# ---------------------------------------------------------------------------


async def test_a_person_who_saw_a_finished_turn_no_longer_has_it_waiting_until_the_next(
    _embedder: None,
) -> None:
    org, user = await _org()
    other = await _member_of(org, user)
    hooks = str(uuid.uuid4())
    sid, _ = await _open(org, user, hooks)
    await _turn(org, user, hooks, sid, prompt="Fallo.")
    await _turn(org, user, hooks, sid, reply=FIRST)
    row = await _row(org, user, sid)
    assert row is not None and row.group == "asks_you"

    async with _person(org, user) as s:
        await svc.mark_seen(s, org_id=org, actor_id=user, session_id=sid)

    seen = await _row(org, user, sid)
    assert seen is not None and seen.group == "seen" and seen.seen_at is not None
    # Someone else's mark is not this member's.
    theirs = await _row(org, other, sid)
    assert theirs is not None and theirs.group == "asks_you"

    # The next turn ends: it needs the person again, mark or not.
    await _turn(org, user, hooks, sid, prompt="Ancora.")
    await _turn(org, user, hooks, sid, reply=SECOND)
    again = await _row(org, user, sid)
    assert again is not None and again.group == "finished_unseen"


async def test_an_answer_that_arrives_after_the_mark_needs_the_person_again(
    _embedder: None,
) -> None:
    """A message from the page answered with no tool call: the session goes
    from your_turn to your_turn, so the time its attention was entered does
    not move. The mark is older than the new answer, and must not hide it.

    Seen failing on 2026-12-09 against the first version of the group,
    which compared the mark with attention_since alone: the row stayed
    "seen" with an answer the person had not read."""
    org, user = await _org()
    hooks = str(uuid.uuid4())
    sid, _ = await _open(org, user, hooks)
    await _turn(org, user, hooks, sid, prompt="Fallo.")
    await _turn(org, user, hooks, sid, reply=FIRST)
    async with _person(org, user) as s:
        await svc.mark_seen(s, org_id=org, actor_id=user, session_id=sid)
    seen = await _row(org, user, sid)
    assert seen is not None and seen.group == "seen"

    async with _person(org, user) as s:
        await messages_svc.send(s, org_id=org, actor_id=user, session_id=sid, body="Lanciala.")
    async with _token(org, user, hooks) as s:
        claimed = await messages_svc.claim(s, org_id=org, actor_id=user, session_id=sid)
    assert claimed is not None
    async with _token(org, user, hooks) as s:
        await messages_svc.record_outcome(
            s, org_id=org, actor_id=user, message_id=claimed.id, delivered=True
        )
    await _turn(org, user, hooks, sid, reply=SECOND)  # your_turn again, no working between

    again = await _row(org, user, sid)
    assert again is not None and again.turn is not None and again.turn.reply == SECOND
    assert again.attention_since == seen.attention_since  # the state did not move
    assert again.group == "finished_unseen"


async def test_only_a_person_marks_a_session_seen(_embedder: None) -> None:
    org, user = await _org()
    hooks = str(uuid.uuid4())
    sid, _ = await _open(org, user, hooks)
    async with _token(org, user, hooks) as s:
        with pytest.raises(ForbiddenError) as e:
            await svc.mark_seen(s, org_id=org, actor_id=user, session_id=sid)
    assert e.value.code is MessageCode.AGENT_PERSON_ONLY
    async with tenant_session(str(org), str(user)) as s:
        assert (
            await s.execute(select(func.count()).select_from(AgentSessionSeen))
        ).scalar_one() == 0


# ---------------------------------------------------------------------------
# Closing from the page
# ---------------------------------------------------------------------------


async def test_a_close_asked_from_the_page_ends_the_session_and_frees_its_tasks(
    _embedder: None,
) -> None:
    org, user = await _org()
    hooks, agent = str(uuid.uuid4()), str(uuid.uuid4())
    sid, key = await _open(org, user, hooks)
    async with _token(org, user, agent) as s:
        w = await workers_svc.open_worker(s, org_id=org, actor_id=user, label="cc", join_key=key)
    async with tenant_session(str(org), str(user)) as s:
        task = await tasks_svc.create_task(s, org_id=org, actor_id=user, title="Held")
    async with _agent(org, user, agent, w.id) as s:
        await leases_svc.acquire(s, org_id=org, actor_id=user, task_id=task.id, worker_id=w.id)
    await _turn(org, user, hooks, sid, prompt="Fallo.")

    async with _person(org, user) as s:
        asked = await messages_svc.request_close(s, org_id=org, actor_id=user, session_id=sid)
    assert asked.kind is MessageKind.CLOSE
    async with _person(org, user) as s:
        twice = await messages_svc.request_close(s, org_id=org, actor_id=user, session_id=sid)
    assert twice.id == asked.id  # asked twice, sent once

    # A relay that cannot end a process is never handed a close.
    async with _token(org, user, hooks) as s:
        assert await messages_svc.claim(s, org_id=org, actor_id=user, session_id=sid) is None
    async with _token(org, user, hooks) as s:
        claimed = await messages_svc.claim(
            s,
            org_id=org,
            actor_id=user,
            session_id=sid,
            kinds=frozenset({MessageKind.TEXT, MessageKind.CLOSE}),
        )
    assert claimed is not None and claimed.kind is MessageKind.CLOSE and claimed.text == ""
    # Still open while the relay ends the process: nothing is freed before
    # the process is known to be gone.
    assert await _row(org, user, sid) is not None

    async with _token(org, user, hooks) as s:
        out = await messages_svc.record_outcome(
            s, org_id=org, actor_id=user, message_id=claimed.id, delivered=True
        )
    assert out.status == "delivered"

    assert await _row(org, user, sid) is None  # gone from every active group
    assert await _stored_turns(org, user, sid) == 0
    async with tenant_session(str(org), str(user)) as s:
        worker = await s.get(AgentWorker, w.id)
        assert worker is not None and worker.closed_at is not None
        live = (
            await s.execute(
                select(func.count())
                .select_from(TaskLease)
                .where(TaskLease.task_id == task.id, TaskLease.released_at.is_(None))
            )
        ).scalar_one()
    assert live == 0


async def test_a_close_the_relay_could_not_carry_out_closes_nothing(_embedder: None) -> None:
    org, user = await _org()
    hooks = str(uuid.uuid4())
    sid, _ = await _open(org, user, hooks)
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
    assert claimed is not None
    async with _token(org, user, hooks) as s:
        out = await messages_svc.record_outcome(
            s, org_id=org, actor_id=user, message_id=claimed.id, delivered=False, failure="alive"
        )
    assert out.status == "failed"
    assert await _row(org, user, sid) is not None


async def _closes(
    org: uuid.UUID, user: uuid.UUID, *, later: dt.timedelta = dt.timedelta()
) -> list[messages_svc.CloseView]:
    async with _person(org, user) as s:
        return await messages_svc.closes(
            s, org_id=org, actor_id=user, now=dt.datetime.now(dt.UTC) + later
        )


async def _held_session(org: uuid.UUID, user: uuid.UUID) -> tuple[uuid.UUID, str, uuid.UUID]:
    """A session whose agent holds one task: its id, its hooks' credential,
    the task."""
    hooks, agent = str(uuid.uuid4()), str(uuid.uuid4())
    sid, key = await _open(org, user, hooks)
    async with _token(org, user, agent) as s:
        w = await workers_svc.open_worker(s, org_id=org, actor_id=user, label="cc", join_key=key)
    async with tenant_session(str(org), str(user)) as s:
        task = await tasks_svc.create_task(s, org_id=org, actor_id=user, title="Held")
    async with _agent(org, user, agent, w.id) as s:
        await leases_svc.acquire(s, org_id=org, actor_id=user, task_id=task.id, worker_id=w.id)
    return sid, hooks, task.id


async def _carry_out(
    org: uuid.UUID, user: uuid.UUID, hooks: str, sid: uuid.UUID, failure: str | None = None
) -> None:
    async with _token(org, user, hooks) as s:
        claimed = await messages_svc.claim(
            s,
            org_id=org,
            actor_id=user,
            session_id=sid,
            kinds=frozenset({MessageKind.TEXT, MessageKind.CLOSE}),
        )
    assert claimed is not None and claimed.kind is MessageKind.CLOSE
    async with _token(org, user, hooks) as s:
        await messages_svc.record_outcome(
            s,
            org_id=org,
            actor_id=user,
            message_id=claimed.id,
            delivered=failure is None,
            failure=failure,
        )


async def test_the_page_says_what_became_of_a_close_and_which_tasks_it_freed(
    _embedder: None,
) -> None:
    # Until task 32f751d7 the row went and nothing said why: a person who had
    # closed their session read another one's row and believed it had failed.
    org, user = await _org()
    sid, hooks, task = await _held_session(org, user)
    assert await _closes(org, user) == []

    async with _person(org, user) as s:
        await messages_svc.request_close(s, org_id=org, actor_id=user, session_id=sid)
    [c] = await _closes(org, user)
    assert (c.session.id, c.status, c.closed_at) == (sid, "queued", None)
    assert ([t.task_id for t in c.held], c.freed) == ([task], [])

    await _carry_out(org, user, hooks, sid)
    assert await _row(org, user, sid) is None
    # On the page itself, in the read that no longer has the row.
    async with _person(org, user) as s:
        page = await ops.list_(OpCtx(session=s, org_id=org, actor_id=user), ops.SessionsListIn())
    [out] = page.closes
    assert (out.session_id, out.project, out.machine) == (sid, "humus", "lab")
    assert out.closed_at is not None
    assert ([t.title for t in out.freed], out.held) == (["Held"], [])

    assert len(await _closes(org, user, later=dt.timedelta(minutes=14))) == 1
    assert await _closes(org, user, later=dt.timedelta(minutes=16)) == []


async def test_a_session_that_ended_first_is_closed_and_says_what_it_still_holds(
    _embedder: None,
) -> None:
    org, user = await _org()
    sid, hooks, task = await _held_session(org, user)
    async with _person(org, user) as s:
        await messages_svc.request_close(s, org_id=org, actor_id=user, session_id=sid)
    # The host's own end arrives before its relay takes the request: its
    # agents' tasks are left to their deadlines, and the request is given up.
    async with _token(org, user, hooks) as s:
        await svc.close_session(s, org_id=org, actor_id=user, session_id=sid)
    [c] = await _closes(org, user)
    assert c.closed_at is not None and c.status == "not_delivered"
    assert ([t.task_id for t in c.held], c.freed) == ([task], [])


async def test_a_close_that_failed_says_why_and_a_task_passed_on_was_not_freed(
    _embedder: None,
) -> None:
    org, user = await _org()
    sid, hooks, task = await _held_session(org, user)
    async with _person(org, user) as s:
        await messages_svc.request_close(s, org_id=org, actor_id=user, session_id=sid)
    await _carry_out(org, user, hooks, sid, failure="still_running")
    [c] = await _closes(org, user)
    assert (c.status, c.failure, c.closed_at) == ("failed", "still_running", None)

    async with _person(org, user) as s:
        await messages_svc.request_close(s, org_id=org, actor_id=user, session_id=sid)
    # The agent's work on the task ends on its own before the close arrives.
    async with tenant_session(str(org), str(user)) as s:
        lease = await leases_svc.live_lease(s, task_id=task)
        assert lease is not None
        lease.released_at = dt.datetime.now(dt.UTC)
        lease.release_reason = LeaseRelease.done.value
    await _carry_out(org, user, hooks, sid)
    [c] = await _closes(org, user)
    assert c.closed_at is not None and (c.freed, c.held) == ([], [])


async def test_a_close_is_told_to_the_person_who_asked_for_it_only(_embedder: None) -> None:
    org, user = await _org()
    other = await _member_of(org, user)
    sid, hooks, _ = await _held_session(org, user)
    async with _person(org, user) as s:
        await messages_svc.request_close(s, org_id=org, actor_id=user, session_id=sid)
    assert await _closes(org, other) == []
    async with _token(org, user, hooks) as s:
        assert await messages_svc.closes(s, org_id=org, actor_id=user) == []


async def test_only_the_person_who_opened_a_session_asks_to_close_it(_embedder: None) -> None:
    org, user = await _org()
    other = await _member_of(org, user)
    hooks = str(uuid.uuid4())
    sid, _ = await _open(org, user, hooks)
    from mycelium_core.errors import NotFoundError

    async with _person(org, other) as s:
        with pytest.raises(NotFoundError):
            await messages_svc.request_close(s, org_id=org, actor_id=other, session_id=sid)
    async with _token(org, user, hooks) as s:
        with pytest.raises(ForbiddenError):
            await messages_svc.request_close(s, org_id=org, actor_id=user, session_id=sid)
