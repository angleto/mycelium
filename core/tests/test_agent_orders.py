"""Machines, orders to start an agent, and stops (docs/adr/0121, amendment of
2026-12-22), against Postgres.

Each test pins a way the design could fail a person: an agent that starts
others, one instruction worked twice, an agent started long after the person
gave up on it, words read by who should not, a stop lost because its machine
was off.

Who is who, as the server sees them: a person on the web is ``human_api``
with no subject; the orchestrator and the CLI are an ``mcp_token``.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import uuid
from typing import Any

import pytest
from pydantic import ValidationError
from sqlalchemy import text

from mycelium_core.db import admin_session, tenant_session
from mycelium_core.errors import DomainError, ForbiddenError, NotFoundError, UnprocessableError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.agent_order import OrderReason, PermissionMode
from mycelium_core.models.agent_session import SessionReporter
from mycelium_core.operations import agents as ops
from mycelium_core.operations.sessions import SessionOpenIn
from mycelium_core.services import agent_orders as svc
from mycelium_core.services import agent_sessions as sessions_svc
from mycelium_core.services import session_messages as messages_svc
from mycelium_core.services.auth import signup
from mycelium_core.services.memberships import add_member

CC = "claude_code"
WORDS = "Port the footer"


class _Desk:
    """One person, their workspace, and one machine with its credential."""

    def __init__(self, org: uuid.UUID, user: uuid.UUID) -> None:
        self.org = org
        self.user = user
        self.token = str(uuid.uuid4())
        self.machine = uuid.UUID(int=0)

    @property
    def who(self) -> dict[str, uuid.UUID]:
        return {"org_id": self.org, "actor_id": self.user}

    def person(self, user: uuid.UUID | None = None) -> Any:
        return tenant_session(str(self.org), str(user or self.user), actor_kind="human_api")

    def host(self, token: str | None = None) -> Any:
        return tenant_session(
            str(self.org),
            str(self.user),
            actor_kind="mcp_token",
            actor_subject_id=token or self.token,
        )

    async def register(self, token: str | None = None, **changed: Any) -> svc.MachineView:
        offered: dict[str, Any] = {
            "name": "lab",
            "projects": ["website"],
            "seats": 2,
            "services": [
                svc.AgentService(
                    key=CC,
                    name="Claude Code",
                    models=["large"],
                    modes=[PermissionMode.READ_ONLY, PermissionMode.EDIT],
                )
            ],
            **changed,
        }
        async with self.host(token) as s:
            return await svc.register(s, **self.who, **offered)

    def wanted(self, **changed: Any) -> svc.Wanted:
        return svc.Wanted(
            **{
                "machine_id": self.machine,
                "project": "website",
                "service": CC,
                "mode": PermissionMode.EDIT,
                "instruction": WORDS,
                **changed,
            }
        )

    async def order(self, **changed: Any) -> svc.OrderView:
        async with self.person() as s:
            return await svc.write(s, **self.who, wanted=self.wanted(**changed))

    async def poll(
        self, free_seats: int = 1
    ) -> tuple[list[svc.PendingStop], svc.ClaimedOrder | None]:
        async with self.host() as s:
            return await svc.poll(s, **self.who, machine_id=self.machine, free_seats=free_seats)

    async def report(self, order: uuid.UUID, outcome: Any, **more: Any) -> svc.OrderView:
        async with self.host() as s:
            return await svc.report(s, **self.who, order_id=order, outcome=outcome, **more)

    async def status(self, order: uuid.UUID) -> svc.OrderView:
        async with self.person() as s:
            (found,) = [o for o in await svc.orders(s, **self.who) if o.id == order]
            return found

    async def session(self, **changed: Any) -> uuid.UUID:
        """One the machine drives, unless ``changed`` says otherwise."""
        opened: dict[str, Any] = {
            "agent": CC,
            "host_ref": uuid.uuid4().hex,
            "project": "website",
            "machine": "lab",
            "reported_by": SessionReporter.ORCHESTRATOR,
            **changed,
        }
        async with self.host() as s:
            row, _ = await sessions_svc.open_session(s, **self.who, **opened)
            found: uuid.UUID = row.id
            return found

    async def outcome(self, message: uuid.UUID) -> None:
        async with self.host() as s:
            await messages_svc.record_outcome(s, **self.who, message_id=message, delivered=True)

    async def stop(self, machine: uuid.UUID | None) -> svc.Stopped:
        async with self.person() as s:
            return await svc.stop(s, **self.who, machine_id=machine)

    async def stops(self) -> dict[uuid.UUID, messages_svc.Status | None]:
        async with self.person() as s:
            return {v.session_id: v.status for v in await svc.stops(s, **self.who)}

    async def sql(self, statement: str, **values: Any) -> Any:
        async with tenant_session(str(self.org), str(self.user)) as s:
            return await s.execute(text(statement), values)

    async def age(self, table: str, column: str, row: uuid.UUID, by: dt.timedelta) -> None:
        await self.sql(
            f"UPDATE {table} SET {column} = {column} - CAST(:by AS interval) WHERE id = :i",  # noqa: S608 (names written in this file)
            by=by,
            i=row,
        )


async def _user(name: str) -> tuple[uuid.UUID, uuid.UUID, str]:
    email = f"{uuid.uuid4().hex[:10]}@example.test"
    async with admin_session() as s:
        r = await signup(s, email=email, password="pw-strong-123", org_name=name)
    return r.org_id, r.user_id, email


async def _desk() -> _Desk:
    org, user, _ = await _user("ORD")
    d = _Desk(org, user)
    d.machine = (await d.register()).id
    return d


async def _colleague(d: _Desk) -> uuid.UUID:
    _, other, email = await _user("Other")
    async with tenant_session(str(d.org), str(d.user)) as s:
        await add_member(s, org_id=d.org, actor_id=d.user, email=email, role="member")
    return other


# --- who may order -----------------------------------------------------------


@pytest.mark.parametrize(
    ("kind", "subject"),
    [
        ("human_api", True),  # an agent token over REST, the CLI's included
        ("mcp_token", True),
        ("agent_run", True),
        ("issuer_api_key", True),
        ("human_telegram", False),  # a person's words turned into calls by a model
        ("system", False),
    ],
)
async def test_only_a_person_orders_withdraws_stops_and_reads(kind: str, subject: bool) -> None:
    d = await _desk()
    made = await d.order()
    calls = [
        lambda s: svc.write(s, **d.who, wanted=d.wanted()),
        lambda s: svc.withdraw(s, **d.who, order_id=made.id),
        lambda s: svc.stop(s, **d.who, machine_id=d.machine),
        lambda s: svc.stop(s, **d.who, machine_id=None),
        lambda s: svc.forget(s, **d.who, machine_id=d.machine),
        lambda s: svc.instruction(s, **d.who, order_id=made.id),
    ]
    for call in calls:
        with pytest.raises(ForbiddenError) as refused:
            async with tenant_session(
                str(d.org),
                str(d.user),
                actor_kind=kind,
                actor_subject_id=str(uuid.uuid4()) if subject else None,
            ) as s:
                await call(s)
        assert refused.value.code is MessageCode.AGENT_PERSON_ONLY
    async with d.person() as s:
        assert [o.id for o in await svc.orders(s, **d.who)] == [made.id]


async def test_nobody_orders_or_stops_another_persons_machine() -> None:
    d = await _desk()
    other = await _colleague(d)
    who = {"org_id": d.org, "actor_id": other}
    made = await d.order()
    for call in (
        lambda s: svc.write(s, **who, wanted=d.wanted()),
        lambda s: svc.stop(s, **who, machine_id=d.machine),
        lambda s: svc.forget(s, **who, machine_id=d.machine),
        lambda s: svc.withdraw(s, **who, order_id=made.id),
    ):
        with pytest.raises(NotFoundError):
            async with d.person(other) as s:
                await call(s)
    mine = await d.session()
    async with d.person(other) as s:
        assert (await svc.stop(s, **who, machine_id=None)).sessions == []
    assert await d.stops() == {}
    assert mine


# --- what may be ordered -----------------------------------------------------


@pytest.mark.parametrize(
    ("changed", "code"),
    [
        ({"project": "payroll"}, MessageCode.AGENT_ORDER_PROJECT),
        ({"service": "other"}, MessageCode.AGENT_ORDER_SERVICE),
        ({"model": "small"}, MessageCode.AGENT_ORDER_MODEL),
        ({"mode": PermissionMode.NEVER_ASK}, MessageCode.AGENT_ORDER_MODE),
        # Tighter than the loosest it offers, and still not one its driver
        # can honour: refused rather than started as something else.
        ({"mode": PermissionMode.ASK}, MessageCode.AGENT_ORDER_MODE),
        ({"instruction": "  "}, MessageCode.AGENT_ORDER_EMPTY),
        ({"instruction": "x" * 8001}, MessageCode.AGENT_ORDER_TOO_LONG),
        ({"task_id": uuid.uuid4()}, MessageCode.TASK_NOT_FOUND),
    ],
)
async def test_what_a_machine_does_not_offer_is_refused(
    changed: dict[str, Any], code: MessageCode
) -> None:
    d = await _desk()
    with pytest.raises(DomainError) as refused:
        await d.order(**changed)
    assert refused.value.code is code


async def test_a_machine_that_is_not_heard_takes_no_order_until_it_is_back() -> None:
    d = await _desk()
    await d.age("agent_machines", "heard_at", d.machine, svc.NOT_HEARD_AFTER)
    with pytest.raises(UnprocessableError) as refused:
        await d.order()
    assert refused.value.code is MessageCode.AGENT_MACHINE_NOT_HEARD
    await d.poll()
    assert (await d.order()).status is svc.OrderStatus.QUEUED


async def test_what_a_machine_no_longer_offers_is_no_longer_ordered() -> None:
    d = await _desk()
    assert (await d.register(projects=["payroll"])).id == d.machine
    with pytest.raises(UnprocessableError):
        await d.order()
    assert (await d.order(project="payroll")).project == "payroll"


async def test_a_machine_changes_version_when_its_offer_does_and_not_when_heard() -> None:
    """A proposal is confirmed against the machine it was shown with: one
    heard every five seconds would never be confirmed."""
    d = await _desk()

    async def version() -> int:
        found: int = (
            await d.sql("SELECT version FROM agent_machines WHERE id = :i", i=d.machine)
        ).scalar_one()
        return found

    await d.register()
    await d.poll()
    assert await version() == 1
    await d.register(seats=3)
    assert await version() == 2


async def test_another_credential_does_not_take_a_machine_over() -> None:
    """Any agent can hold a token of its person. One that could register the
    machine again would be handed the next instruction."""
    d = await _desk()
    made = await d.order()
    thief = str(uuid.uuid4())
    assert (await d.register(token=thief)).id != d.machine
    for call in (
        lambda s: svc.poll(s, **d.who, machine_id=d.machine, free_seats=1),
        lambda s: svc.report(
            s, **d.who, order_id=made.id, outcome="failed", reason=OrderReason.SERVICE_FAILED
        ),
    ):
        with pytest.raises(NotFoundError):
            async with d.host(thief) as s:
                await call(s)
    assert (await d.poll())[1] is not None


# --- no folder reaches the hub -----------------------------------------------

_FOLDERS = [
    "/home/ada/site",
    "~/site",
    "./site",
    "..",
    "C:\\site",
    "C:/site",
    "C:site",
    "$HOME",
    "%USERPROFILE%",
    "file:///home/ada/site",
    "x/home/ada",
    "a\nb",
    " a",
    "",
]


@pytest.mark.parametrize("field", ["machine", "project", "service", "model"])
@pytest.mark.parametrize("folder", _FOLDERS)
def test_what_is_registered_is_named_and_not_a_folder(field: str, folder: str) -> None:
    """Observed failing on 1908fcd3 for the machine and the service, which
    took any text, and for a model such as ``file:///home/ada/site``."""

    def offer(**named: str) -> ops.MachineRegisterIn:
        return ops.MachineRegisterIn.model_validate(
            {
                "name": named.get("machine", "lab-2.local"),
                "projects": [named.get("project", "web site")],
                "seats": 1,
                "services": [
                    {
                        "key": CC,
                        "name": named.get("service", "Claude Code"),
                        "models": [named.get("model", "maker/large-4.1:free")],
                        "modes": ["edit"],
                    }
                ],
            }
        )

    assert offer().projects == ["web site"]
    assert offer(project=".github").projects == [".github"]
    with pytest.raises(ValidationError):
        offer(**{field: folder})


