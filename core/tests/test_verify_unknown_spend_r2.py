"""Attacks of the second independent check of task dbd0d3df, on 2491b470."""

from __future__ import annotations

import os
import random
import uuid
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, select, text
from sqlalchemy.pool import NullPool
from test_task_close_check import as_owner  # type: ignore[import-not-found]
from test_unknown_spend import (  # type: ignore[import-not-found]
    _closed,
    _limit,
    _preempted,
    _reclaimed,
    _recorded,
    _released,
    _renewal_refused,
    _started,
    _state,
    _swept,
)
from test_verification_record import (  # type: ignore[import-not-found]
    AGENT,
    PERSON,
    REPORT,
    _embedder,
    _Org,
    _org,
)

from mycelium_core.errors import ConflictError
from mycelium_core.models.task_move import TaskMove
from mycelium_core.services import agent_workers as workers_svc
from mycelium_core.services import escalations as esc_svc
from mycelium_core.services import task_leases as leases_svc
from mycelium_core.services.verifications import FailureCause, PossessionCost

__all__ = ["_embedder"]

SENT_BACK = REPORT.model_copy(update={"cause": FailureCause.implementation})


async def _decided(o: _Org, task_id: uuid.UUID, state: str) -> None:
    """A person closes the task, which answers its question, and reopens it."""
    if state != "checking":
        await o.move(PERSON, task_id, "checking")
    await o.move(PERSON, task_id, "closed")
    await o.move(PERSON, task_id, "working")


class _Book:
    """What should be true, kept beside the database and never read from it."""

    def __init__(self) -> None:
        self.costs: list[tuple[int | None, Decimal | None]] = []
        self.tokens: int | None = None
        self.credits: Decimal | None = None
        self.recorded = 0

    def sums(self) -> tuple[int | None, Decimal | None]:
        if not self.costs:
            return 0, Decimal(0)
        t = [c[0] for c in self.costs if c[0] is not None]
        k = [c[1] for c in self.costs if c[1] is not None]
        return (sum(t) if t else None), (sum(k, Decimal(0)) if k else None)

    def undeclared(self) -> tuple[int, int]:
        return sum(c[0] is None for c in self.costs), sum(c[1] is None for c in self.costs)

    def checks(self, held: bool = False) -> tuple[str | None, str | None]:
        out: list[str | None] = []
        for limit, spent, missing in zip(
            (self.tokens, self.credits), self.sums(), self.undeclared(), strict=True
        ):
            if limit is None:
                out.append(None)
            elif (spent or 0) >= limit:
                out.append("exceeded")
            else:
                out.append("unknown" if missing or held else "within")
        return out[0], out[1]


async def _agree(o: _Org, task_id: uuid.UUID, book: _Book, where: str) -> esc_svc.State:
    st = await _state(o, task_id)
    assert (st.spend.tokens, st.spend.credits) == book.sums(), where
    assert (st.spend.tokens_undeclared, st.spend.credits_undeclared) == book.undeclared(), where
    assert (st.spend.possessions, st.spend.held) == (len(book.costs), False), where
    assert (st.checks.tokens, st.checks.credits) == book.checks(), where
    assert len(await _recorded(o, task_id)) == book.recorded, where
    return st


def _cost(rng: random.Random) -> PossessionCost | None:
    tokens = rng.choice([None, 0, 1, 99, 100, 250])
    credits = rng.choice([None, Decimal(0), Decimal("0.0001"), Decimal("2.5"), Decimal(5)])
    if tokens is None and credits is None:
        return rng.choice([None, PossessionCost()])
    return PossessionCost(tokens=tokens, credits=credits)


