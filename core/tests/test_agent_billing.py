"""Agents' time billed as elapsed (docs/adr/0083, section 4), against Postgres.

Each agent entry counts its share of the union of its person's agents'
entries for the same client: k entries covering an instant get 1/k of it
each. The entries are written through the timer and then given their
interval, so the report reads rows the service produced.
"""

from __future__ import annotations

import datetime as dt
import uuid
from decimal import Decimal
from typing import Any

from sqlalchemy import text

from mycelium_core.db import admin_session, tenant_session
from mycelium_core.services import agent_workers as workers_svc
from mycelium_core.services import memberships, tasks, taxonomy
from mycelium_core.services import time_tracking as tt
from mycelium_core.services.auth import signup
from mycelium_core.services.time_tracking import AgentMode, ReportGroup

_T0 = dt.datetime(2026, 3, 9, 9, 0, tzinfo=dt.UTC)


def _email() -> str:
    return f"{uuid.uuid4().hex[:10]}@example.test"


def _at(minutes: float) -> dt.datetime:
    return _T0 + dt.timedelta(minutes=minutes)


class _Books:
    """One workspace, one person, and clients with one project each."""

    def __init__(self, org: uuid.UUID, user: uuid.UUID) -> None:
        self.org, self.user = org, user

    def person(self, user: uuid.UUID | None = None) -> Any:
        return tenant_session(str(self.org), str(user or self.user), actor_kind="human_api")

    async def client(self, name: str, rate: int, agent_rate: int | None = None) -> uuid.UUID:
        async with self.person() as s:
            c = await taxonomy.create_client(
                s,
                org_id=self.org,
                actor_id=self.user,
                name=name,
                profile=taxonomy.ClientInput(
                    legal_name=name,
                    hourly_rate=Decimal(rate),
                    agent_hourly_rate=None if agent_rate is None else Decimal(agent_rate),
                ),
            )
            return c.id

    async def task(self, client: uuid.UUID, name: str) -> uuid.UUID:
        async with self.person() as s:
            p = await taxonomy.create_project(
                s, org_id=self.org, actor_id=self.user, name=name, client_tag_id=client
            )
            t = await tasks.create_task(
                s, org_id=self.org, actor_id=self.user, title=name, tag_ids=[p.id]
            )
            return t.id

    async def agent(
        self, task: uuid.UUID, start: float, end: float, *, user: uuid.UUID | None = None
    ) -> uuid.UUID:
        """An agent entry over minutes [start, end) after _T0."""
        who = user or self.user
        token = str(uuid.uuid4())
        ctx = tenant_session(
            str(self.org), str(who), actor_kind="mcp_token", actor_subject_id=token
        )
        async with ctx as s:
            w = await workers_svc.open_worker(s, org_id=self.org, actor_id=who)
            e = await tt.start_timer(s, org_id=self.org, actor_id=who, task_id=task, worker_id=w.id)
            await tt.stop_timer(s, org_id=self.org, actor_id=who, worker_id=w.id)
        await self._interval(e.id, start, end)
        return e.id

    async def own(self, task: uuid.UUID, start: float, end: float) -> uuid.UUID:
        async with self.person() as s:
            e = await tt.add_manual_entry(
                s,
                org_id=self.org,
                actor_id=self.user,
                task_id=task,
                started_at=_at(start),
                ended_at=_at(end),
            )
            return e.id

    async def _interval(self, entry: uuid.UUID, start: float, end: float) -> None:
        secs = round((end - start) * 60)
        async with self.person() as s:
            await s.execute(
                text(
                    "UPDATE time_entries SET started_at = :a, ended_at = :b,"
                    " duration_seconds = :d, accumulated_seconds = :d WHERE id = :e"
                ),
                {"a": _at(start), "b": _at(end), "d": secs, "e": entry},
            )

    async def rows(
        self, group_by: ReportGroup, mode: AgentMode = AgentMode.elapsed
    ) -> dict[str | None, tuple[int, Decimal]]:
        async with self.person() as s:
            rows = await tt.report(
                s, org_id=self.org, actor_id=self.user, group_by=group_by, agent_mode=mode
            )
        return {r.key: (r.seconds, r.amount) for r in rows}


async def _books() -> _Books:
    async with admin_session() as s:
        r = await signup(s, email=_email(), password="pw-strong-123", org_name="AGENT-BILL")
    return _Books(r.org_id, r.user_id)


def _total(rows: dict[str | None, tuple[int, Decimal]]) -> tuple[int, Decimal]:
    return (sum(v[0] for v in rows.values()), sum((v[1] for v in rows.values()), Decimal(0)))


