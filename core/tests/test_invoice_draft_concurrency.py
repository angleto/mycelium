"""Every write to a draft invoice is versioned and serialised (task 9ccc15e8).

The invoice is the aggregate: its header, its lines and their
AltriDatiGestionali are one document, and the version on the invoice row
is the optimistic token for all of it. Each write presents the version it
was composed against, takes the row FOR UPDATE, re-checks that the
document is still a draft under that lock, and moves the version.

Observed against 7678ad7c, the code before the fix, with a temporary probe:

- a line write did not move the version (1 after add_line, expected 2):
  ``test_every_draft_write_moves_the_version`` fails there on its assertion;
- with transmit held at its pre-dispatch checkpoint, a concurrent add_line
  read the draft unlocked, queued on the foreign-key lock and completed
  after the commit: the invoice ended transmitted with 2 lines in the
  database and 1 in the frozen XML, total 123.22 against 122.00 in the XML.
  ``test_a_line_write_racing_transmit_cannot_reach_the_sent_document``
  fails there on its line-count assertion;
- four concurrent add_line calls: one ended in IntegrityError on
  uq_invoice_lines, a 500 to its caller.
  ``test_concurrent_writes_at_one_version_one_wins_the_rest_conflict``
  fails there because the error is not a ConflictError.

``test_a_stale_version_is_refused_and_changes_nothing`` cannot be observed
failing on its assertion against 7678ad7c: the parameter it exercises did
not exist, so it fails there with a TypeError. That is the defect (there
was no way to say which version a write was for), not a check of the guard.

The transmit interleaving uses the schema of test_task_lease_interleavings:
the first transaction is held at a known point until pg_stat_activity
shows the second one waiting on a lock it holds.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core.db import admin_session, tenant_session
from mycelium_core.errors import ConflictError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.invoice import Invoice, InvoiceLine, InvoiceState
from mycelium_core.services import invoice as inv
from mycelium_core.services.auth import signup
from mycelium_core.services.invoice import AltriDatiBlock
from mycelium_core.services.taxonomy import ClientInput, create_client


async def _org() -> tuple[uuid.UUID, uuid.UUID]:
    async with admin_session() as s:
        r = await signup(
            s,
            email=f"{uuid.uuid4().hex[:10]}@example.test",
            password="pw-strong-123",
            org_name="OCC",
        )
    return r.org_id, r.user_id


async def _draft(org: uuid.UUID, user: uuid.UUID) -> tuple[uuid.UUID, uuid.UUID]:
    """A draft with one line (100 at the default rate). Returns its id and
    the line's id."""
    async with tenant_session(str(org), str(user)) as s:
        await inv.create_issuer_profile(
            s,
            org_id=org,
            actor_id=user,
            label="Principale",
            legal_name="Acme Srl",
            vat_number="01234567890",
            address="Via Roma 1",
            postal_code="00100",
            city="Roma",
            is_default=True,
        )
        client = await create_client(
            s,
            org_id=org,
            actor_id=user,
            name="Client SpA",
            profile=ClientInput(
                legal_name="Client SpA",
                country_code="IT",
                vat_number="09876543210",
                sdi_code="ABCDEFG",
                address="Via Milano 2",
                postal_code="20100",
                city="Milano",
                province="MI",
            ),
        )
        d = await inv.create_draft(s, org_id=org, actor_id=user, client_tag_id=client.id, year=2026)
        ln = await inv.add_line(
            s,
            org_id=org,
            actor_id=user,
            invoice_id=d.id,
            expected_version=d.version,
            description="first",
            unit_price=Decimal(100),
        )
        return d.id, ln.id


async def _read(
    org: uuid.UUID, user: uuid.UUID, iid: uuid.UUID
) -> tuple[Invoice, list[InvoiceLine]]:
    async with tenant_session(str(org), str(user)) as s:
        row = await inv.get_invoice(
            s, org_id=org, actor_id=user, invoice_id=iid, include_deleted=True
        )
        lines = await inv.list_lines(s, org_id=org, actor_id=user, invoice_id=iid)
        return row, lines


