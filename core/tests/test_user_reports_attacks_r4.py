"""Fourth check of problem reports (docs/adr/0130): attacks on the corrections
of 5433e479, by a checker who did not write them.

Seen failing at 5433e479: ``test_an_answer_waiting_behind_a_withdrawal_is_refused``
(both cases), ``test_owner_demoted[guest]``. ``test_every_pair_together`` met the
first of them in one run and not in another: its rounds are not made to meet."""

from __future__ import annotations

import asyncio
import uuid
from collections import Counter

import pytest
from sqlalchemy import func, select, text
from test_user_reports import _World, _world  # type: ignore[import-not-found]
from test_user_reports_attacks import (  # type: ignore[import-not-found]
    _back_from,
    _colleague,
    _notices,
    _reply,
)
from test_user_reports_attacks_r3 import _done, _told  # type: ignore[import-not-found]
from test_verification_record import _embedder  # type: ignore[import-not-found]

from mycelium_core.errors import DomainError
from mycelium_core.models.notification import Notification
from mycelium_core.models.user_report import ReporterAction, UserReport, UserReportMessage
from mycelium_core.services import memberships as mem_svc
from mycelium_core.services import person_notify
from mycelium_core.services import tasks as tasks_svc
from mycelium_core.services import trash as trash_svc
from mycelium_core.services import user_reports as svc

__all__ = ["_embedder"]
pytestmark = pytest.mark.usefixtures("_embedder")


async def _answer(w: _World, task_id: uuid.UUID, body: str, ask: bool = False):  # type: ignore[no-untyped-def]
    async with w.operator() as s:  # type: ignore[attr-defined]
        return await svc.answer(
            s, org_id=w.op_org, actor_id=w.op_user, task_id=task_id, body=body, asks_answer=ask
        )


async def _channel(w: _World, uid: uuid.UUID) -> None:
    async with w.operator() as s:  # type: ignore[attr-defined]
        await s.execute(
            text(
                "INSERT INTO notification_prefs (org_id, user_id, channel, enabled, target)"
                " VALUES (:o, :u, 'email', true, 'x@example.test')"
                " ON CONFLICT (org_id, user_id, channel) DO UPDATE SET enabled = true"
            ),
            {"o": w.op_org, "u": uid},
        )


@pytest.mark.parametrize("ask", [False, True])
async def test_an_answer_waiting_behind_a_withdrawal_is_refused(ask: bool) -> None:
    """Decision 9: what follows a withdrawal being written at the same time is
    refused as what follows one already written."""
    w = await _world()
    view = await w.file()
    task = await w.task_of(view.id)
    async with w.reporter() as s:  # type: ignore[attr-defined]
        await svc.reply(
            s, reporter_id=w.rep_user, report_id=view.id, body="", action=ReporterAction.withdraw
        )
        second = asyncio.create_task(_answer(w, task.id, "LATE", ask))
        await asyncio.sleep(1)
        assert not second.done()
    got = (await asyncio.gather(second, return_exceptions=True))[0]
    print("answered", type(got).__name__, getattr(got, "phase", got))
    with pytest.raises(DomainError):
        await _answer(w, task.id, "LATER", ask)
    async with w.operator() as s:  # type: ignore[attr-defined]
        held = await svc.open_question_task_ids(s, org_id=w.op_org, task_ids=[task.id])
    print("notices", await _notices(w), "held", held)
    assert isinstance(got, DomainError)
    assert not held
    assert not any("LATE" in b for _, b in await _notices(w))


@pytest.mark.parametrize("role", ["guest", "member"])
async def test_owner_demoted(role: str) -> None:
    w = await _world()
    uid = await _colleague(w)
    view = await w.file()
    task = await w.task_of(view.id)
    await _done(w, task.id)
    await _channel(w, uid)
    async with w.operator() as s:  # type: ignore[attr-defined]
        await mem_svc.set_member_role(
            s, org_id=w.op_org, actor_id=w.op_user, target_user_id=uid, role=role
        )
    await _reply(w, view.id, "GUEST-CASE", ReporterAction.still_broken)
    t = await w.task_of(view.id)
    print(role, "reopened", t.state_id == await w.state("todo"))
    print("owner told", [b for b in await _told(w, uid) if "GUEST-CASE" in b])
    print("ws owner told", [b for b in await _told(w, w.op_user) if "GUEST-CASE" in b])
    assert t.state_id == await w.state("todo")


async def test_both_left_and_several_owners() -> None:
    w = await _world()
    a = await _colleague(w)
    view = await w.file()
    task = await w.task_of(view.id)
    b = await _colleague(w)
    async with w.operator() as s:  # type: ignore[attr-defined]
        await s.execute(
            text("UPDATE tasks SET owner_id = :u WHERE id = :t"), {"u": b, "t": task.id}
        )
    c = await _colleague(w)
    await _done(w, task.id)
    await _channel(w, c)
    async with w.operator() as s:  # type: ignore[attr-defined]
        await mem_svc.set_member_role(
            s, org_id=w.op_org, actor_id=w.op_user, target_user_id=c, role="owner"
        )
        for u in (a, b):
            await mem_svc.remove_member(s, org_id=w.op_org, actor_id=w.op_user, target_user_id=u)
    await _reply(w, view.id, "BOTH", ReporterAction.still_broken)
    assert (await w.task_of(view.id)).state_id == await w.state("todo")
    told = [any("BOTH" in x for x in await _told(w, u)) for u in (a, b, c, w.op_user)]
    print("a b c first-owner", told)
    assert told[:2] == [False, False] and any(told[2:])