@pytest.mark.parametrize("seed", range(int(os.environ.get("R2_SEEDS", "8"))))
async def test_random_lives_of_a_task_agree_with_a_book_kept_apart(
    _embedder: None, seed: int
) -> None:
    rng = random.Random(1000 + seed)  # noqa: S311 - a repeatable sequence, not a secret
    o = await _org()
    task_id, book, trail = await _started(o), _Book(), []
    for step in range(7):
        book.tokens = rng.choice([None, 0, 1, 100, 300, 10**6])
        book.credits = rng.choice([None, Decimal(0), Decimal(5), Decimal(10**6)])
        await _limit(o, task_id, tokens=book.tokens, credits=book.credits)
        trail.append(("limit", book.tokens, str(book.credits)))
        st = await _agree(o, task_id, book, f"{seed}/{step} {trail}")
        open_now = [e for e in st.escalations if e.resolved_at is None]
        assert bool(open_now) == ("exceeded" in book.checks()), trail
        if open_now:
            # The close is the person's decision; the reopened task goes on.
            await _decided(o, task_id, "working")
            book.tokens = None if book.tokens is None else (book.sums()[0] or 0) + 50
            book.credits = None if book.credits is None else (book.sums()[1] or 0) + Decimal(2)
            await _limit(o, task_id, tokens=book.tokens, credits=book.credits)
            trail.append(("raised", book.tokens, str(book.credits)))
            await _agree(o, task_id, book, f"{seed}/{step} {trail}")
        worker = await o.worker(uuid.uuid4().hex[:6])
        await o.take(task_id, worker)
        held = await _state(o, task_id)
        assert held.spend.held and (held.checks.tokens, held.checks.credits) == book.checks(True)
        how = rng.choice(["handoff", "send_back", "close", "release", "close_worker", "sweep"])
        cost = _cost(rng)
        trail.append((how, str(cost)))
        extra: dict[str, Any] = {} if cost is None else {"cost": cost}
        if how == "handoff":
            await o.move(AGENT, task_id, "checking", worker, **extra)
        elif how in ("send_back", "close"):
            # A checker's possession: the work is handed in by another first.
            await _released(o, task_id, worker)
            book.costs.append((None, None))
            book.recorded += "unknown" in book.checks()
            await o.move(PERSON, task_id, "checking")
            checker = await o.worker(uuid.uuid4().hex[:6])
            await o.take(task_id, checker)
            into = "working" if how == "send_back" else "closed"
            report = SENT_BACK if how == "send_back" else REPORT
            await o.move(AGENT, task_id, into, checker, report=report, **extra)
        elif how == "release":
            await _released(o, task_id, worker)
            cost = None
        elif how == "close_worker":
            await _closed(o, task_id, worker)
            cost = None
        else:
            await _swept(o, task_id, worker)
            cost = None
        book.costs.append((None, None) if cost is None else (cost.tokens, cost.credits))
        book.recorded += "unknown" in book.checks()
        st = await _agree(o, task_id, book, f"{seed}/{step} {trail}")
        open_now = [e for e in st.escalations if e.resolved_at is None]
        over = "exceeded" in book.checks()
        reasons = {str(e.reason) for e in open_now}
        if how == "close":
            assert reasons == set(), trail
            await o.move(PERSON, task_id, "working")
        elif how != "close_worker":
            assert ("budget" in reasons) == over, trail
        if open_now:
            await _decided(o, task_id, "checking" if how == "handoff" else "working")
        elif how == "handoff":
            await o.move(PERSON, task_id, "working")


def _aged(task_id: uuid.UUID, seconds: int) -> None:
    as_owner(
        text(
            "UPDATE task_leases SET acquired_at = now() - make_interval(secs => :s)"
            " WHERE task_id = :t AND released_at IS NULL"
        ),
        {"t": task_id, "s": seconds},
    )


async def _handed_on(o: _Org, task_id: uuid.UUID, worker: uuid.UUID) -> None:
    await o.move(AGENT, task_id, "checking", worker)


async def _moved_by_a_person(o: _Org, task_id: uuid.UUID, worker: uuid.UUID) -> None:
    await o.move(PERSON, task_id, "checking")


ENDS = [_handed_on, _moved_by_a_person, _released, _swept, _closed, _preempted]