# One entry per draft write. Each takes (session, org, user, invoice id,
# line id, expected version) and performs that write.
Write = Callable[[AsyncSession, uuid.UUID, uuid.UUID, uuid.UUID, uuid.UUID, int], Awaitable[Any]]


async def _update_draft(s, org, user, iid, _lid, v):  # type: ignore[no-untyped-def]
    return await inv.update_draft(
        s, org_id=org, actor_id=user, invoice_id=iid, expected_version=v, values={"notes": "n"}
    )


async def _add_line(s, org, user, iid, _lid, v):  # type: ignore[no-untyped-def]
    return await inv.add_line(
        s,
        org_id=org,
        actor_id=user,
        invoice_id=iid,
        expected_version=v,
        description="added",
        unit_price=Decimal(10),
    )


async def _update_line(s, org, user, iid, lid, v):  # type: ignore[no-untyped-def]
    return await inv.update_line(
        s,
        org_id=org,
        actor_id=user,
        invoice_id=iid,
        line_id=lid,
        expected_version=v,
        description="edited",
        unit_price=Decimal(90),
        quantity=Decimal(1),
    )


async def _delete_line(s, org, user, iid, lid, v):  # type: ignore[no-untyped-def]
    return await inv.delete_line(
        s, org_id=org, actor_id=user, invoice_id=iid, line_id=lid, expected_version=v
    )


async def _replace_altri_dati(s, org, user, iid, lid, v):  # type: ignore[no-untyped-def]
    return await inv.replace_line_altri_dati(
        s,
        org_id=org,
        actor_id=user,
        invoice_id=iid,
        line_id=lid,
        expected_version=v,
        blocks=[AltriDatiBlock(tipo_dato="NB3")],
    )


async def _delete_draft(s, org, user, iid, _lid, v):  # type: ignore[no-untyped-def]
    return await inv.delete_draft(s, org_id=org, actor_id=user, invoice_id=iid, expected_version=v)


EDITS: dict[str, Write] = {
    "update_draft": _update_draft,
    "add_line": _add_line,
    "update_line": _update_line,
    "delete_line": _delete_line,
    "replace_line_altri_dati": _replace_altri_dati,
}
ALL_WRITES: dict[str, Write] = {**EDITS, "delete_draft": _delete_draft}


@pytest.mark.parametrize("name", sorted(EDITS))
async def test_every_draft_write_moves_the_version(name: str) -> None:
    org, user = await _org()
    iid, lid = await _draft(org, user)
    before, _ = await _read(org, user, iid)
    async with tenant_session(str(org), str(user)) as s:
        await EDITS[name](s, org, user, iid, lid, before.version)
    after, _ = await _read(org, user, iid)
    assert after.version == before.version + 1, name


@pytest.mark.parametrize("name", sorted(ALL_WRITES))
async def test_a_stale_version_is_refused_and_changes_nothing(name: str) -> None:
    """Somebody else wrote since this caller read: the write is refused
    with the current version, and the document is exactly as it was."""
    org, user = await _org()
    iid, lid = await _draft(org, user)
    read, _ = await _read(org, user, iid)
    # Another writer moves the invoice on.
    async with tenant_session(str(org), str(user)) as s:
        await _update_draft(s, org, user, iid, lid, read.version)
    before, lines_before = await _read(org, user, iid)

    with pytest.raises(ConflictError) as caught:
        async with tenant_session(str(org), str(user)) as s:
            await ALL_WRITES[name](s, org, user, iid, lid, read.version)
    assert caught.value.code == MessageCode.CONFLICT_STALE_VERSION
    assert caught.value.params.get("current_version") == before.version

    after, lines_after = await _read(org, user, iid)
    assert after.version == before.version
    assert after.total == before.total
    assert [(ln.id, ln.description, ln.unit_price) for ln in lines_after] == [
        (ln.id, ln.description, ln.unit_price) for ln in lines_before
    ]