async def test_an_orchestrator_says_why_it_could_not_stop_without_words() -> None:
    """A program's words name folders, and ``agents.stops`` is read over MCP.
    Observed failing on 1908fcd3, which stored them and handed them on."""
    d = await _desk()
    sid = await d.session()
    await d.stop(d.machine)
    (stop,), _ = await d.poll()

    async def said(failure: str) -> None:
        async with d.host() as s:
            await messages_svc.record_outcome(
                s, **d.who, message_id=stop.message_id, delivered=False, failure=failure
            )

    with pytest.raises(UnprocessableError) as refused:
        await said("fatal: '/home/ada/site' busy")
    assert refused.value.code is MessageCode.SESSION_MESSAGE_FAILURE_WORDS
    # Refused is not recorded: the stop is still owed.
    assert (await d.stops())[sid] == "claimed"
    await said("still_running")
    async with d.person() as s:
        (seen,) = await svc.stops(s, **d.who)
    assert (seen.status, seen.failure) == ("failed", "still_running")


async def test_what_a_relay_said_stays_with_the_sessions_messages() -> None:
    d = await _desk()
    sid = await d.session(reported_by=SessionReporter.HOOKS, accepts_messages=True)
    await d.stop(d.machine)
    async with d.host() as s:
        asked = await messages_svc.claim(
            s, **d.who, session_id=sid, kinds=frozenset(messages_svc.MessageKind)
        )
        assert asked is not None
        await messages_svc.record_outcome(
            s, **d.who, message_id=asked.id, delivered=False, failure="/run/ada.sock: EPIPE"
        )
    async with d.person() as s:
        (seen,) = await svc.stops(s, **d.who)
    assert (seen.status, seen.failure) == ("failed", None)