@pytest.mark.parametrize("ends", ENDS, ids=lambda f: f.__name__.strip("_"))
async def test_a_spent_budget_in_seconds_comes_back_by_every_end(
    _embedder: None, ends: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    """At the end itself, or at the latest at the next take."""
    o = await _org()
    task_id = await _started(o, seconds=600)
    worker = await o.worker("w")
    await o.take(task_id, worker)
    _aged(task_id, 700)
    await ends(o, task_id, worker)
    at_once = [str(e.reason) for e in (await _state(o, task_id)).escalations]
    with pytest.raises(ConflictError):
        await o.take(task_id, await o.worker("n"))
    later = [str(e.reason) for e in (await _state(o, task_id)).escalations]
    with capsys.disabled():
        print(f"\nR2 {ends.__name__}: at once {at_once}, after a refused take {later}")


@pytest.mark.parametrize("who", ["agent", "person", "person who drops it"])
async def test_a_close_past_the_seconds_asks_nothing(_embedder: None, who: str) -> None:
    """``dropped`` is terminal and does not close the work: it ends it too."""
    o = await _org()
    task_id = await _started(o, seconds=600)
    a, b = await o.worker("a"), await o.worker("b")
    await o.take(task_id, a)
    await o.move(AGENT, task_id, "checking", a)
    await o.take(task_id, b)
    _aged(task_id, 700)
    if who == "agent":
        await o.move(AGENT, task_id, "closed", b, report=REPORT)
    else:
        await o.move(PERSON, task_id, "closed" if who == "person" else "dropped")
    st = await _state(o, task_id)
    assert (st.checks.seconds, st.escalations) == ("exceeded", [])


@pytest.mark.parametrize("into", ["closed", "dropped"])
async def test_a_finished_task_past_its_budget_and_what_a_person_does_next(
    _embedder: None, into: str, capsys: pytest.CaptureFixture[str]
) -> None:
    o = await _org()
    task_id = await _started(o, tokens=1000)
    a, b = await o.worker("a"), await o.worker("b")
    await o.take(task_id, a)
    await o.move(AGENT, task_id, "checking", a, cost=PossessionCost(tokens=600))
    await o.take(task_id, b)
    if into == "closed":
        cost = PossessionCost(tokens=600)
        await o.move(AGENT, task_id, into, b, report=REPORT, cost=cost)
    else:
        await o.move(PERSON, task_id, into)
        as_owner(
            text("UPDATE task_leases SET cost_tokens = 600 WHERE task_id = :t"), {"t": task_id}
        )
    assert (await _state(o, task_id)).escalations == []
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        await leases_svc.acquire(s, org_id=o.org, actor_id=o.user, task_id=task_id)
    taken = len((await _state(o, task_id)).escalations)
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        await leases_svc.preempt(s, org_id=o.org, actor_id=o.user, task_id=task_id)
    await _limit(o, task_id, tokens=1100)
    limited = len((await _state(o, task_id)).escalations)
    with capsys.disabled():
        print(f"\nR2 finished ({into}): after a person's take {taken}, after a budget {limited}")


async def test_the_budget_removed_while_an_agent_holds_the_task(_embedder: None) -> None:
    o = await _org()
    task_id = await _started(o, tokens=100)
    worker = await o.worker("w")
    await o.take(task_id, worker)
    await _limit(o, task_id)
    await o.move(AGENT, task_id, "checking", worker, cost=PossessionCost(tokens=500))
    st = await _state(o, task_id)
    assert (st.escalations, st.checks.tokens, st.spend.tokens) == ([], None, 500)
    assert await _recorded(o, task_id) == []
    await _limit(o, task_id, tokens=501)
    assert (await _state(o, task_id)).escalations == []
    await _limit(o, task_id, tokens=500)
    assert [str(e.reason) for e in (await _state(o, task_id)).escalations] == ["budget"]


async def test_a_renewal_past_the_seconds_records_and_returns_once(_embedder: None) -> None:
    o = await _org()
    task_id = await _started(o, tokens=1000)
    worker = await o.worker("w")
    await o.take(task_id, worker)
    await _renewal_refused(o, task_id, worker)
    st = await _state(o, task_id)
    assert [str(e.reason) for e in st.escalations] == ["budget"]
    assert set(st.escalations[0].detail["over"]) == {"seconds"}
    assert (st.checks.tokens, st.spend.tokens_undeclared) == ("unknown", 1)


async def test_a_reclaim_by_the_next_taker_past_the_seconds(_embedder: None) -> None:
    o = await _org()
    task_id = await _started(o, tokens=1000, seconds=600)
    worker = await o.worker("w")
    await o.take(task_id, worker)
    _aged(task_id, 700)
    with pytest.raises(ConflictError):
        await _reclaimed(o, task_id, worker)
    st = await _state(o, task_id)
    print(st.escalations, st.spend)
    await _swept(o, task_id, worker)
    st = await _state(o, task_id)
    assert [str(e.reason) for e in st.escalations] == ["budget"]
    assert len(await _recorded(o, task_id)) == 1


async def test_another_workspace_s_leases_are_no_part_of_the_spend(_embedder: None) -> None:
    """The owner role's sessions see every workspace, a person's only theirs."""
    a, b = await _org(), await _org()
    mine, theirs = await _started(a, tokens=1000), await _started(b, tokens=1000)
    for o, task_id in ((a, mine), (b, theirs)):
        w = await o.worker("w")
        await o.take(task_id, w)
        await o.move(AGENT, task_id, "checking", w)
    engine = create_engine(os.environ["MYCELIUM_DATABASE_URL_SYNC"], poolclass=NullPool)
    with engine.connect() as c:
        n = c.execute(
            text("SELECT count(*) FROM task_leases WHERE task_id IN (:a, :b)"),
            {"a": mine, "b": theirs},
        ).scalar_one()
    assert n == 2
    async with a.session(PERSON) as s:  # type: ignore[attr-defined]
        assert (await esc_svc.spent(s, task_id=theirs)).possessions == 0
        assert (await esc_svc.spent(s, task_id=mine)).possessions == 1


async def test_the_first_check_s_backfill_attack_through_the_new_migration(
    own_migrated_database: str, _embedder: None
) -> None:
    """Its a04 word for word, but for the way to the backfill: a step of
    alembic down and up instead of the file and the constant it looked up.
    Beside it a model's lease that ended the same way, in another workspace."""
    a, b = await _org(), await _org()
    task_id, theirs = await _started(a, tokens=1000), await _started(b, tokens=1000)
    async with a.session(PERSON) as s:  # type: ignore[attr-defined]
        w = await workers_svc.open_worker(s, org_id=a.org, actor_id=a.user, label="mine")
        await leases_svc.acquire(s, org_id=a.org, actor_id=a.user, task_id=task_id, worker_id=w.id)
    await a.move(PERSON, task_id, "checking", w.id)
    agent = await b.worker("w")
    await b.take(theirs, agent)
    await b.move(AGENT, theirs, "checking", agent)
    assert (await _state(a, task_id)).checks.tokens == "within"
    async with a.session(PERSON) as s:  # type: ignore[attr-defined]
        taken = select(TaskMove.mover_class).where(
            TaskMove.task_id == task_id, TaskMove.kind == "take"
        )
        assert list((await s.execute(taken)).scalars()) == ["person"]
    config = Config(str(Path(__file__).parents[1] / "alembic.ini"))
    command.downgrade(config, "0133")
    command.upgrade(config, "0134")
    st = await _state(a, task_id)
    assert (st.spend.tokens, st.checks.tokens) == (0, "within")
    st = await _state(b, theirs)
    assert (st.spend.tokens, st.spend.tokens_undeclared, st.checks.tokens) == (None, 1, "unknown")


async def test_each_lease_of_a_task_two_kinds_of_holder_had_is_read_from_its_own_take(
    own_migrated_database: str, _embedder: None
) -> None:
    """Joined on the task alone, a person's take made the agent's possession
    a person's, and its undeclared cost zero. No other test holds the instant."""
    o = await _org()
    task_id = await _started(o, tokens=1000)
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        await leases_svc.acquire(s, org_id=o.org, actor_id=o.user, task_id=task_id)
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        await leases_svc.preempt(s, org_id=o.org, actor_id=o.user, task_id=task_id)
    worker = await o.worker("w")
    await o.take(task_id, worker)
    await o.move(AGENT, task_id, "checking", worker)
    before = (await _state(o, task_id)).spend
    assert (before.tokens, before.possessions, before.tokens_undeclared) == (None, 1, 1)
    config = Config(str(Path(__file__).parents[1] / "alembic.ini"))
    command.downgrade(config, "0133")
    command.upgrade(config, "0134")
    after = (await _state(o, task_id)).spend
    assert (after.tokens, after.possessions, after.tokens_undeclared) == (None, 1, 1)


async def test_the_seconds_are_never_unknown_while_an_agent_holds_the_task(
    _embedder: None,
) -> None:
    o = await _org()
    task_id = await _started(o, tokens=1000, credits=Decimal(5), seconds=86400)
    await o.take(task_id, await o.worker("w"))
    checks = (await _state(o, task_id)).checks
    assert (checks.tokens, checks.credits, checks.seconds) == ("unknown", "unknown", "within")