async def test_a_write_to_a_sent_invoice_says_it_is_not_a_draft_whatever_the_version() -> None:
    """Both refusals hold for a write carrying a pre-transmit version to a
    transmitted invoice; "no longer a draft" is the truer one and wins."""
    org, user = await _org()
    iid, lid = await _draft(org, user)
    read, _ = await _read(org, user, iid)
    async with tenant_session(str(org), str(user)) as s:
        await inv.transmit(
            s,
            org_id=org,
            actor_id=user,
            invoice_id=iid,
            expected_version=(
                await inv.get_invoice(
                    s, org_id=org, actor_id=user, invoice_id=iid, include_deleted=True
                )
            ).version,
        )
    with pytest.raises(ConflictError) as caught:
        async with tenant_session(str(org), str(user)) as s:
            await _add_line(s, org, user, iid, lid, read.version)
    assert caught.value.code == MessageCode.INVOICE_NOT_DRAFT


async def _pid(s: AsyncSession) -> int:
    return int((await s.execute(text("SELECT pg_backend_pid()"))).scalar_one())


async def _until_waiting_on(blocker: int, pending: asyncio.Task[Any]) -> None:
    """Return once a statement is waiting on a lock ``blocker`` holds.
    Naming the blocker keeps another test on the same database from
    satisfying the probe. A second write that finishes without ever
    waiting fails the test: the interleaving it exists for did not happen."""
    for _ in range(250):
        async with admin_session() as a:
            n = (
                await a.execute(
                    text(
                        "SELECT count(*) FROM pg_stat_activity "
                        "WHERE wait_event_type = 'Lock' "
                        "AND :blocker = ANY(pg_blocking_pids(pid))"
                    ),
                    {"blocker": blocker},
                )
            ).scalar_one()
        if n:
            return
        if pending.done():
            pytest.fail(f"the concurrent write finished without waiting: {pending.result()!r}")
        await asyncio.sleep(0.02)
    pytest.fail("the concurrent write never waited on transmit's lock")