def test_a_report_has_no_field_for_words() -> None:
    """What a program says when it fails names folders."""
    text_fields = [
        n
        for n, f in ops.OrderReportIn.model_fields.items()
        if f.annotation is str or "str" in str(f.annotation).replace("StrEnum", "")
    ]
    assert text_fields == []


def test_the_modes_are_declared_from_the_tightest_to_the_loosest() -> None:
    assert [m.value for m in PermissionMode] == ["read_only", "ask", "edit", "never_ask"]


# --- at most once ------------------------------------------------------------


async def test_two_claims_at_once_give_one_order_once() -> None:
    """The second begins while the first has not committed. Started together
    with ``gather`` they did not overlap, and the test passed with no lock at
    all; so written, it was observed failing without the two locks and the
    write of ``heard_at``, each of which is enough to keep them apart."""
    d = await _desk()
    made = await d.order()
    async with d.host() as s:
        _, first = await svc.poll(s, **d.who, machine_id=d.machine, free_seats=1)
        second = asyncio.create_task(d.poll())
        await asyncio.wait({second}, timeout=1)
    assert first is not None and (first.id, first.instruction) == (made.id, WORDS)
    assert (await second)[1] is None


async def test_an_order_withdrawn_while_it_is_being_taken_does_not_start() -> None:
    """The claim waits for the withdrawal and then sees it. Observed failing
    with the order's lock left out of ``poll``: the page said withdrawn and
    the machine was handed the order."""
    d = await _desk()
    made = await d.order()
    async with d.person() as s:
        assert (await svc.withdraw(s, **d.who, order_id=made.id)).status == "withdrawn"
        claim = asyncio.create_task(d.poll())
        done, _ = await asyncio.wait({claim}, timeout=1)
        assert not done, "the claim did not wait"
    assert (await claim)[1] is None
    assert (await d.status(made.id)).status is svc.OrderStatus.WITHDRAWN


