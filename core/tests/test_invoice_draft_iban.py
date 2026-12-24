"""The IBAN the page shows for a draft is the one the invoice is issued with
(docs/adr/0132 point 9, task 8c39999b).

An inherited IBAN reached a draft only when it was created or saved, and the
page read it from the profiles at any time. Seen failing on ce64198e: every
test of the services here but ``test_an_iban_of_its_own_wins`` and
``test_an_iban_a_draft_took_is_not_moved_by_a_profile``, which hold what must
not change.
"""

from __future__ import annotations

import pathlib
import uuid

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from test_invoice_due_date import IBAN, edit  # type: ignore[import-not-found]
from test_invoice_issuer_dates import DECEMBER, JANUARY, _desk  # type: ignore[import-not-found]
from test_invoice_payment_codes import (  # type: ignore[import-not-found]
    OTHER_IBAN,
    in_xml,
    said,
    set_client,
    set_issuer,
)
from test_payment_connectors_service import (  # type: ignore[import-not-found]
    _connector,
    _ingest,
    _invoice_paid,
    _issuer_with_iban,
    _migration,
    _org_and_issuer,
    _owner_transaction,
    _refund,
    _run,
)

from mycelium_core.db import tenant_session
from mycelium_core.models.invoice import DocumentType
from mycelium_core.services import invoice as inv
from mycelium_core.services import payment_connectors as connectors

CFG = str(pathlib.Path(__file__).resolve().parents[1] / "alembic.ini")


@pytest.mark.parametrize("giver", ["issuer", "client", "both"])
async def test_an_iban_given_after_the_draft_is_shown_and_sent(giver: str) -> None:
    desk = await _desk()
    draft = await desk.draft(DECEMBER)
    if giver != "client":
        await set_issuer(desk, default_iban=OTHER_IBAN if giver == "both" else IBAN)
    if giver != "issuer":
        await set_client(desk, payment_iban=IBAN)
    shown = await said(desk, draft)
    assert shown == ("TP02", "MP05", IBAN)
    source = (await desk.preview(draft, JANUARY)).iban_source
    assert source == ("issuer" if giver == "issuer" else "client")

    assert in_xml((await desk.send(draft, JANUARY)).xml) == shown
    assert (await desk.read(draft)).payment_iban == IBAN
    await set_issuer(desk, default_iban=OTHER_IBAN)
    await set_client(desk, payment_iban=OTHER_IBAN)
    assert await said(desk, draft) == shown


async def test_an_iban_of_its_own_wins() -> None:
    desk = await _desk()
    draft = await desk.draft(DECEMBER)
    await edit(desk, draft, payment_iban=IBAN)
    await set_issuer(desk, default_iban=OTHER_IBAN)
    assert await said(desk, draft) == ("TP02", "MP05", IBAN)
    assert in_xml((await desk.send(draft, JANUARY)).xml) == ("TP02", "MP05", IBAN)


@pytest.mark.parametrize("written_by", ["the draft", "a save"])
async def test_an_iban_a_draft_took_is_not_moved_by_a_profile(written_by: str) -> None:
    desk = await _desk(**({"default_iban": IBAN} if written_by == "the draft" else {}))
    draft = await desk.draft(DECEMBER)
    if written_by == "a save":
        await set_issuer(desk, default_iban=IBAN)
        await edit(desk, draft, notes="saved")
    await set_issuer(desk, default_iban=OTHER_IBAN)
    assert await said(desk, draft) == ("TP02", "MP05", IBAN)
    assert in_xml((await desk.send(draft, JANUARY)).xml) == ("TP02", "MP05", IBAN)


async def test_a_refund_a_connector_writes_takes_no_iban() -> None:
    """Through the pipeline of the events: the note is written by another call
    than the invoice."""
    org, user, _ = await _org_and_issuer()
    issuer = await _issuer_with_iban(org, user)
    connector = await _connector(org, user, issuer, credit_note_mode="draft")
    for payload in (_invoice_paid(), _refund(event_id="evt_refund", amount=12200)):
        _, event = await _ingest(org, connector, payload)
        assert event is not None
        assert await _run(org, connector, event) == "done"
    async with tenant_session(str(org), str(user)) as s:
        documents = await inv.list_invoices(s, org_id=org, actor_id=user)
        assert {d.document_type for d in documents} == {DocumentType.TD01, DocumentType.TD04}
        for d in documents:
            _, shown = await inv.get_preview(s, org_id=org, actor_id=user, invoice_id=d.id)
            xml = await inv.get_xml_preview(s, org_id=org, actor_id=user, invoice_id=d.id)
            assert (shown.effective_iban, in_xml(xml)) == (None, None)

    # The migrations read who wrote them in the activity log, with the
    # connector in use and with it purged and its links gone.
    def told(migration: str) -> dict[uuid.UUID, bool]:
        with _owner_transaction() as conn:
            rows = conn.execute(
                sa.text(
                    # A constant of the migration, not a value from outside.
                    f"SELECT i.id, {_migration(migration).BY_A_CONNECTOR}"  # noqa: S608
                    " FROM invoices i WHERE i.org_id = :org"
                ),
                {"org": org},
            )
            return dict(rows.tuples().all())

    migrations = (
        "0131_a_due_date_says_whether_the_terms_gave_it.py",
        "0133_a_document_says_whether_it_inherits_an_iban.py",
    )
    async with tenant_session(str(org), str(user)) as s:
        by_hand = await inv.create_draft(
            s, org_id=org, actor_id=user, client_tag_id=documents[0].client_tag_id
        )
    expected = {**{d.id: True for d in documents}, by_hand.id: False}
    assert [told(m) for m in migrations] == [expected] * 2
    async with tenant_session(str(org), str(user)) as s:
        for act in (connectors.revoke_connector, connectors.purge_connector):
            await act(s, org_id=org, actor_id=user, connector_id=connector)
    assert [told(m) for m in migrations] == [expected] * 2


