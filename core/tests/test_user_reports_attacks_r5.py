"""Fifth check of problem reports (docs/adr/0130): attacks on ``as_tenant`` as
53fa468c left it, on the order of the locks, and on who is told, by a checker
who did not write them.

Seen failing at 5d713334: the four ``paired`` cases of the last two tests, a
deadlock. At 5433e479 the two on the reporter's side failed already, the two
on the operator's side passed: ``answer`` did not take the task's row."""

from __future__ import annotations

import asyncio
import json
import uuid
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from test_report_intake import _world_and_installation  # type: ignore[import-not-found]
from test_user_reports import AGENT, _World, _world  # type: ignore[import-not-found]
from test_user_reports_attacks import _colleague, _reply  # type: ignore[import-not-found]
from test_user_reports_attacks_r3 import _done, _told  # type: ignore[import-not-found]
from test_user_reports_attacks_r4 import _answer  # type: ignore[import-not-found]
from test_verification_record import _embedder  # type: ignore[import-not-found]

from mycelium_core.ai_providers import LLMResult
from mycelium_core.db import as_tenant, tenant_checkpoint, tenant_session, with_actor
from mycelium_core.errors import DomainError, ForbiddenError
from mycelium_core.models.user_report import ReporterAction
from mycelium_core.services import assistant as assistant_svc
from mycelium_core.services import memberships as mem_svc
from mycelium_core.services import tasks as tasks_svc
from mycelium_core.services import trash as trash_svc
from mycelium_core.services import user_reports as svc
from mycelium_core.services import workflow as wf_svc

__all__ = ["_embedder"]
pytestmark = pytest.mark.usefixtures("_embedder")

NAMES = (
    "app.current_org",
    "app.current_user",
    "app.current_project",
    "app.current_actor_kind",
    "app.current_actor_subject",
    "app.current_role",
    "app.current_worker",
    "app.task_write_needs_worker",
    "app.lease_fence",
)
READ = text("SELECT " + ", ".join(f"coalesce(current_setting('{n}', true), '')" for n in NAMES))


@pytest.mark.parametrize(
    "how",
    [
        "plain",
        "raises",
        "sql error in a savepoint inside",
        "sql error, the window inside the savepoint",
        "nested",
        "with_actor inside",
        "with_actor outside",
        "checkpoint inside",
    ],
)
async def test_every_setting_is_back_however_the_window_ends(how: str) -> None:
    w = await _world()
    async with tenant_session(str(w.rep_org), str(w.rep_user), actor_kind="human_api") as s:
        mine = {
            "app.current_project": str(uuid.uuid4()),
            "app.current_role": "guest",
            "app.current_worker": str(uuid.uuid4()),
            "app.task_write_needs_worker": "on",
            "app.lease_fence": "7",
        }
        for k, v in mine.items():
            await s.execute(text("SELECT set_config(:k, :v, true)"), {"k": k, "v": v})
        before = tuple((await s.execute(READ)).one())
        there = {"org_id": w.op_org, "user_id": w.op_user}

        async def inside(kind: str = "human_api") -> None:
            got = tuple((await s.execute(READ)).one())
            assert got == (str(w.op_org), str(w.op_user), "", kind, "", "", "", "", "")

        if how == "plain":
            async with as_tenant(s, **there):
                await inside()
        elif how == "raises":
            with pytest.raises(RuntimeError):
                async with as_tenant(s, **there):
                    raise RuntimeError
        elif how == "sql error in a savepoint inside":
            async with as_tenant(s, **there):
                with pytest.raises(DBAPIError):
                    async with s.begin_nested():
                        await s.execute(text("SELECT 1/0"))
                await inside()
        elif how == "sql error, the window inside the savepoint":
            with pytest.raises(DBAPIError):
                async with s.begin_nested(), as_tenant(s, **there):
                    await s.execute(text("SELECT 1/0"))
        elif how == "nested":
            async with as_tenant(s, **there):
                async with as_tenant(s, org_id=w.other_org, user_id=w.other_user):
                    pass
                await inside()
        elif how == "with_actor inside":
            async with as_tenant(s, **there), with_actor(s, actor_kind="user_report"):
                await inside("user_report")
        elif how == "with_actor outside":
            async with with_actor(s, actor_kind="user_report"), as_tenant(s, **there):
                await inside("user_report")
        else:
            async with as_tenant(s, **there):
                await tenant_checkpoint(s)
                await inside()
        assert tuple((await s.execute(READ)).one()) == before


