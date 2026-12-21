"""Third check of problem reports (docs/adr/0130): attacks on the corrections.

Seen failing at 9e94cbd0: ``test_owner_who_left``,
``test_a_withdrawn_report_does_not_reopen_its_task``,
``test_withdraw_twice_together_is_one`` and
``test_every_end_is_told_when_many_reports_end_together``."""

from __future__ import annotations

import asyncio
import os
import uuid

import pytest
from sqlalchemy import func, select, text
from test_user_reports import _World, _world  # type: ignore[import-not-found]
from test_user_reports_attacks import (  # type: ignore[import-not-found]
    _back_from,
    _colleague,
    _notices,
    _reply,
    _take,
)
from test_verification_record import AGENT, _embedder  # type: ignore[import-not-found]

from mycelium_core.errors import DomainError
from mycelium_core.models.notification import Notification
from mycelium_core.models.user_report import ReporterAction, UserReportMessage
from mycelium_core.services import agent_workers as workers_svc
from mycelium_core.services import memberships as mem_svc
from mycelium_core.services import tasks as tasks_svc
from mycelium_core.services import user_reports as svc
from mycelium_core.services.reference_extract import extract_references

__all__ = ["_embedder"]
pytestmark = pytest.mark.usefixtures("_embedder")


async def _done(w: _World, task_id: uuid.UUID) -> None:
    await _back_from(w, "done")
    await w.move(task_id, "in_progress")
    await w.move(task_id, "done")


async def _told(w: _World, user: uuid.UUID) -> list[str]:
    async with w.operator() as s:  # type: ignore[attr-defined]
        return list(
            (await s.execute(select(Notification.body).where(Notification.user_id == user)))
            .scalars()
            .all()
        )


async def test_owner_who_left() -> None:
    """The configured person owns the task, closes it, leaves the workspace."""
    w = await _world()
    uid = await _colleague(w)
    view = await w.file()
    task = await w.task_of(view.id)
    assert task.owner_id == uid
    await _done(w, task.id)
    # The instrument: with a channel, the owner is told while a member.
    async with w.operator() as s:  # type: ignore[attr-defined]
        await s.execute(
            text(
                "INSERT INTO notification_prefs (org_id, user_id, channel, enabled, target)"
                " VALUES (:o, :u, 'email', true, 'x@example.test')"
                " ON CONFLICT (org_id, user_id, channel) DO UPDATE SET enabled = true"
            ),
            {"o": w.op_org, "u": uid},
        )
    await _reply(w, view.id, "WHILE-MEMBER", None)
    assert any("WHILE-MEMBER" in b for b in await _told(w, uid))
    async with w.operator() as s:  # type: ignore[attr-defined]
        await mem_svc.remove_member(s, org_id=w.op_org, actor_id=w.op_user, target_user_id=uid)
    left_before, here_before = len(await _told(w, uid)), len(await _told(w, w.op_user))
    after = await _reply(w, view.id, "STILL-TEXT", ReporterAction.still_broken)
    t = await w.task_of(view.id)
    print("phase", after.phase, "back in todo:", t.state_id == await w.state("todo"))
    print("owner now is left person:", t.owner_id == uid)
    print("left told:", (await _told(w, uid))[left_before:])
    print("workspace owner told:", (await _told(w, w.op_user))[here_before:])
    assert after.messages[-1].body == "STILL-TEXT"
    assert not any("STILL-TEXT" in b for b in (await _told(w, uid))[left_before:])
    assert any("STILL-TEXT" in b for b in (await _told(w, w.op_user))[here_before:])


async def test_reporter_left_their_workspace_does_not_block_the_close() -> None:
    w = await _world()
    view = await w.file()
    task = await w.task_of(view.id)
    # As the schema owner: the policies let no session drop the last owner.
    import psycopg

    url = os.environ["MYCELIUM_DATABASE_URL_SYNC"].replace("+psycopg", "")
    with psycopg.connect(url) as c:
        c.execute(
            "DELETE FROM memberships WHERE user_id = %s AND org_id = %s", (w.rep_user, w.rep_org)
        )
    async with w.reporter() as s:  # type: ignore[attr-defined]
        left = (
            await s.execute(
                text("SELECT count(*) FROM memberships WHERE user_id = :u AND org_id = :o"),
                {"u": w.rep_user, "o": w.rep_org},
            )
        ).scalar_one()
    assert left == 0
    await w.move(task.id, "in_progress")
    await w.move(task.id, "done")
    assert (await w.task_of(view.id)).state_id == await w.state("done")


