"""The worker of an execution the server hosts (task 06283377,
docs/adr/0115, decision 5).

A dispatched run and a Telegram turn are a model's work with no credential
of its own, so no client opens them a worker. The server is their host and
mints one per execution (``agent_workers.mint_hosted``), bound to it and to
no credential: the run's or the turn's writes are stamped with it, two runs
are two workers, a write of a run without it is refused by the database, and
nobody can name it afterwards, the person's own session included.

Observed failing on the branch before this change (b2040a53, its own
migration 0079), each test run against it on 2026-12-09: the run's activity
on its task was stamped with no worker (``{None}``), so was the Telegram
turn's (``create`` and ``set_state`` with ``None``), the run's UPDATE of a
task did not raise, and the two remaining tests found no ``hosted_kind`` to
read.

Mutants, each run against this file:

- ``start_run`` without its ``mint_hosted`` call: three tests fail, the run's
  move refused by the guard (``task.write.needs_worker``), which aborts the
  run's transaction.
- ``belongs_to`` without its ``hosted_kind`` clause: the not-the-person's
  test fails (the person's session wrote as the run's worker).
- ``db._needs_worker`` asking only a model with a token: the guard test
  fails (``DID NOT RAISE``).
"""

from __future__ import annotations

import datetime as dt
import json
import re
import uuid
from collections.abc import Iterator, Sequence
from decimal import Decimal

import pytest
from _fake_embedder import FakeEmbedder
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession
from tests_helpers import seed_ai_assistant_identity

from mycelium_core.ai_providers import LLMResult, set_llm_override
from mycelium_core.db import admin_session, tenant_session, with_actor
from mycelium_core.embedder import set_embedder_override
from mycelium_core.errors import ForbiddenError, NotFoundError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.activity_log import ActivityLog
from mycelium_core.models.agent_run import AgentRun, AgentRunStatus
from mycelium_core.models.agent_worker import AgentWorker
from mycelium_core.models.executor import Executor, ExecutorKind
from mycelium_core.models.schedule import Schedule
from mycelium_core.models.task import Task
from mycelium_core.models.workflow import WorkflowState
from mycelium_core.services import agent_runtime as runtime
from mycelium_core.services import agent_workers as workers_svc
from mycelium_core.services import assistant as assistant_svc
from mycelium_core.services import executors as exec_svc
from mycelium_core.services import scheduler as sch
from mycelium_core.services import tasks as tasks_svc
from mycelium_core.services.auth import signup

_AS_OF = dt.datetime(2026, 1, 12, 8, 0, tzinfo=dt.UTC)


class _Script:
    """A provider that answers from a script, then finishes."""

    model_id = "fake-llm"

    def __init__(self, steps: Sequence[str | object]) -> None:
        self._steps = list(steps)
        self._i = 0

    async def complete(
        self, *, system: str | None, messages: Sequence[tuple[str, str]]
    ) -> LLMResult:
        step = self._steps[self._i] if self._i < len(self._steps) else None
        self._i += 1
        if step is None:
            out = '{"tool": "finish", "args": {"output": "done"}}'
        elif callable(step):
            out = str(step(messages))
        else:
            out = str(step)
        return LLMResult(text=out, tokens_in=1, tokens_out=1, model_id=self.model_id)


@pytest.fixture(autouse=True)
def _embedder() -> Iterator[None]:
    set_embedder_override(FakeEmbedder)
    try:
        yield
    finally:
        set_embedder_override(None)
        set_llm_override(None)


async def _org() -> tuple[uuid.UUID, uuid.UUID]:
    async with admin_session() as s:
        r = await signup(
            s,
            email=f"{uuid.uuid4().hex[:10]}@example.test",
            password="pw-strong-123",
            org_name="HOSTED",
        )
    return r.org_id, r.user_id


async def _executor(s: AsyncSession, org: uuid.UUID, user: uuid.UUID) -> Executor:
    """The only llm executor of the workspace, so the scheduler assigns to it."""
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
    return await exec_svc.create_executor(
        s,
        org_id=org,
        actor_id=user,
        kind=ExecutorKind.llm_agent,
        name="Worker",
        max_parallel=4,
        credit_rate_per_hour=Decimal(0),
        capability_tags=["x"],
    )