async def test_a_line_write_racing_transmit_cannot_reach_the_sent_document(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Transmit holds the row from its first read to its pre-dispatch
    commit, and builds the XML from the lines in between. A line write
    arriving in that window must wait for the commit and then be refused:
    the database and the frozen XML describe one document."""
    org, user = await _org()
    iid, lid = await _draft(org, user)
    read, _ = await _read(org, user, iid)
    real_checkpoint = inv.tenant_checkpoint
    late: dict[str, asyncio.Task[Any]] = {}

    async def write_late() -> Any:
        try:
            async with tenant_session(str(org), str(user)) as s2:
                return await _add_line(s2, org, user, iid, lid, read.version)
        except Exception as exc:
            return exc

    async def held_checkpoint(session: AsyncSession) -> None:
        late["task"] = asyncio.create_task(write_late())
        await _until_waiting_on(await _pid(session), late["task"])
        await real_checkpoint(session)

    monkeypatch.setattr(inv, "tenant_checkpoint", held_checkpoint)
    async with tenant_session(str(org), str(user)) as s:
        await inv.transmit(
            s,
            org_id=org,
            actor_id=user,
            invoice_id=iid,
            expected_version=(
                await inv.get_invoice(
                    s, org_id=org, actor_id=user, invoice_id=iid, include_deleted=True
                )
            ).version,
        )
    result = await late["task"]

    assert isinstance(result, ConflictError), result
    assert result.code == MessageCode.INVOICE_NOT_DRAFT
    sent, lines = await _read(org, user, iid)
    assert sent.state is InvoiceState.transmitted
    assert len(lines) == (sent.xml or "").count("<DettaglioLinee>") == 1
    assert "<ImportoTotaleDocumento>" + str(sent.total) + "</ImportoTotaleDocumento>" in (
        sent.xml or ""
    )


async def test_concurrent_writes_at_one_version_one_wins_the_rest_conflict() -> None:
    """Four appends composed against the same version. The first holds the
    row, uncommitted, until the other three are seen waiting on it; then it
    commits. The three must be refused as stale: the version check has to
    run under the lock, or all three would pass it on their earlier read.
    Nobody gets an IntegrityError, and the stored totals match the lines.

    Holding the first one is what makes this a test of the lock. Written
    first with a bare ``asyncio.gather``, it passed with the lock removed
    from ``_lock_draft``: the first append finished before the others read."""
    org, user = await _org()
    iid, lid = await _draft(org, user)
    read, _ = await _read(org, user, iid)

    async def append() -> Any:
        try:
            async with tenant_session(str(org), str(user)) as s:
                return await _add_line(s, org, user, iid, lid, read.version)
        except Exception as exc:
            return exc

    async with tenant_session(str(org), str(user)) as first:
        won = await _add_line(first, org, user, iid, lid, read.version)
        blocker = await _pid(first)
        others = [asyncio.create_task(append()) for _ in range(3)]
        for _ in range(250):
            async with admin_session() as a:
                waiting = (
                    await a.execute(
                        # Not "blocked by ``blocker``": row-lock waiters
                        # queue behind the first waiter, so only one of the
                        # three names the holder. Every Lock wait in this
                        # test's database counts instead (xdist gives each
                        # worker its own database).
                        text(
                            "SELECT count(*) FROM pg_stat_activity "
                            "WHERE wait_event_type = 'Lock' "
                            "AND datname = current_database() AND pid <> :blocker"
                        ),
                        {"blocker": blocker},
                    )
                ).scalar_one()
            if waiting == 3:
                break
            if any(t.done() for t in others):
                pytest.fail(f"an append finished while the first held the row: {others}")
            await asyncio.sleep(0.02)
        else:
            pytest.fail("the three appends never all waited on the first")
    results = await asyncio.gather(*others)

    assert isinstance(won, InvoiceLine)
    assert all(isinstance(r, ConflictError) for r in results), results
    assert all(r.code == MessageCode.CONFLICT_STALE_VERSION for r in results)

    after, lines = await _read(org, user, iid)
    assert after.version == read.version + 1
    assert len(lines) == 2
    async with tenant_session(str(org), str(user)) as s:
        net = (
            await s.execute(
                select(func.sum(InvoiceLine.quantity * InvoiceLine.unit_price)).where(
                    InvoiceLine.invoice_id == iid
                )
            )
        ).scalar_one()
    assert after.taxable == Decimal(net).quantize(Decimal("0.01"))


# --- the transitions are versioned writes too (task 74427926) -----------------


async def _transmit(s, org, user, iid, v):  # type: ignore[no-untyped-def]
    return await inv.transmit(s, org_id=org, actor_id=user, invoice_id=iid, expected_version=v)


async def _mark_paid(s, org, user, iid, v):  # type: ignore[no-untyped-def]
    return await inv.mark_paid(s, org_id=org, actor_id=user, invoice_id=iid, expected_version=v)


async def _trash(s, org, user, iid, v):  # type: ignore[no-untyped-def]
    return await inv.soft_delete_invoice(
        s, org_id=org, actor_id=user, invoice_id=iid, expected_version=v
    )


async def _archive(s, org, user, iid, v):  # type: ignore[no-untyped-def]
    return await inv.archive_invoice(
        s, org_id=org, actor_id=user, invoice_id=iid, expected_version=v
    )


async def _restore(s, org, user, iid, v):  # type: ignore[no-untyped-def]
    return await inv.restore_invoice(
        s, org_id=org, actor_id=user, invoice_id=iid, expected_version=v
    )


async def _reopen(s, org, user, iid, v):  # type: ignore[no-untyped-def]
    return await inv.reopen_rejected(
        s, org_id=org, actor_id=user, invoice_id=iid, expected_version=v
    )


async def _into(org: uuid.UUID, user: uuid.UUID, iid: uuid.UUID, setup: str) -> None:
    """Put the draft in the state the transition starts from. Raw SQL, as
    the tenant: no service reaches "rejected" without SdI, and the count
    proves the row was hit (as admin, RLS hid it and the update was a no-op)."""
    sql = {
        "trashed": "UPDATE invoices SET deleted_at = now() WHERE id = :i",
        "rejected": "UPDATE invoices SET state = 'rejected', number = 1 WHERE id = :i",
    }.get(setup)
    if sql is None:
        return
    async with tenant_session(str(org), str(user)) as s:
        res = await s.execute(text(sql), {"i": iid})
        assert res.rowcount == 1


TRANSITIONS = [
    pytest.param(_transmit, "draft", id="transmit"),
    pytest.param(_mark_paid, "draft", id="mark_paid"),
    pytest.param(_trash, "draft", id="trash"),
    pytest.param(_archive, "draft", id="archive"),
    pytest.param(_restore, "trashed", id="restore"),
    pytest.param(_reopen, "rejected", id="reopen"),
]


@pytest.mark.parametrize(("transition", "setup"), TRANSITIONS)
async def test_a_transition_at_a_stale_version_changes_nothing(
    transition: Callable[..., Awaitable[Any]], setup: str
) -> None:
    """Somebody moved the invoice after this caller read it. Before, every
    transition went ahead regardless: a person pressing Transmit filed a line
    they had never seen."""
    org, user = await _org()
    iid, lid = await _draft(org, user)
    seen, _ = await _read(org, user, iid)
    # The other writer: a line added after the read.
    async with tenant_session(str(org), str(user)) as s:
        await _add_line(s, org, user, iid, lid, seen.version)
    await _into(org, user, iid, setup)
    before, lines_before = await _read(org, user, iid)

    async with tenant_session(str(org), str(user)) as s:
        with pytest.raises(ConflictError) as e:
            await transition(s, org, user, iid, seen.version)
    assert e.value.code == MessageCode.CONFLICT_STALE_VERSION
    assert e.value.params["current_version"] == before.version

    after, lines_after = await _read(org, user, iid)
    assert after.version == before.version
    assert (after.state, after.number, after.xml) == (before.state, before.number, before.xml)
    assert (after.payment_status, after.deleted_at, after.is_archived) == (
        before.payment_status,
        before.deleted_at,
        before.is_archived,
    )
    assert len(lines_after) == len(lines_before)


@pytest.mark.parametrize(("transition", "setup"), TRANSITIONS)
async def test_a_transition_at_the_current_version_goes_through(
    transition: Callable[..., Awaitable[Any]], setup: str
) -> None:
    org, user = await _org()
    iid, _lid = await _draft(org, user)
    await _into(org, user, iid, setup)
    current, _ = await _read(org, user, iid)
    async with tenant_session(str(org), str(user)) as s:
        out = await transition(s, org, user, iid, current.version)
    assert out.version > current.version


async def test_two_transitions_from_one_read_do_not_both_land() -> None:
    """Archive and trash from two views loaded at the same version. Before,
    neither locked: both read N, both wrote N+1, and the second change
    overwrote nothing visible while the version said only one had happened.
    The first now holds the row until the second is seen waiting on it; the
    second is then refused as stale."""
    org, user = await _org()
    iid, _lid = await _draft(org, user)
    seen, _ = await _read(org, user, iid)

    async def trash_late() -> Any:
        try:
            async with tenant_session(str(org), str(user)) as s2:
                return await _trash(s2, org, user, iid, seen.version)
        except Exception as exc:
            return exc

    async with tenant_session(str(org), str(user)) as first:
        await _archive(first, org, user, iid, seen.version)
        late = asyncio.create_task(trash_late())
        await _until_waiting_on(await _pid(first), late)
    result = await late
    assert isinstance(result, ConflictError), result
    assert result.code == MessageCode.CONFLICT_STALE_VERSION
    after, _ = await _read(org, user, iid)
    assert after.is_archived is True and after.deleted_at is None
    assert after.version == seen.version + 1


async def test_a_lock_does_not_revert_a_change_not_yet_flushed() -> None:
    """The session does not autoflush, and the lock reloads the row. A change
    set on the object just before a transition must survive the reload; the
    payment connector's shadow flag did not."""
    org, user = await _org()
    iid, _lid = await _draft(org, user)
    async with tenant_session(str(org), str(user)) as s:
        row = await inv.get_invoice(s, org_id=org, actor_id=user, invoice_id=iid)
        row.notes = "set, not flushed"
        await _archive(s, org, user, iid, row.version)
    after, _ = await _read(org, user, iid)
    assert after.notes == "set, not flushed"
    assert after.is_archived is True
