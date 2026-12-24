"""The IBAN the page shows for a draft is the one the invoice is issued with
(docs/adr/0132 point 9, task 8c39999b).

An inherited IBAN reached a draft only when it was created or saved, and the
page read it from the profiles at any time. Seen failing on ce64198e: every
test of the services here but ``test_an_iban_of_its_own_wins``.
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
    cfg = Config(CFG)
    command.downgrade(cfg, "0132")
    engine = sa.create_engine(own_migrated_database)
    by_hand, connector = uuid.uuid4(), uuid.uuid4()
    kept = sa.text("SELECT id, payment_iban, version, updated_at FROM invoices ORDER BY id")
    try:
        with engine.begin() as conn:
            conn.execute(sa.text("SET LOCAL session_replication_role = replica"))
            conn.execute(
                sa.text(
                    "INSERT INTO invoices (id, org_id, client_tag_id, year, version, updated_at)"
                    " SELECT id, gen_random_uuid(), gen_random_uuid(), 2026, 7,"
                    " '2026-08-01 10:00+00' FROM unnest(CAST(:ids AS uuid[])) AS id"
                ),
                {"ids": [by_hand, connector]},
            )
            conn.execute(
                sa.text(
                    "INSERT INTO payment_object_links"
                    " (id, org_id, connector_id, object_kind, object_id, invoice_id)"
                    " VALUES (:id, gen_random_uuid(), gen_random_uuid(), 'charge', 'c', :id)"
                ),
                {"id": connector},
            )
            before = conn.execute(kept).all()
        command.upgrade(cfg, "0133")
        with engine.connect() as conn:
            assert conn.execute(kept).all() == before
            inherits = conn.execute(sa.text("SELECT id, inherits_payment_iban FROM invoices"))
            assert dict(inherits.tuples().all()) == {by_hand: True, connector: False}
        command.downgrade(cfg, "0132")
        with engine.connect() as conn:
            assert conn.execute(kept).all() == before
    finally:
        engine.dispose()