async def test_orders_are_taken_oldest_first_and_only_with_a_free_seat() -> None:
    d = await _desk()
    first, second = await d.order(), await d.order()
    assert (await d.poll(free_seats=0))[1] is None
    got = [(await d.poll())[1] for _ in range(3)]
    assert [o.id if o else None for o in got] == [first.id, second.id, None]


async def test_an_expired_order_is_not_taken() -> None:
    d = await _desk()
    made = await d.order()
    await d.age("agent_orders", "state_since", made.id, svc.EXPIRES_AFTER)
    assert (await d.status(made.id)).status is svc.OrderStatus.EXPIRED
    assert (await d.poll())[1] is None


async def test_a_withdrawn_order_is_not_taken() -> None:
    d = await _desk()
    made = await d.order()
    async with d.person() as s:
        await svc.withdraw(s, **d.who, order_id=made.id)
    assert (await d.poll())[1] is None
    assert (await d.status(made.id)).status is svc.OrderStatus.WITHDRAWN


async def test_an_order_taken_and_never_reported_is_uncertain_and_not_started_again() -> None:
    d = await _desk()
    made = await d.order()
    assert (await d.poll())[1] is not None
    await d.age("agent_orders", "state_since", made.id, svc.UNCERTAIN_AFTER)
    assert (await d.status(made.id)).status is svc.OrderStatus.UNCERTAIN
    assert (await d.poll())[1] is None
    # The machine was cut off, not dead: what it says later is the truth.
    late = await d.report(made.id, "started", session_id=await d.session())
    assert late.status is svc.OrderStatus.STARTED