async def test_no_window_carries_a_write_of_the_caller(monkeypatch: pytest.MonkeyPatch) -> None:
    """A write left pending by the caller would be flushed inside the window:
    in another workspace, by no worker. None is, on any path."""
    pending: list[str] = []
    real = svc.as_tenant

    def watched(session, **kw):  # type: ignore[no-untyped-def]
        sync = session.sync_session
        pending.extend(repr(o) for o in (*sync.new, *sync.deleted))
        pending.extend(repr(o) for o in sync.dirty if sync.is_modified(o))
        return real(session, **kw)

    monkeypatch.setattr(svc, "as_tenant", watched)
    w = await _world()
    view = await w.file()
    task = await w.task_of(view.id)
    asked = await _answer(w, task.id, "q?", True)
    async with w.operator() as s:  # type: ignore[attr-defined]
        await svc.withdraw_question(
            s,
            org_id=w.op_org,
            actor_id=w.op_user,
            task_id=task.id,
            message_id=asked.messages[-1].id,
        )
    await _done(w, task.id)
    await _reply(w, view.id, "again", ReporterAction.still_broken)
    await _reply(w, view.id, "", ReporterAction.withdraw)
    assert pending == []


async def test_a_model_without_a_worker_is_still_refused_after_an_answer() -> None:
    """The answer opens windows that put the needs-worker rule down: it is
    back for what the same transaction writes next."""
    w = await _world()
    task = await w.task_of((await w.file()).id)
    async with w.operator(AGENT) as s:  # type: ignore[attr-defined]
        armed = tuple((await s.execute(READ)).one())
        assert armed[7] == "on"
        await svc.answer(
            s,
            org_id=w.op_org,
            actor_id=w.op_user,
            task_id=task.id,
            body="hi",
            asks_answer=False,
        )
        assert tuple((await s.execute(READ)).one()) == armed
        with pytest.raises(ForbiddenError):
            async with s.begin_nested():
                await s.execute(text("UPDATE tasks SET title = 'x' WHERE id = :t"), {"t": task.id})


@pytest.mark.parametrize("ask", [False, True])
async def test_a_withdrawal_waiting_behind_an_answer_closes_it(ask: bool) -> None:
    w = await _world()
    view = await w.file()
    task = await w.task_of(view.id)
    async with w.operator() as s:  # type: ignore[attr-defined]
        await svc.answer(
            s,
            org_id=w.op_org,
            actor_id=w.op_user,
            task_id=task.id,
            body="q?",
            asks_answer=ask,
        )
        second = asyncio.create_task(_reply(w, view.id, "", ReporterAction.withdraw))
        await asyncio.sleep(1)
        assert not second.done()
    got = await second
    assert got.phase == svc.Phase.withdrawn
    assert not any(m.open_question for m in got.messages)
    await w.move(task.id, "in_progress")


@pytest.mark.parametrize("ask", [False, True])
async def test_an_answer_behind_a_signed_withdrawal_is_refused(ask: bool) -> None:
    w, inst = await _world_and_installation()
    for _ in range(12):
        rid = (await inst.file("x")).report_id
        task = await w.task_of(rid)
        res = await asyncio.gather(
            inst.write(rid, action="withdraw"),
            _answer(w, task.id, "q?", ask),
            return_exceptions=True,
        )
        assert not isinstance(res[0], BaseException), res[0]
        assert res[1] is not None and (
            isinstance(res[1], DomainError) or not isinstance(res[1], BaseException)
        ), res[1]
        async with w.operator() as s:  # type: ignore[attr-defined]
            msgs = await svc._messages(s, rid)
        assert not [m for m in msgs if m.asks_answer and m.closed_at is None]
        if isinstance(res[1], DomainError):
            assert not [m for m in msgs if m.body == "q?"]


@pytest.mark.parametrize("gone", ["bin", "erased"])
@pytest.mark.parametrize("who", ["guest", "left"])
async def test_one_owner_is_told_whatever_became_of_owner_and_task(gone: str, who: str) -> None:
    w = await _world()
    uid = await _colleague(w)
    view = await w.file()
    task = await w.task_of(view.id)
    await _done(w, task.id)
    async with w.operator() as s:  # type: ignore[attr-defined]
        await tasks_svc.soft_delete_task(
            s,
            org_id=w.op_org,
            actor_id=w.op_user,
            task_id=task.id,
            expected_version=(
                await tasks_svc.get_task(s, org_id=w.op_org, task_id=task.id)
            ).version,
        )
        if gone == "erased":
            await trash_svc.purge_rows(s, task_ids=[task.id], note_ids=[])
        if who == "left":
            await mem_svc.remove_member(s, org_id=w.op_org, actor_id=w.op_user, target_user_id=uid)
        else:
            await mem_svc.set_member_role(
                s, org_id=w.op_org, actor_id=w.op_user, target_user_id=uid, role="guest"
            )
    await _reply(w, view.id, "STILL", ReporterAction.still_broken)
    assert len([b for b in await _told(w, w.op_user) if "STILL" in b]) == 1
    assert not [b for b in await _told(w, uid) if "STILL" in b]