async def test_an_hour_two_agents_share_counts_once_and_the_sum_counts_two() -> None:
    b = await _books()
    task = await b.task(await b.client("Acme", 100), "acme")
    await b.agent(task, 0, 60)
    await b.agent(task, 0, 60)

    assert _total(await b.rows(ReportGroup.client)) == (3600, Decimal("100.00"))
    assert _total(await b.rows(ReportGroup.client, AgentMode.sum)) == (7200, Decimal("200.00"))


async def test_the_persons_hour_and_the_agents_hour_are_two() -> None:
    b = await _books()
    task = await b.task(await b.client("Acme", 100), "acme")
    await b.own(task, 0, 60)
    await b.agent(task, 0, 60)
    await b.agent(task, 0, 60)

    assert _total(await b.rows(ReportGroup.client)) == (7200, Decimal("200.00"))


async def test_a_rate_change_in_an_overlap_splits_the_bill() -> None:
    b = await _books()
    task = await b.task(await b.client("Acme", 100), "acme")
    first = await b.agent(task, 0, 60)
    second = await b.agent(task, 30, 90)
    async with b.person() as s:
        await s.execute(
            text("UPDATE time_entries SET rate_snapshot = 200 WHERE id = :e"), {"e": second}
        )

    # Each holds 30 min alone and half of the 30 they share: 45 min each.
    async with b.person() as s:
        by_task = {
            r.task_id: r.total_seconds
            for r in await tt.task_report(s, org_id=b.org, actor_id=b.user)
        }
    assert by_task == {task: 5400}
    # 45 min at 100 plus 45 min at 200.
    assert _total(await b.rows(ReportGroup.client)) == (5400, Decimal("225.00"))
    assert first != second


async def test_every_axis_and_every_day_add_up_to_the_clients_union() -> None:
    b = await _books()
    acme = await b.client("Acme", 90)
    one, two = await b.task(acme, "one"), await b.task(acme, "two")
    # Three uneven overlaps: the 1081 s all three share splits in thirds,
    # so the shares are not whole seconds before they are apportioned.
    await b.agent(one, 0, 47 + 1 / 60)
    await b.agent(two, 13, 61)
    await b.agent(two, 29, 97)
    union = 97 * 60

    by_client = _total(await b.rows(ReportGroup.client))
    assert by_client[0] == union
    assert _total(await b.rows(ReportGroup.project)) == by_client
    assert _total(await b.rows(ReportGroup.task)) == by_client
    async with b.person() as s:
        daily = await tt.daily_report(
            s, org_id=b.org, actor_id=b.user, group_by=ReportGroup.project
        )
        by_task = await tt.task_report(s, org_id=b.org, actor_id=b.user)
    assert (sum(r.seconds for r in daily), sum(r.amount for r in daily)) == by_client
    assert sum(r.total_seconds for r in by_task) == union


async def test_two_peoples_agents_do_not_share_a_union() -> None:
    async with admin_session() as s:
        owner = await signup(s, email=_email(), password="pw-strong-123", org_name="TWO")
        mate_email = _email()
        mate = await signup(s, email=mate_email, password="pw-strong-123", org_name="MATE")
    b = _Books(owner.org_id, owner.user_id)
    async with b.person() as s:
        await memberships.add_member(
            s, org_id=b.org, actor_id=b.user, email=mate_email, role="member"
        )
    task = await b.task(await b.client("Acme", 100), "acme")
    await b.agent(task, 0, 60)
    await b.agent(task, 0, 60, user=mate.user_id)

    assert await b.rows(ReportGroup.user) == {
        str(b.user): (3600, Decimal("100.00")),
        str(mate.user_id): (3600, Decimal("100.00")),
    }


async def test_an_agent_entry_is_billed_at_the_clients_agent_rate() -> None:
    b = await _books()
    with_rate = await b.task(await b.client("Acme", 100, agent_rate=40), "acme")
    without = await b.task(await b.client("Globex", 100), "globex")
    await b.agent(with_rate, 0, 60)
    await b.agent(without, 0, 60)
    await b.own(with_rate, 60, 120)

    rows = await b.rows(ReportGroup.task)
    assert rows[str(with_rate)] == (7200, Decimal("140.00"))
    assert rows[str(without)] == (3600, Decimal("100.00"))


async def test_a_non_billable_agent_entry_never_shrinks_a_billable_ones_share() -> None:
    b = await _books()
    task = await b.task(await b.client("Acme", 100), "acme")
    await b.agent(task, 0, 60)
    unbilled = await b.agent(task, 0, 60)
    async with b.person() as s:
        await s.execute(
            text("UPDATE time_entries SET billable = false WHERE id = :e"), {"e": unbilled}
        )
        rows = await tt.report(s, org_id=b.org, actor_id=b.user, group_by=ReportGroup.client)
    assert [(r.seconds, r.billable_seconds, r.amount) for r in rows] == [
        (7200, 3600, Decimal("100.00"))
    ]