async def test_the_first_report_counts() -> None:
    d = await _desk()
    made = await d.order()
    with pytest.raises(UnprocessableError) as early:
        await d.report(made.id, "failed", reason=OrderReason.SERVICE_FAILED)
    assert early.value.code is MessageCode.AGENT_ORDER_NOT_TAKEN
    await d.poll()
    await d.report(made.id, "refused", reason=OrderReason.FOLDER_IN_USE)
    again = await d.report(made.id, "started", session_id=await d.session())
    assert (again.status, again.reason) == (svc.OrderStatus.REFUSED, OrderReason.FOLDER_IN_USE)
    assert again.session_id is None


async def test_a_report_that_does_not_hold_together_is_refused() -> None:
    d = await _desk()
    made = await d.order()
    await d.poll()
    terminal = await d.session(reported_by=SessionReporter.HOOKS)
    other_service = await d.session(agent="other")
    for outcome, more in (
        ("started", {}),
        ("started", {"session_id": uuid.uuid4()}),
        ("started", {"session_id": terminal}),
        ("started", {"session_id": other_service}),
        ("failed", {}),
        ("failed", {"reason": OrderReason.NO_FREE_SEAT}),
        ("refused", {"reason": OrderReason.WORKTREE_FAILED}),
    ):
        with pytest.raises(UnprocessableError) as refused:
            await d.report(made.id, outcome, **more)
        assert refused.value.code is MessageCode.AGENT_ORDER_REPORT_INVALID, (outcome, more)
    assert (await d.status(made.id)).status is svc.OrderStatus.CLAIMED