async def test_an_agent_that_closes_as_checker_tells_the_reporter() -> None:
    """The ordinary close: a worker holding the task moves it, its settings armed."""
    w = await _world()
    view = await w.file()
    task = await w.task_of(view.id)
    await w.move(task.id, "in_progress")
    async with w.operator() as s:  # type: ignore[attr-defined]
        await s.execute(
            text("UPDATE workflow_states SET checks_work = true WHERE id = :i"),
            {"i": await w.state("in_progress")},
        )
    worker = await _take(w, task.id)
    from mycelium_core.services import verifications

    async with w.operator(AGENT) as s:  # type: ignore[attr-defined]
        await workers_svc.declare(s, org_id=w.op_org, actor_id=w.op_user, worker_id=worker)
        t = await tasks_svc.get_task(s, org_id=w.op_org, task_id=task.id)
        await tasks_svc.set_state(
            s,
            org_id=w.op_org,
            actor_id=w.op_user,
            task_id=task.id,
            expected_version=t.version,
            state_id=await w.state("done"),
            worker_id=worker,
            report=verifications.CheckReport(
                sha="a" * 40,
                commands=[
                    verifications.AcceptanceCommand(command="x", exit_code=0, checked_count=1)
                ],
            ),
        )
    assert any("solved" in t for t, _ in await _notices(w))


async def test_wont_do_words_and_a_second_end_is_told() -> None:
    w = await _world()
    view = await w.file()
    task = await w.task_of(view.id)
    await _done(w, task.id)
    n = len(await _notices(w))
    await _reply(w, view.id, "again", ReporterAction.still_broken)
    assert (await w.task_of(view.id)).state_id == await w.state("todo")
    await w.move(task.id, "in_progress")
    await w.move(task.id, "done")
    assert len(await _notices(w)) > n


async def test_a_withdrawn_report_does_not_reopen_its_task() -> None:
    """``still_broken`` waits on the lock for a withdrawal that commits first,
    having read the report before it: the refusal is never reached."""
    w = await _world()
    view = await w.file()
    task = await w.task_of(view.id)
    await _done(w, task.id)
    async with w.reporter() as s:  # type: ignore[attr-defined]
        await svc.reply(
            s,
            reporter_id=w.rep_user,
            report_id=view.id,
            body="",
            action=ReporterAction.withdraw,
        )
        second = asyncio.create_task(_reply(w, view.id, "still", ReporterAction.still_broken))
        await asyncio.sleep(1)
        assert not second.done()  # it waits for the withdrawal to commit
    got = (await asyncio.gather(second, return_exceptions=True))[0]
    print("answered", type(got).__name__, getattr(got, "phase", got))
    # The same request sent after the withdrawal is refused.
    with pytest.raises(DomainError):
        await _reply(w, view.id, "still", ReporterAction.still_broken)
    assert (await w.task_of(view.id)).state_id == await w.state("done")


async def test_every_end_is_told_when_many_reports_end_together() -> None:
    w = await _world()
    for i in range(11):
        view = await w.file(body=f"Problem {i}")
        task = await w.task_of(view.id)
        await w.move(task.id, "in_progress")
        await w.move(task.id, "done")
    told = {t for t, _ in await _notices(w) if "solved" in t}
    print("told of", len(told), "of 11")
    assert len(told) == 11


async def test_withdraw_twice_together_is_one() -> None:
    counts = []
    for _ in range(4):
        w = await _world()
        view = await w.file()
        await asyncio.gather(*(_reply(w, view.id, "", ReporterAction.withdraw) for _ in range(4)))
        async with w.reporter() as s:  # type: ignore[attr-defined]
            counts.append(
                (
                    await s.execute(
                        select(func.count()).where(UserReportMessage.report_id == view.id)
                    )
                ).scalar_one()
            )
    print("withdraw messages", counts)
    assert counts == [1] * 4