async def _dispatched(s: AsyncSession, org: uuid.UUID, user: uuid.UUID, title: str) -> Task:
    ident = await seed_ai_assistant_identity(s, org_id=org, user_id=user)
    task = await tasks_svc.create_task(
        s,
        org_id=org,
        actor_id=user,
        title=title,
        estimate_effort_h=Decimal(2),
        assignee_id=ident.id,
        required_capabilities=["x"],
    )
    await sch.recompute(s, org_id=org, actor_id=user, as_of=_AS_OF)
    row = (await s.execute(select(Schedule).where(Schedule.task_id == task.id))).scalar_one()
    assert row.unassignable is False
    return task


async def _state(s: AsyncSession, task: Task, name: str) -> uuid.UUID:
    workflow = (
        select(WorkflowState.workflow_id).where(WorkflowState.id == task.state_id)
    ).scalar_subquery()
    return (
        await s.execute(
            select(WorkflowState.id).where(
                WorkflowState.workflow_id == workflow, WorkflowState.name == name
            )
        )
    ).scalar_one()


async def _run_moving(org: uuid.UUID, user: uuid.UUID, title: str) -> tuple[AgentRun, Task]:
    """A dispatched run whose model moves its task to ``in_progress``."""
    async with tenant_session(str(org), str(user)) as s:
        if not (
            await s.execute(select(Executor.id).where(Executor.name == "Worker"))
        ).scalar_one_or_none():
            await _executor(s, org, user)
        task = await _dispatched(s, org, user, title)
        target = await _state(s, task, "in_progress")
    set_llm_override(
        lambda: _Script([json.dumps({"tool": "set_task_state", "args": {"state_id": str(target)}})])
    )
    async with tenant_session(str(org), str(user)) as s:
        run = await runtime.start_run(s, org_id=org, actor_id=user, task_id=task.id)
    assert run.status is AgentRunStatus.succeeded, (run.status, run.blocked_reason)
    return run, task


async def _activity_workers(org: uuid.UUID, user: uuid.UUID, task_id: uuid.UUID) -> set[object]:
    async with tenant_session(str(org), str(user)) as s:
        rows = (
            await s.execute(
                select(ActivityLog.action, ActivityLog.worker_id).where(
                    ActivityLog.entity == "task",
                    ActivityLog.entity_id == task_id,
                    ActivityLog.actor_kind == "agent_run",
                )
            )
        ).all()
    assert rows, "the run logged nothing on its task"
    return {r.worker_id for r in rows}


async def _hosted(org: uuid.UUID, user: uuid.UUID, kind: str, key: str) -> AgentWorker:
    async with tenant_session(str(org), str(user)) as s:
        return (
            await s.execute(
                select(AgentWorker).where(
                    AgentWorker.hosted_kind == kind, AgentWorker.hosted_key == key
                )
            )
        ).scalar_one()


async def test_a_runs_move_is_recorded_as_the_runs_worker() -> None:
    org, user = await _org()
    run, task = await _run_moving(org, user, "moved by a run")
    stamped = await _activity_workers(org, user, task.id)
    assert None not in stamped, stamped
    worker = await _hosted(org, user, workers_svc.HOSTED_RUN, str(run.id))
    assert worker.opened_by_token_id is None and worker.closed_at is not None
    assert stamped == {worker.id}
    async with tenant_session(str(org), str(user)) as s:
        revisions = (
            await s.execute(
                text(
                    "SELECT worker_id FROM entity_revision "
                    "WHERE entity_id = :t AND worker_id IS NOT NULL"
                ),
                {"t": task.id},
            )
        ).all()
    assert {r.worker_id for r in revisions} <= {worker.id}


async def test_two_runs_are_two_workers() -> None:
    org, user = await _org()
    first, t1 = await _run_moving(org, user, "first")
    second, t2 = await _run_moving(org, user, "second")
    w1 = await _hosted(org, user, workers_svc.HOSTED_RUN, str(first.id))
    w2 = await _hosted(org, user, workers_svc.HOSTED_RUN, str(second.id))
    assert w1.id != w2.id
    assert await _activity_workers(org, user, t1.id) == {w1.id}
    assert await _activity_workers(org, user, t2.id) == {w2.id}