# --- who reads the instruction -----------------------------------------------


async def test_the_instruction_is_read_by_its_author_alone() -> None:
    d = await _desk()
    other = await _colleague(d)
    made = await d.order()
    async with d.person() as s:
        assert await svc.instruction(s, **d.who, order_id=made.id) == WORDS
    who = {"org_id": d.org, "actor_id": other}
    async with d.person(other) as s:
        (seen,) = await svc.orders(s, **who)
        assert (seen.id, seen.mine) == (made.id, False)
        assert WORDS not in repr(seen)
    with pytest.raises(NotFoundError):
        async with d.person(other) as s:
            await svc.instruction(s, **who, order_id=made.id)
    logged = await d.sql(
        "SELECT count(*) FROM activity_log WHERE diff::text LIKE :w", w=f"%{WORDS}%"
    )
    assert logged.scalar_one() == 0


async def test_another_workspace_sees_neither_machine_nor_order() -> None:
    d, away = await _desk(), await _desk()
    made = await d.order()
    async with away.person() as s:
        for table, row in (("agent_orders", made.id), ("agent_machines", d.machine)):
            found = await s.execute(
                text(f"SELECT 1 FROM {table} WHERE id = :i"),  # noqa: S608 (the two names above)
                {"i": row},
            )
            assert found.first() is None, table
        assert [m.id for m in await svc.machines(s, **away.who)] == [away.machine]


# --- stopping ----------------------------------------------------------------


async def test_a_stop_of_a_machine_says_what_became_of_each_session() -> None:
    d = await _desk()
    driven, own, deaf = (
        await d.session(),
        await d.session(reported_by=SessionReporter.HOOKS, accepts_messages=True),
        await d.session(reported_by=SessionReporter.HOOKS),
    )
    elsewhere = await d.session(machine="laptop")
    done = await d.stop(d.machine)
    asked = {v.session_id: v.status for v in done.sessions}
    assert asked == {
        driven: "queued",
        own: "queued",
        deaf: None,
    }
    assert {v.session_id for v in (await d.stop(None)).sessions} == {*asked, elsewhere}
    # Asked twice, written once.
    assert len(await d.stops()) == 3
    (stop,), _ = await d.poll()
    assert stop.session_id == driven
    await d.outcome(stop.message_id)
    assert (await d.stops())[driven] == "delivered"


async def test_a_stop_is_handed_out_until_its_outcome_and_before_any_order() -> None:
    d = await _desk()
    await d.session()
    await d.stop(d.machine)
    made = await d.order()
    first, no_order = await d.poll()
    again, still_none = await d.poll()
    assert [s.message_id for s in first] == [s.message_id for s in again] != []
    assert no_order is None and still_none is None
    await d.outcome(first[0].message_id)
    stops, order = await d.poll()
    assert stops == [] and order is not None and order.id == made.id


async def test_a_stop_for_a_machine_that_is_off_survives_the_idle_sweep() -> None:
    """The sweep closes the row of a session it has not heard for days. The
    agent of a driven one may be alive, and its machine still owes the stop.

    Observed failing with ``keep_stops_of_driven`` left out: the stop became
    ``not_delivered`` and was never handed out."""
    d = await _desk()
    driven = await d.session()
    own = await d.session(reported_by=SessionReporter.HOOKS, accepts_messages=True)
    await d.age("agent_machines", "heard_at", d.machine, dt.timedelta(days=9))
    await d.stop(d.machine)
    for sid in (driven, own):
        await d.age("agent_sessions", "last_seen_at", sid, dt.timedelta(days=9))
    async with tenant_session(str(d.org), str(d.user), actor_kind="system") as s:
        closed = await sessions_svc.close_idle(s, idle_for=dt.timedelta(days=8))
        assert set(closed) == {driven, own}
        far = dt.datetime.now(dt.UTC) + dt.timedelta(days=60)
        await messages_svc.purge_closed(s, now=far)
    assert (await d.stops())[driven] == "queued"
    (stop,), _ = await d.poll()
    assert stop.session_id == driven
    await d.outcome(stop.message_id)
    assert (await d.stops())[driven] == "delivered"


