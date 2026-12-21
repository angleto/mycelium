"""Independent verification of task 06283377 (docs/adr/0115) in core.

Attacks written by a verifier who did not write the feature, on 2.6 at
e67cb8cd. Each test states what it attacks. A red test is a defect; the
others pin a boundary that held, or the trust boundary the design chose.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import uuid
from collections.abc import Iterator, Sequence
from decimal import Decimal

import pytest
from _fake_embedder import FakeEmbedder
from sqlalchemy import func, select, text
from tests_helpers import as_agent, seed_ai_assistant_identity

from mycelium_core.ai_providers import LLMResult, set_llm_override
from mycelium_core.config import get_settings
from mycelium_core.db import admin_session, tenant_session
from mycelium_core.embedder import set_embedder_override
from mycelium_core.errors import NotFoundError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.activity_log import ActivityLog
from mycelium_core.models.agent_run import AgentRunStatus
from mycelium_core.models.agent_worker import AgentWorker
from mycelium_core.models.entity_revision import EntityRevision
from mycelium_core.models.executor import Executor, ExecutorKind
from mycelium_core.models.workflow import WorkflowState
from mycelium_core.services import agent_runtime as runtime
from mycelium_core.services import agent_tokens as at_svc
from mycelium_core.services import agent_workers as workers_svc
from mycelium_core.services import assistant as assistant_svc
from mycelium_core.services import executors as exec_svc
from mycelium_core.services import scheduler as sch
from mycelium_core.services import tasks as tasks_svc
from mycelium_core.services.auth import signup
from mycelium_mcp.gateway import execute_tool


@pytest.fixture(autouse=True)
def _embedder() -> Iterator[None]:
    set_embedder_override(FakeEmbedder)
    try:
        yield
    finally:
        set_embedder_override(None)
        set_llm_override(None)


@pytest.fixture
def _lease_rule() -> Iterator[None]:
    settings = get_settings()
    before = settings.task_lease_required_for_agents
    settings.task_lease_required_for_agents = True
    try:
        yield
    finally:
        settings.task_lease_required_for_agents = before


async def _org(name: str = "VERIFY-ATTRIB") -> tuple[uuid.UUID, uuid.UUID]:
    async with admin_session() as s:
        r = await signup(
            s,
            email=f"{uuid.uuid4().hex[:10]}@example.test",
            password="pw-strong-123",
            org_name=name,
        )
    return r.org_id, r.user_id


async def _token(org: uuid.UUID, user: uuid.UUID) -> tuple[str, uuid.UUID]:
    async with tenant_session(str(org), str(user)) as s:
        m = await at_svc.mint(s, org_id=org, actor_id=user, name="agent")
    return m.raw, m.token.id


async def _worker(org: uuid.UUID, user: uuid.UUID, token_id: uuid.UUID) -> uuid.UUID:
    async with tenant_session(
        str(org), str(user), actor_kind="mcp_token", actor_subject_id=str(token_id)
    ) as s:
        return (await workers_svc.open_worker(s, org_id=org, actor_id=user)).id


async def _task(org: uuid.UUID, user: uuid.UUID, title: str = "shared") -> uuid.UUID:
    async with tenant_session(str(org), str(user), actor_kind="human_api") as s:
        return (await tasks_svc.create_task(s, org_id=org, actor_id=user, title=title)).id


# ---------------------------------------------------------------------------
# e. Concurrency
# ---------------------------------------------------------------------------


async def test_concurrent_sessions_on_one_credential_each_name_their_own(
    _lease_rule: None,
) -> None:
    """Two sessions on one credential write the same task at the same time,
    interleaved on the event loop. The worker rides a ContextVar on the MCP
    side and a transaction setting on the database side: a leak between
    concurrent calls would stamp a comment with the other session's
    worker."""
    org, user = await _org()
    raw, token_id = await _token(org, user)
    w1 = await _worker(org, user, token_id)
    w2 = await _worker(org, user, token_id)
    task_id = await _task(org, user)
    calls = []
    async with as_agent(raw):
        for i in range(12):
            w = w1 if i % 2 == 0 else w2
            calls.append(
                execute_tool(
                    "add_comment",
                    {"task_id": str(task_id), "body": f"{w}:{i}", "worker_id": str(w)},
                )
            )
        outs = await asyncio.gather(*calls)
    for out in outs:
        assert isinstance(out, dict) and "error" not in out, out
    async with tenant_session(str(org), str(user)) as s:
        rows = (
            await s.execute(
                select(EntityRevision.worker_id, EntityRevision.snapshot).where(
                    EntityRevision.entity_kind == "annotation",
                    EntityRevision.worker_id.in_([w1, w2]),
                )
            )
        ).all()
    assert len(rows) == 12, rows
    for r in rows:
        body = str(r.snapshot.get("body") or r.snapshot.get("text") or "")
        assert body.startswith(str(r.worker_id)), (r.worker_id, body)


# ---------------------------------------------------------------------------
# b. The database's half: what it refuses, and what it trusts
# ---------------------------------------------------------------------------


async def test_a_worker_of_another_workspace_is_refused(_lease_rule: None) -> None:
    """The same person, member of two workspaces: a worker opened in one is
    not found in the other."""
    org_a, user = await _org("A")
    _raw, token_id = await _token(org_a, user)
    w = await _worker(org_a, user, token_id)
    org_b, other = await _org("B")
    with pytest.raises(NotFoundError) as refused:
        async with tenant_session(
            str(org_b),
            str(other),
            actor_kind="mcp_token",
            actor_subject_id=str(token_id),
            worker_id=w,
        ):
            pass
    assert refused.value.code is MessageCode.WORKER_NOT_FOUND


async def test_the_database_stamps_whatever_worker_the_setting_names(_lease_rule: None) -> None:
    """Attack b, raw SQL as the application role. The refusal (MW005) and the
    stamp are the database's, but both read transaction settings the
    application writes, and the stamp checks only that the value looks like
    a uuid. A connection of the application role that sets the settings
    itself writes as a closed worker, as another workspace's worker or as a
    made-up one, and lifts the refusal by clearing ``app.task_write_needs_worker``.

    This pins the boundary the design chose (validation in
    ``agent_workers.admit``, on the application side, the same trust RLS
    places in ``app.current_org``); it is not claimed otherwise by ADR-0115.
    A model reaches no raw SQL, so it is reported as an observation."""
    org, user = await _org()
    _raw, token_id = await _token(org, user)
    closed = await _worker(org, user, token_id)
    async with tenant_session(
        str(org), str(user), actor_kind="mcp_token", actor_subject_id=str(token_id)
    ) as s:
        await workers_svc.close_worker(s, org_id=org, actor_id=user, worker_id=closed)
    task_id = await _task(org, user)
    org_b, user_b = await _org("FOREIGN")
    _raw_b, token_b = await _token(org_b, user_b)
    foreign = await _worker(org_b, user_b, token_b)
    for forged in (closed, foreign, uuid.uuid4()):
        async with tenant_session(
            str(org), str(user), actor_kind="mcp_token", actor_subject_id=str(token_id)
        ) as s:
            await s.execute(
                text(
                    "SELECT set_config('app.current_worker', :w, true),"
                    "       set_config('app.task_write_needs_worker', '', true)"
                ),
                {"w": str(forged)},
            )
            await s.execute(
                text("UPDATE tasks SET title = :t WHERE id = :id"),
                {"t": f"forged {forged}", "id": task_id},
            )
            await s.execute(
                text(
                    "INSERT INTO activity_log (org_id, actor_id, entity, entity_id, action) "
                    "VALUES (:o, :u, 'task', :t, 'forged')"
                ),
                {"o": org, "u": user, "t": task_id},
            )
    async with tenant_session(str(org), str(user)) as s:
        stamped = set(
            (
                await s.execute(
                    select(ActivityLog.worker_id).where(
                        ActivityLog.entity_id == task_id, ActivityLog.action == "forged"
                    )
                )
            ).scalars()
        )
    assert {closed, foreign} <= stamped and len(stamped) == 3, stamped


# ---------------------------------------------------------------------------
# c. Server-minted workers
# ---------------------------------------------------------------------------


class _Script:
    model_id = "fake-llm"

    def __init__(self, steps: Sequence[str]) -> None:
        self._steps = list(steps)
        self._i = 0

    async def complete(
        self, *, system: str | None, messages: Sequence[tuple[str, str]]
    ) -> LLMResult:
        out = (
            self._steps[self._i]
            if self._i < len(self._steps)
            else '{"tool": "finish", "args": {"output": "done"}}'
        )
        self._i += 1
        return LLMResult(text=out, tokens_in=1, tokens_out=1, model_id=self.model_id)


async def _dispatched(org: uuid.UUID, user: uuid.UUID) -> tuple[uuid.UUID, uuid.UUID]:
    """A task dispatched to an llm executor, and the id of its in_progress."""
    async with tenant_session(str(org), str(user)) as s:
        await exec_svc.ensure_default_agent(s, org_id=org)
        default = (
            await s.execute(select(Executor).where(Executor.kind == ExecutorKind.llm_agent))
        ).scalar_one()
        await exec_svc.update_executor(
            s,
            org_id=org,
            actor_id=user,
            executor_id=default.id,
            expected_version=default.version,
            values={"enabled": False},
        )
        await exec_svc.create_executor(
            s,
            org_id=org,
            actor_id=user,
            kind=ExecutorKind.llm_agent,
            name="Worker",
            max_parallel=4,
            credit_rate_per_hour=Decimal(0),
            capability_tags=["x"],
        )
        ident = await seed_ai_assistant_identity(s, org_id=org, user_id=user)
        task = await tasks_svc.create_task(
            s,
            org_id=org,
            actor_id=user,
            title="run",
            estimate_effort_h=Decimal(2),
            assignee_id=ident.id,
            required_capabilities=["x"],
        )
        await sch.recompute(
            s, org_id=org, actor_id=user, as_of=dt.datetime(2026, 1, 12, 8, 0, tzinfo=dt.UTC)
        )
        target = (
            await s.execute(
                select(WorkflowState.id).where(
                    WorkflowState.workflow_id
                    == select(WorkflowState.workflow_id)
                    .where(WorkflowState.id == task.state_id)
                    .scalar_subquery(),
                    WorkflowState.name == "in_progress",
                )
            )
        ).scalar_one()
    return task.id, target


async def test_a_runs_move_record_names_the_runs_worker() -> None:
    """Attack a and c together: a run's move is stamped with the run's
    minted worker on the revision and the activity log, and the record of
    the move (task_moves, which decides the authors of the round) should name
    the same worker. ``agent_runtime._run_tool`` calls ``tasks.set_state``
    with no ``worker_id``, and ``arm_move`` takes the worker from that
    argument, not from the call's worker.

    Observed on e67cb8cd: the move's worker_id is NULL while the activity of
    the same move names the minted worker."""
    org, user = await _org()
    task_id, target = await _dispatched(org, user)
    set_llm_override(
        lambda: _Script([json.dumps({"tool": "set_task_state", "args": {"state_id": str(target)}})])
    )
    async with tenant_session(str(org), str(user)) as s:
        run = await runtime.start_run(s, org_id=org, actor_id=user, task_id=task_id)
    assert run.status is AgentRunStatus.succeeded, (run.status, run.blocked_reason, run.error)
    async with tenant_session(str(org), str(user)) as s:
        hosted = (
            await s.execute(
                select(AgentWorker).where(
                    AgentWorker.hosted_kind == workers_svc.HOSTED_RUN,
                    AgentWorker.hosted_key == str(run.id),
                )
            )
        ).scalar_one()
        moves = (
            await s.execute(
                text(
                    "SELECT worker_id, mover_class FROM task_moves "
                    "WHERE task_id = :t AND into_state_id = :s"
                ),
                {"t": task_id, "s": target},
            )
        ).all()
    assert hosted.closed_at is not None, "the run's worker outlived the run"
    assert moves, "the run's move was not recorded"
    assert [m.worker_id for m in moves] == [hosted.id], moves


async def test_hosted_workers_do_not_accumulate() -> None:
    """Attack c: every execution the server hosts mints a worker; none may be
    left open once its execution ended, whatever the outcome (finished, a
    tool refused, a provider answer that is not JSON, a Telegram turn)."""
    org, user = await _org()
    task_id, _target = await _dispatched(org, user)
    for steps in (
        ['{"tool": "finish", "args": {"output": "ok"}}'],
        ['{"tool": "delete_everything", "args": {}}'],
        [json.dumps({"tool": "set_task_state", "args": {"state_id": str(uuid.uuid4())}})],
    ):
        set_llm_override(lambda steps=steps: _Script(steps))  # type: ignore[misc]
        async with tenant_session(str(org), str(user)) as s:
            await runtime.start_run(s, org_id=org, actor_id=user, task_id=task_id)
    for _ in range(3):
        await assistant_svc.run_turn(
            org_id=org,
            user_id=user,
            text="hi",
            turn_key=uuid.uuid4().hex,
            provider=_Script(["hello"]),
        )
    async with tenant_session(str(org), str(user)) as s:
        minted, still_open = (
            await s.execute(
                select(
                    func.count(),
                    func.count().filter(AgentWorker.closed_at.is_(None)),
                ).where(AgentWorker.hosted_kind.is_not(None))
            )
        ).one()
    assert minted >= 4, minted
    assert still_open == 0, (minted, still_open)


async def test_a_run_that_raises_does_not_leave_its_worker_open() -> None:
    """Attack c: the minted worker is closed by a statement after ``_drive``,
    not in a ``finally``. ``_run_tool`` raises a plain ``ValueError`` when the
    model names a state that is not a uuid, and the dispatch loop
    (``dispatch_loop._dispatch_one``) catches every exception from
    ``start_run``, marks the request failed and COMMITS the same transaction.
    This test does what that loop does around ``start_run``.

    Observed on e67cb8cd: the run's worker is committed open (closed_at
    NULL); only the idle sweep closes it, hours later."""
    org, user = await _org()
    task_id, _target = await _dispatched(org, user)
    set_llm_override(
        lambda: _Script(['{"tool": "set_task_state", "args": {"state_id": "not-a-state"}}'])
    )
    async with tenant_session(str(org), str(user)) as s:
        # The dispatch loop's boundary (dispatch_loop._dispatch_one): it
        # catches, records the failure and lets the transaction commit.
        with pytest.raises(ValueError):
            await runtime.start_run(s, org_id=org, actor_id=user, task_id=task_id)
    async with tenant_session(str(org), str(user)) as s:
        still_open = (
            await s.execute(
                select(func.count()).where(
                    AgentWorker.hosted_kind == workers_svc.HOSTED_RUN,
                    AgentWorker.closed_at.is_(None),
                )
            )
        ).scalar_one()
    assert still_open == 0, "a run that ended in an exception left its minted worker open"