async def test_a_telegram_turns_writes_are_the_turns_worker() -> None:
    org, user = await _org()

    def created(msgs: Sequence[tuple[str, str]]) -> str:
        m = re.search(r"[0-9a-fA-F-]{36}", msgs[-1][1])
        assert m, msgs[-1][1]
        return json.dumps(
            {"tool": "set_task_state", "args": {"id": m.group(0), "state": "in_progress"}}
        )

    turn = uuid.uuid4().hex
    reply = await assistant_svc.run_turn(
        org_id=org,
        user_id=user,
        text="create it and start it",
        turn_key=turn,
        provider=_Script(['{"tool": "create_task", "args": {"title": "by telegram"}}', created]),
    )
    assert "error" not in reply.lower(), reply
    async with tenant_session(str(org), str(user)) as s:
        rows = (
            await s.execute(
                select(ActivityLog.action, ActivityLog.worker_id).where(
                    ActivityLog.entity == "task", ActivityLog.actor_kind == "human_telegram"
                )
            )
        ).all()
    assert {r.action for r in rows} >= {"create"}, rows
    assert None not in {r.worker_id for r in rows}, rows
    worker = await _hosted(org, user, workers_svc.HOSTED_TELEGRAM_TURN, turn)
    assert {r.worker_id for r in rows} == {worker.id}


async def test_a_run_that_names_no_worker_is_refused_on_a_task() -> None:
    """The guard, whatever door the run's write takes: a run's session that
    the host did not arm writes nothing on a task."""
    org, user = await _org()
    async with tenant_session(str(org), str(user)) as s:
        task = await tasks_svc.create_task(s, org_id=org, actor_id=user, title="t")
    with pytest.raises(ForbiddenError) as refused:
        async with tenant_session(str(org), str(user)) as s:
            async with with_actor(s, actor_kind="agent_run", actor_subject_id=str(uuid.uuid4())):
                # In a savepoint, so the window's restore runs on a live
                # transaction and the refusal is what reaches the test.
                async with s.begin_nested():
                    await s.execute(
                        text("UPDATE tasks SET title = 'x' WHERE id = :t"), {"t": task.id}
                    )
    assert refused.value.code == MessageCode.TASK_WRITE_NEEDS_WORKER


async def test_the_worker_of_a_run_or_a_turn_is_never_the_persons() -> None:
    """It carries no token, which is what a person's own worker looks like;
    it is still nobody's to name, the person's session included."""
    org, user = await _org()
    run, _task = await _run_moving(org, user, "a run")
    turn = uuid.uuid4().hex
    await assistant_svc.run_turn(
        org_id=org, user_id=user, text="hi", turn_key=turn, provider=_Script(["hello"])
    )
    for kind, key in (
        (workers_svc.HOSTED_RUN, str(run.id)),
        (workers_svc.HOSTED_TELEGRAM_TURN, turn),
    ):
        hosted = await _hosted(org, user, kind, key)
        # Reopened, as a still-running execution's would be: closed, it is
        # refused for that reason alone.
        async with tenant_session(str(org), str(user)) as s:
            reopened = await s.execute(
                text("UPDATE agent_workers SET closed_at = NULL WHERE id = :w"), {"w": hosted.id}
            )
            assert reopened.rowcount == 1  # type: ignore[attr-defined]
        for who in ({"actor_kind": "human_api"}, {"actor_kind": "human_direct"}):
            with pytest.raises(NotFoundError) as refused:
                async with tenant_session(  # type: ignore[call-overload]
                    str(org), str(user), worker_id=hosted.id, **who
                ):
                    pass
            assert refused.value.code == MessageCode.WORKER_NOT_FOUND


async def test_a_run_whose_audit_fails_closes_its_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    """The minted worker is closed whatever ends the run, from its mint to its
    close, not only when the loop raises: an error in the run's own audit,
    after the loop returned, left it committed open, since the dispatch loop
    catches the exception and commits the same transaction
    (``dispatch_loop._dispatch_one``). This does what that loop does.

    Observed failing before the cover was extended (second verification of
    task 06283377): ``RuntimeError`` raised and ``closed_at`` NULL."""
    org, user = await _org()

    async def _broken_audit(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("audit refused")

    monkeypatch.setattr(runtime, "_audit_run", _broken_audit)
    async with tenant_session(str(org), str(user)) as s:
        await _executor(s, org, user)
        task = await _dispatched(s, org, user, "an audit that fails")
    set_llm_override(lambda: _Script([]))
    async with tenant_session(str(org), str(user)) as s:
        with pytest.raises(RuntimeError, match="audit refused"):
            await runtime.start_run(s, org_id=org, actor_id=user, task_id=task.id)
    async with tenant_session(str(org), str(user)) as s:
        minted = (
            await s.execute(
                select(AgentWorker.closed_at).where(
                    AgentWorker.hosted_kind == workers_svc.HOSTED_RUN
                )
            )
        ).all()
    assert len(minted) == 1, minted
    assert minted[0].closed_at is not None, "a run whose audit failed left its worker open"