@pytest.mark.parametrize("handed_out", [False, True])
async def test_a_stop_does_not_follow_a_session_the_person_takes_to_a_terminal(
    handed_out: bool,
) -> None:
    """A stop handed out and not answered, its reply lost, is given up as one
    still queued is. Observed failing on 1908fcd3 both ways: the late outcome
    closed the terminal, a new stop was answered with the old one and never
    reached it, and a stop its relay had taken followed the session back to
    the orchestrator."""
    d = await _desk()
    ref = uuid.uuid4().hex
    sid = await d.session(host_ref=ref)
    await d.stop(d.machine)
    late = (await d.poll())[0] if handed_out else []
    await d.session(host_ref=ref, reported_by=SessionReporter.HOOKS, accepts_messages=True)
    assert (await d.stops())[sid] == "not_delivered"
    for stop in late:
        await d.outcome(stop.message_id)
    is_open = "SELECT closed_at IS NULL FROM agent_sessions WHERE id = :i"
    assert (await d.sql(is_open, i=sid)).scalar_one()

    await d.stop(d.machine)
    async with d.host() as s:
        asked = await messages_svc.claim(
            s, **d.who, session_id=sid, kinds=frozenset(messages_svc.MessageKind)
        )
    assert asked is not None, "the terminal's relay is not given the new stop"

    await d.session(host_ref=ref)
    assert (await d.poll())[0] == []


