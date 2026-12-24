"""Migration 0130 gives every issued invoice the date it was filed with, and
moves nothing else (docs/adr/0132, task b710ca8b).

The rows are written on revision 0128, as the release before left them, and
the new code then reads them. Filling ``document_date`` with the date in the
issuer's zone instead was seen failing here on the documents issued between
midnight and 02:00 in Rome, which is the case the column exists for."""

from __future__ import annotations

import datetime as dt
import pathlib
import uuid
from typing import Any

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config

from mycelium_core.models.invoice import Invoice, IssuerProfile
from mycelium_core.services.issuer_calendar import document_date

CFG = str(pathlib.Path(__file__).resolve().parents[1] / "alembic.ini")
BEFORE, AFTER = "0128", "0130"

XML = (
    "<x><DatiGenerali><DatiGeneraliDocumento><TipoDocumento>TD04</TipoDocumento>"
    "<Data>{data}</Data><Numero>A-1</Numero></DatiGeneraliDocumento>"
    "<DatiFattureCollegate><Data>2020-02-02</Data></DatiFattureCollegate>"
    "</DatiGenerali></x>"
)

#: name -> (issued_at, year, number, the date in the frozen XML or None,
#: the date the document must keep).
ISSUED: dict[str, tuple[str, int, int, str | None, str]] = {
    "at noon": ("2026-03-01 11:00+00", 2026, 1, "2026-03-01", "2026-03-01"),
    # 00:30 in Rome on 1 January, filed as 31 December and numbered in 2025.
    "new year": ("2025-12-31 23:30+00", 2025, 2, "2025-12-31", "2025-12-31"),
    # 01:59 in Rome in summer.
    "summer night": ("2026-07-09 23:59+00", 2026, 3, "2026-07-09", "2026-07-09"),
    # A scarto reopened, or a dispatch that failed: no XML, and it goes out
    # again under the date it had.
    "reopened": ("2026-06-30 22:30+00", 2026, 4, None, "2026-06-30"),
    # Should the row and the frozen file ever disagree, the file is what the
    # tax authority holds.
    "file wins": ("2026-05-05 10:00+00", 2026, 5, "2026-05-04", "2026-05-04"),
}


def _seed(conn: sa.Connection) -> tuple[uuid.UUID, dict[str, uuid.UUID]]:
    org, italian, german, tag = (uuid.uuid4() for _ in range(4))
    conn.execute(sa.text("SET LOCAL session_replication_role = replica"))
    for issuer, country in ((italian, "IT"), (german, "DE")):
        conn.execute(
            sa.text(
                "INSERT INTO issuer_profiles (id, org_id, label, country_code, legal_name)"
                " VALUES (:id, :org, :label, :country, 'Acme')"
            ),
            {"id": issuer, "org": org, "label": country, "country": country},
        )
    ids: dict[str, uuid.UUID] = {}
    rows: dict[str, tuple[Any, ...]] = {**ISSUED, "draft": (None, 2026, None, None, None)}
    for name, (issued_at, year, number, data, _) in rows.items():
        ids[name] = uuid.uuid4()
        conn.execute(
            sa.text(
                "INSERT INTO invoices (id, org_id, client_tag_id, issuer_profile_id, series,"
                " year, number, state, issued_at, xml, version, updated_at)"
                " VALUES (:id, :org, :tag, :issuer, 'A', :year, :number,"
                " CAST(:state AS invoice_state), CAST(:issued_at AS timestamptz), :xml, 7,"
                " '2026-08-01 10:00+00')"
            ),
            {
                "id": ids[name],
                "org": org,
                "tag": tag,
                "issuer": italian,
                "year": year,
                "number": number,
                "state": "delivered" if data else "draft",
                "issued_at": issued_at,
                "xml": XML.format(data=data) if data else None,
            },
        )
    return italian, ids


_KEPT = "SELECT id, year, number, issued_at, xml, version, updated_at FROM invoices ORDER BY id"


def test_an_issued_invoice_keeps_its_date_its_year_and_its_number(
    own_migrated_database: str,
) -> None:
    cfg = Config(CFG)
    command.downgrade(cfg, BEFORE)
    engine = sa.create_engine(own_migrated_database)
    try:
        with engine.begin() as conn:
            italian, ids = _seed(conn)
            before = conn.execute(sa.text(_KEPT)).all()
        command.upgrade(cfg, AFTER)
        with engine.connect() as conn:
            assert conn.execute(sa.text(_KEPT)).all() == before
            zones = dict(
                conn.execute(sa.text("SELECT label, timezone FROM issuer_profiles")).tuples().all()
            )
            assert zones == {"IT": "Europe/Rome", "DE": "UTC"}
            stored = dict(
                conn.execute(sa.text("SELECT id, document_date FROM invoices")).tuples().all()
            )
        # What the application answers for them now, to the PDF, the preview and
        # a credit note alike, whatever the day it is asked.
        issuer = IssuerProfile(id=italian, country_code="IT", timezone=zones["IT"])
        later = dt.datetime(2027, 5, 1, tzinfo=dt.UTC)
        for name, (issued_at, *_, kept) in ISSUED.items():
            row = Invoice(
                issued_at=dt.datetime.fromisoformat(issued_at),
                document_date=stored[ids[name]],
            )
            assert document_date(row, issuer, later).isoformat() == kept, name
        assert stored[ids["draft"]] is None
        # And back: the columns go, the documents stay.
        command.downgrade(cfg, BEFORE)
        with engine.connect() as conn:
            assert conn.execute(sa.text(_KEPT)).all() == before
    finally:
        engine.dispose()


def test_a_document_cannot_be_issued_without_its_date(own_migrated_database: str) -> None:
    """What the release before does if it is still running: refused, rather
    than an issued document whose date nobody recorded."""
    engine = sa.create_engine(own_migrated_database)
    try:
        with engine.begin() as conn:
            _seed_after(conn)
        with (
            pytest.raises(sa.exc.IntegrityError, match="document_date_when_issued"),
            engine.begin() as conn,
        ):
            conn.execute(sa.text("UPDATE invoices SET issued_at = now()"))
    finally:
        engine.dispose()


def _seed_after(conn: sa.Connection) -> None:
    conn.execute(sa.text("SET LOCAL session_replication_role = replica"))
    conn.execute(
        sa.text(
            "INSERT INTO invoices (org_id, client_tag_id, year)"
            " VALUES (gen_random_uuid(), gen_random_uuid(), 2026)"
        )
    )