async def test_a_reply_after_the_bin_was_emptied() -> None:
    w = await _world()
    view = await w.file()
    task = await w.task_of(view.id)
    async with w.operator() as s:  # type: ignore[attr-defined]
        await tasks_svc.soft_delete_task(
            s, org_id=w.op_org, actor_id=w.op_user, task_id=task.id, expected_version=task.version
        )
        await trash_svc.purge_rows(s, task_ids=[task.id], note_ids=[])
    after = await _reply(w, view.id, "PURGED", ReporterAction.still_broken)
    assert after.phase is svc.Phase.wont_do
    # The checker found that nobody was told, and left it to settle: an owner
    # of the workspace is, since what a reporter writes reaches somebody.
    (told,) = [b for b in await _told(w, w.op_user) if "PURGED" in b]
    assert "deleted for good" in told


async def test_caps() -> None:
    w = await _world()

    async def tell(i: int, kind: str, within: str | None = None, pre: str = "k") -> int:
        async with w.operator() as s:  # type: ignore[attr-defined]
            return await person_notify.tell(
                s,
                org_id=w.op_org,
                person_id=w.op_user,
                kind=kind,
                title="t",
                body="b",
                dedupe_key=f"{pre}:{i}",
                capped_within=within,
            )

    async def count(kind: str) -> dict[str, int]:
        async with w.operator() as s:  # type: ignore[attr-defined]
            rows = await s.execute(
                select(Notification.channel, func.count())
                .where(Notification.kind == kind)
                .group_by(Notification.channel)
            )
            return {str(c): n for c, n in rows.all()}

    await asyncio.gather(*(tell(i, "plain") for i in range(20)))
    await asyncio.gather(*(tell(i, "scoped", "a:", "a") for i in range(20)))
    await asyncio.gather(*(tell(i, "scoped", "b:", "b") for i in range(20)))
    p, s_ = await count("plain"), await count("scoped")
    print(p, s_)
    assert p and set(p.values()) == {10}
    assert set(s_.values()) == {20}


OPS = [
    "withdraw", "still", "confirm", "plain", "answer", "question", "unask",
    "end", "back", "bin", "restore",
]  # fmt: skip


async def _op(w: _World, name: str, rid: uuid.UUID, tid: uuid.UUID) -> None:
    acts = {
        "withdraw": ReporterAction.withdraw,
        "still": ReporterAction.still_broken,
        "confirm": ReporterAction.confirm,
        "plain": None,
    }
    if name in acts:
        await _reply(w, rid, "" if name in ("withdraw", "confirm") else "x", acts[name])
        return
    if name in ("answer", "question"):
        await _answer(w, tid, "y", name == "question")
        return
    async with w.operator() as s:  # type: ignore[attr-defined]
        if name == "unask":
            mid = (
                (
                    await s.execute(
                        select(UserReportMessage.id).where(
                            UserReportMessage.report_id == rid,
                            UserReportMessage.asks_answer.is_(True),
                        )
                    )
                )
                .scalars()
                .first()
            )
            await svc.withdraw_question(
                s, org_id=w.op_org, actor_id=w.op_user, task_id=tid, message_id=mid
            )
            return
        t = await tasks_svc.get_task(s, org_id=w.op_org, task_id=tid)
        if name in ("end", "back"):
            await tasks_svc.set_state(
                s,
                org_id=w.op_org,
                actor_id=w.op_user,
                task_id=tid,
                expected_version=t.version,
                state_id=await w.state("done" if name == "end" else "todo"),
            )
        elif name == "bin":
            await tasks_svc.soft_delete_task(
                s, org_id=w.op_org, actor_id=w.op_user, task_id=tid, expected_version=t.version
            )
        else:
            await s.execute(text("UPDATE tasks SET deleted_at = NULL WHERE id = :t"), {"t": tid})


@pytest.mark.parametrize("start", ["in_progress", "done"])
@pytest.mark.parametrize("first", OPS)
async def test_every_pair_together(first: str, start: str) -> None:
    w = await _world()
    await _back_from(w, "done", "in_progress")
    seen: Counter[str] = Counter()
    bad: list[str] = []
    for second in OPS[OPS.index(first) :]:
        for _ in range(3):
            view = await w.file()
            task = await w.task_of(view.id)
            await w.move(task.id, "in_progress")
            await _answer(w, task.id, "q?", True)
            if start == "done":
                await w.move(task.id, "done")
            res = await asyncio.wait_for(
                asyncio.gather(
                    _op(w, first, view.id, task.id),
                    _op(w, second, view.id, task.id),
                    return_exceptions=True,
                ),
                30,
            )
            for name, r in zip((first, second), res, strict=True):
                if isinstance(r, DomainError):
                    seen[f"{name}: {r.code}"] += 1
                elif isinstance(r, BaseException):
                    bad.append(f"{first}+{second} {name} {type(r).__name__} {str(r)[:200]}")
            async with w.operator() as s:  # type: ignore[attr-defined]
                rep = (
                    await s.execute(select(UserReport).where(UserReport.id == view.id))
                ).scalar_one()
                msgs = await svc._messages(s, view.id)
            if rep.withdrawn_at is not None:
                late = [m.body for m in msgs if m.asks_answer and m.closed_at is None]
                if late:
                    bad.append(f"{first}+{second} open question on a withdrawn report")
                if sum(m.action == "withdraw" for m in msgs) != 1:
                    bad.append(f"{first}+{second} withdrawals stored")
    print(dict(seen))
    for b in bad:
        print(b)
    assert not bad