async def test_an_outcome_and_a_reopening_do_not_wait_for_each_other(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The wait widens a window of milliseconds. Observed failing on 93c94ad8
    with ``DeadlockDetectedError``: the outcome held the message and wanted
    the session, the reopening the reverse."""
    d = await _desk()
    ref = uuid.uuid4().hex
    sid = await d.session(host_ref=ref)
    await d.stop(d.machine)
    (stop,), _ = await d.poll()
    closing = asyncio.Event()
    close = sessions_svc.close_on_request

    async def slow(*args: Any, **kwargs: Any) -> list[uuid.UUID]:
        closing.set()
        await asyncio.sleep(0.6)
        return await close(*args, **kwargs)

    monkeypatch.setattr(sessions_svc, "close_on_request", slow)

    async def reopen() -> uuid.UUID:
        await closing.wait()
        return await d.session(host_ref=ref, reported_by=SessionReporter.HOOKS)

    _, reopened = await asyncio.gather(d.outcome(stop.message_id), reopen())
    assert reopened == sid
    assert (await d.stops())[sid] == "delivered"


def test_an_orchestrator_opens_a_session_on_a_name_and_not_a_folder() -> None:
    opened = {"agent": CC, "host_ref": "x", "machine": "lab"}
    driven = {**opened, "reported_by": "orchestrator"}
    assert SessionOpenIn.model_validate({**driven, "project": ".github"}).project == ".github"
    for field in ("project", "machine"):
        with pytest.raises(ValidationError):
            SessionOpenIn.model_validate({**driven, field: "/home/ada/site"})


async def test_a_stop_handed_out_survives_the_sweep_too() -> None:
    """Observed failing on 1908fcd3: only one still queued was kept."""
    d = await _desk()
    sid = await d.session()
    await d.stop(d.machine)
    await d.poll()
    await _idle(d, sid)
    async with tenant_session(str(d.org), str(d.user), actor_kind="system") as s:
        await messages_svc.purge_closed(s, now=dt.datetime.now(dt.UTC) + dt.timedelta(days=60))
    assert [p.session_id for p in (await d.poll())[0]] == [sid]


async def test_a_session_the_sweep_closed_is_stopped_until_it_is_known_to_have_ended() -> None:
    """Its machine was silent for days; its agent may be alive. A terminal
    closed the same way has nothing left to carry the stop out."""
    d = await _desk()
    driven = await d.session()
    own = await d.session(reported_by=SessionReporter.HOOKS, accepts_messages=True)
    await _idle(d, driven, own)
    for _ in range(2):
        assert [v.session_id for v in (await d.stop(d.machine)).sessions] == [driven]
    (stop,), _ = await d.poll()
    await d.outcome(stop.message_id)
    assert (await d.stop(None)).sessions == []


async def _idle(d: _Desk, *sessions: uuid.UUID) -> None:
    for sid in sessions:
        await d.age("agent_sessions", "last_seen_at", sid, dt.timedelta(days=9))
    async with tenant_session(str(d.org), str(d.user), actor_kind="system") as s:
        closed = await sessions_svc.close_idle(s, idle_for=dt.timedelta(days=8))
    assert set(closed) == set(sessions)


@pytest.mark.parametrize("by", ["withdraw", "machine", "all"])
async def test_an_order_taken_back_while_it_starts_is_stopped_when_it_is_there(by: str) -> None:
    d = await _desk()
    made, waiting = await d.order(), await d.order()
    await d.poll()
    if by == "withdraw":
        async with d.person() as s:
            assert (await svc.withdraw(s, **d.who, order_id=made.id)).stop_asked
    else:
        done = await d.stop(d.machine if by == "machine" else None)
        assert (done.stopping, done.withdrawn) == ([made.id], [waiting.id])
    sid = await d.session()
    await d.report(made.id, "started", session_id=sid)
    (stop,), order = await d.poll()
    assert (stop.session_id, order) == (sid, None)


async def test_a_started_order_is_stopped_from_its_session() -> None:
    d = await _desk()
    made = await d.order()
    await d.poll()
    await d.report(made.id, "started", session_id=await d.session())
    with pytest.raises(UnprocessableError) as refused:
        async with d.person() as s:
            await svc.withdraw(s, **d.who, order_id=made.id)
    assert refused.value.code is MessageCode.AGENT_ORDER_OVER


# --- keeping and deleting ----------------------------------------------------


async def test_an_order_is_deleted_with_the_messages_of_its_session() -> None:
    d = await _desk()
    ran, open_, never = await d.order(), await d.order(), await d.order()
    ended, live = await d.session(), await d.session()
    for order, sid in ((ran, ended), (open_, live)):
        await d.poll()
        await d.report(order.id, "started", session_id=sid)
    await d.sql(
        "UPDATE agent_sessions SET closed_at = now(), closed_reason = 'ended' WHERE id = :i",
        i=ended,
    )

    async def left(after: dt.timedelta) -> set[uuid.UUID]:
        async with tenant_session(str(d.org), str(d.user), actor_kind="system") as s:
            await svc.purge(s, now=dt.datetime.now(dt.UTC) + after)
        async with d.person() as s:
            return {o.id for o in await svc.orders(s, **d.who)}

    assert await left(dt.timedelta(days=29)) == {ran.id, open_.id, never.id}
    assert await left(dt.timedelta(days=31)) == {open_.id}


async def test_a_machine_is_forgotten_once_it_is_silent() -> None:
    d = await _desk()
    await d.order()
    with pytest.raises(UnprocessableError) as refused:
        async with d.person() as s:
            await svc.forget(s, **d.who, machine_id=d.machine)
    assert refused.value.code is MessageCode.AGENT_MACHINE_STILL_HEARD
    await d.age("agent_machines", "heard_at", d.machine, svc.NOT_HEARD_AFTER)
    async with d.person() as s:
        await svc.forget(s, **d.who, machine_id=d.machine)
        assert await svc.machines(s, **d.who) == []
        assert await svc.orders(s, **d.who) == []