async def test_a_connectors_document_shows_and_takes_no_iban() -> None:
    desk = await _desk(default_iban=IBAN)
    draft = await desk.draft(DECEMBER, inherit_payment_defaults=False)
    assert await said(desk, draft) is None
    # A person's save does not name who wrote it.
    await edit(desk, draft, notes="checked", payment_iban=None)
    assert await said(desk, draft) is None
    assert in_xml((await desk.send(draft, JANUARY)).xml) is None
    assert await said(desk, draft) is None


async def test_a_person_can_give_a_connectors_document_an_iban() -> None:
    desk = await _desk(default_iban=OTHER_IBAN)
    draft = await desk.draft(DECEMBER, inherit_payment_defaults=False)
    await edit(desk, draft, payment_iban=IBAN)
    assert await said(desk, draft) == ("TP02", "MP05", IBAN)
    await edit(desk, draft, payment_iban=None)
    assert await said(desk, draft) is None


def test_the_migration_tells_a_connectors_documents(own_migrated_database: str) -> None:
    """The rows of a purged connector: its links are gone with it. Seen
    failing on b9ee7ca5, which asked them."""
    cfg = Config(CFG)
    command.downgrade(cfg, "0132")
    engine = sa.create_engine(own_migrated_database)
    org, person, purged = (uuid.uuid4() for _ in range(3))
    by_hand, connector, issued = (uuid.uuid4() for _ in range(3))
    kept = sa.text("SELECT id, payment_iban, version, updated_at FROM invoices ORDER BY id")
    try:
        with engine.begin() as conn:
            conn.execute(sa.text("SET LOCAL session_replication_role = replica"))
            conn.execute(
                sa.text(
                    "INSERT INTO invoices (id, org_id, client_tag_id, year, version, updated_at,"
                    " issued_at, document_date)"
                    " SELECT id, :org, gen_random_uuid(), 2026, 7, '2026-08-01 10:00+00',"
                    " CASE WHEN id = :issued THEN timestamptz '2026-07-01' END,"
                    " CASE WHEN id = :issued THEN date '2026-07-01' END"
                    " FROM unnest(CAST(:ids AS uuid[])) AS id"
                ),
                {"org": org, "issued": issued, "ids": [by_hand, connector, issued]},
            )
            conn.execute(
                sa.text(
                    "INSERT INTO activity_log (org_id, actor_id, entity, entity_id, action)"
                    " VALUES (:org, :person, 'payment_connector', :purged, 'create'),"
                    " (:org, :person, 'payment_connector', :purged, 'purge'),"
                    " (:org, :person, 'invoice', :by_hand, 'create_draft'),"
                    " (:org, :purged, 'invoice', :by_hand, 'update_draft'),"
                    " (:org, :purged, 'invoice', :connector, 'create_draft'),"
                    " (:org, :person, 'invoice', :connector, 'update_draft'),"
                    " (:org, :purged, 'invoice', :issued, 'create_draft')"
                ),
                {
                    "org": org,
                    "person": person,
                    "purged": purged,
                    "by_hand": by_hand,
                    "connector": connector,
                    "issued": issued,
                },
            )
            before = conn.execute(kept).all()
        command.upgrade(cfg, "0133")
        with engine.connect() as conn:
            assert conn.execute(kept).all() == before
            inherits = conn.execute(sa.text("SELECT id, inherits_payment_iban FROM invoices"))
            assert dict(inherits.tuples().all()) == {
                by_hand: True,
                connector: False,
                issued: False,
            }
        command.downgrade(cfg, "0132")
        with engine.connect() as conn:
            assert conn.execute(kept).all() == before
    finally:
        engine.dispose()