@pytest.mark.parametrize("paired", [False, True], ids=["here", "paired"])
@pytest.mark.parametrize("side", ["operator", "reporter"])
async def test_a_change_of_workflow_and_a_message_together(paired: bool, side: str) -> None:
    """The change moves every task of the project in one transaction, so it
    holds one task's row, and its place in the source's feed, while it waits
    for the next one."""
    deadlocks = 0
    for _ in range(4):
        if paired:
            w, inst = await _world_and_installation()
        else:
            w, inst = await _world(), None
        rids = [
            (await inst.file("x")).report_id if inst is not None else (await w.file()).id
            for _ in range(8)
        ]
        tasks = {(await w.task_of(r)).id: r for r in rids}
        last = max(tasks)
        async with w.operator() as s:  # type: ignore[attr-defined]
            new = await wf_svc.create_workflow(
                s,
                org_id=w.op_org,
                actor_id=w.op_user,
                name="other",
                states=[
                    wf_svc.StateSpec(name="open", is_initial=True, is_terminal=False),
                    wf_svc.StateSpec(name="shut", is_initial=False, is_terminal=True),
                ],
                transitions=[("open", "shut")],
            )
        new_id = getattr(new, "id", new)

        async def change(w: _World = w, new_id: uuid.UUID = new_id) -> None:
            async with w.operator() as s:  # type: ignore[attr-defined]
                await wf_svc.set_default_workflow(
                    s, org_id=w.op_org, actor_id=w.op_user, workflow_id=new_id
                )

        async def write(
            w: _World = w,
            inst: Any = inst,
            rid: uuid.UUID = tasks[last],
            last_: uuid.UUID = last,
        ) -> None:
            await asyncio.sleep(0.1)
            if side == "operator":
                await _answer(w, last_, "hello")
            elif inst is not None:
                await inst.write(rid, "hello")  # type: ignore[attr-defined]
            else:
                await _reply(w, rid, "hello", None)

        res = await asyncio.wait_for(asyncio.gather(change(), write(), return_exceptions=True), 60)
        for r in res:
            if isinstance(r, BaseException):
                print(type(r).__name__, str(r)[:200])
                deadlocks += "eadlock" in str(r)
                assert "eadlock" in str(r), r
    assert deadlocks == 0


class _TwoMoves:
    """The model of a turn that moves two tasks, thinking in between."""

    model_id = "fake-llm"

    def __init__(self, ids: list[uuid.UUID], after_first: asyncio.Event) -> None:
        self.ids, self.after_first, self.step = ids, after_first, 0
        self.seen: list[str] = []

    async def complete(self, *, system: str | None, messages: Any) -> LLMResult:
        self.seen.append(messages[-1][1])
        step, self.step = self.step, self.step + 1
        if step == 1:
            self.after_first.set()
            await asyncio.sleep(1)
        act = (
            {"tool": "set_task_state", "args": {"id": str(self.ids[step]), "state": "in_progress"}}
            if step < 2
            else {"tool": "finish", "args": {"output": "both moved"}}
        )
        return LLMResult(text=json.dumps(act), tokens_in=1, tokens_out=1, model_id=self.model_id)


@pytest.mark.parametrize("side", ["operator", "reporter"])
@pytest.mark.parametrize("paired", [False, True], ids=["here", "paired"])
async def test_an_assistant_turn_on_two_reports_and_a_message_on_the_second(
    paired: bool, side: str
) -> None:
    """A Telegram turn is one transaction over every task it moves, held
    while the model thinks: it has the first task's place in the source's feed
    when it asks for the second task's row."""
    if paired:
        w, inst = await _world_and_installation()
        rids = [(await inst.file(f"r{i}")).report_id for i in range(2)]
    else:
        w, inst = await _world(), None
        rids = [(await w.file(f"r{i}")).id for i in range(2)]
    ids = [(await w.task_of(r)).id for r in rids]
    moved = asyncio.Event()
    llm = _TwoMoves(ids, moved)

    async def write() -> None:
        await moved.wait()
        if side == "operator":
            await _answer(w, ids[1], "hello")
        elif inst is not None:
            await inst.write(rids[1], "hello")
        else:
            await _reply(w, rids[1], "hello", None)

    turn, written = await asyncio.wait_for(
        asyncio.gather(
            assistant_svc.run_turn(
                org_id=w.op_org,
                user_id=w.op_user,
                text="start both",
                turn_key=uuid.uuid4().hex,
                provider=llm,
            ),
            write(),
            return_exceptions=True,
        ),
        60,
    )
    print("turn:", turn, "| message:", repr(written)[:160], "| seen:", llm.seen)
    assert written is None
    assert turn == "both moved"