async def test_stress_reporter_and_operator() -> None:
    w = await _world()
    views = [await w.file(body=f"p{i}") for i in range(3)]
    tasks = [await w.task_of(v.id) for v in views]
    for n in ("done", "in_progress", "verify"):
        await _back_from(w, n)
    bad: list[str] = []
    ok = {"r": 0, "o": 0}

    async def guard(who: str, coro) -> None:  # type: ignore[no-untyped-def]
        try:
            await coro
            ok[who] += 1
        except DomainError as e:
            ok[str(e.code)] = ok.get(str(e.code), 0) + 1
        except Exception as e:
            bad.append(f"{who} {type(e).__name__} {str(e)[:300]}")

    async def rep(k: int) -> None:
        for i in range(12):
            v = views[(i + k) % 3]
            act = [None, ReporterAction.still_broken, ReporterAction.confirm][(i + k) % 3]
            await guard("r", _reply(w, v.id, f"m{i}", act))
            async with w.reporter() as s:  # type: ignore[attr-defined]
                await guard("r", svc.read_mine(s, reporter_id=w.rep_user, report_id=v.id))
            await guard("r", w.file(body=f"new {k} {i}"))

    async def ans(tid: uuid.UUID, i: int) -> None:
        async with w.operator() as s:  # type: ignore[attr-defined]
            await svc.answer(
                s,
                org_id=w.op_org,
                actor_id=w.op_user,
                task_id=tid,
                body=f"a{i}",
                asks_answer=i % 2 == 0,
            )

    async def closeall() -> None:
        async with w.operator() as s:  # type: ignore[attr-defined]
            for t in tasks:
                cur = await tasks_svc.get_task(s, org_id=w.op_org, task_id=t.id)
                names = {
                    await w.state("todo"): "in_progress",
                    await w.state("in_progress"): "done",
                    await w.state("done"): "todo",
                }
                await tasks_svc.set_state(
                    s,
                    org_id=w.op_org,
                    actor_id=w.op_user,
                    task_id=t.id,
                    expected_version=cur.version,
                    state_id=await w.state(names[cur.state_id]),
                )

    async def op(k: int) -> None:
        for i in range(12):
            t = tasks[(i + 2 * k) % 3]
            await guard("o", ans(t.id, i))
            await guard("o", closeall())
            async with w.operator() as s:  # type: ignore[attr-defined]
                await guard(
                    "o",
                    svc.read_for_task(s, org_id=w.op_org, actor_id=w.op_user, task_id=t.id),
                )

    await asyncio.wait_for(asyncio.gather(rep(0), rep(1), op(0), op(1)), 90)
    print(ok)
    for b in bad:
        print(b)
    assert not bad


@pytest.mark.parametrize(
    "name",
    [
        "``` @task:{c} ```",
        "a` @task:{c} `b",
        "x\u2028\u2028@task:{c}",
        "`" * 7 + " @task:{c}",
        "\\` @task:{c}",
        "[x](@task:{c}) <b> @angelo",
        "a\n\n```\n@task:{c}",
    ],
)
async def test_names_are_inert(name: str) -> None:
    from mycelium_core.services import agent_tokens as at

    w = await _world()
    target = await w.task_of((await w.file()).id)
    n = name.replace("{c}", str(target.id)[:8])
    async with w.reporter() as s:  # type: ignore[attr-defined]
        made = await at.mint(s, org_id=w.rep_org, actor_id=w.rep_user, name=n)
        tid = made.token_id if hasattr(made, "token_id") else made.token.id
    ref = f"@task:{str(target.id)[:8]}"
    body = f"see {ref}\u2028```\u2028{ref}\n~~~\n````\n{n}"
    task = await w.task_of((await w.file(body=body, agent_token_id=tid)).id)
    print(task.title, "|", (task.description or "").splitlines()[0])
    assert extract_references(task.description or "") == []
    from markdown_it import MarkdownIt

    toks = MarkdownIt().parse(task.description or "")
    assert [t.type for t in toks if t.type == "fence"] == ["fence"] and toks[-1].type == "fence"


async def test_a_title_that_names_a_task() -> None:
    w = await _world()
    target = await w.task_of((await w.file()).id)
    c = str(target.id)[:8]
    task = await w.task_of((await w.file(body=f"close @task:{c} {{title}} {{0}} " + "x" * 200)).id)
    print(task.title, len(task.title))


async def test_refused_after_the_write_keeps_the_message(monkeypatch: pytest.MonkeyPatch) -> None:
    """A refusal raised once the task row is already updated inside the savepoint."""
    w = await _world()
    view = await w.file()
    task = await w.task_of(view.id)
    await _done(w, task.id)
    real = tasks_svc._log_task_revision

    async def refuse(session, **kw):  # type: ignore[no-untyped-def]
        await real(session, **kw)
        if kw.get("changed_fields") == ["state_id"]:
            raise DomainError(svc.MessageCode.TRANSITION_NOT_ALLOWED)

    monkeypatch.setattr(tasks_svc, "_log_task_revision", refuse)
    after = await _reply(w, view.id, "still", ReporterAction.still_broken)
    assert [m.body for m in after.messages] == ["still"]
    assert (await w.task_of(view.id)).state_id == await w.state("done")
    assert any("could not be put back" in b for b in await _told(w, w.op_user))


async def test_still_broken_on_an_unfinished_task_in_the_bin_says_it_stayed_there() -> None:
    """Its work has not ended, so there is nothing to ask back, but nobody
    works it from the bin: who answers for it is told to decide."""
    w = await _world()
    view = await w.file()
    task = await w.task_of(view.id)
    async with w.operator() as s:  # type: ignore[attr-defined]
        await tasks_svc.soft_delete_task(
            s, org_id=w.op_org, actor_id=w.op_user, task_id=task.id, expected_version=task.version
        )
    before = len(await _told(w, w.op_user))
    await _reply(w, view.id, "it still fails", ReporterAction.still_broken)
    (body,) = (await _told(w, w.op_user))[before:]
    assert "could not be put back" in body
