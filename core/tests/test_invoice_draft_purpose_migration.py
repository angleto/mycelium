"""Migration 0145 empties the purposes a release wrote on drafts, and records
the stamp-duty wording of the documents already issued (docs/adr/0054, task
2f46331f).

The rows are written on revision 0144, as the releases before left them, and
the new code then builds their documents. Seen failing on 8b599d0f2, the first
version of the migration: the drafts holding their issuer's configured wording
kept it, and every issued document had no recorded wording.
"""

from __future__ import annotations

import datetime as dt
import pathlib
import re
import uuid
from decimal import Decimal
from typing import NamedTuple

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from test_invoice_pdf import _doc, _issuer  # type: ignore[import-not-found]

from mycelium_core.services.invoice_format import FORFETTARIO_CAUSALE, _build_xml

CFG = str(pathlib.Path(__file__).resolve().parents[1] / "alembic.ini")
BEFORE, AFTER = "0144", "0145"

#: The built-in wording up to ea34a0094, as that release wrote it.
LEGACY = (
    "Operazione effettuata in regime forfettario ai sensi dell'articolo 1, "
    "commi da 54 a 89, della Legge n. 190/2014 e successive modificazioni"
)
#: The one that replaced it, in the releases that still copied it.
CURRENT = (
    "Operazione effettuata in regime forfetario ai sensi degli artt. 232-243 "
    "del D.Lgs. 19 giugno 2026, n. 117, senza applicazione dell'IVA ai sensi "
    "dell'art. 234, comma 1, lett. a)"
)
#: What the PDF printed where the issuer had configured nothing.
BOLLO = "Bollo assolto ai sensi del decreto MEF 17 GIUGNO 2014 (ART. 6)"

#: name -> (workspace, its default profile, statutory causali, stamp-duty wording).
ISSUERS: dict[str, tuple[str, bool, list[str] | None, str | None]] = {
    "plain": ("one", False, None, None),
    "configured": ("one", False, ["Dicitura A", "Ritenuta A"], "Bollo A"),
    "default": ("two", True, ["Dicitura D"], "Bollo D"),
}


class Row(NamedTuple):
    """An invoice at 0144, and what 0145 leaves in the two columns it writes.

    ``issuer`` None is a document that names no profile, whose issuer is its
    workspace's default one."""

    state: str
    purpose: str | None
    issuer: str | None
    purpose_after: str | None
    bollo_after: str | None = None
    workspace: str = "one"


ROWS: dict[str, Row] = {
    "legacy default": Row("draft", LEGACY, "plain", None),
    "current default": Row("draft", CURRENT, "plain", None),
    "legacy, now configured": Row("draft", LEGACY, "configured", None),
    "configured": Row("draft", "Dicitura A", "configured", None),
    "configured, default issuer": Row("draft", "Dicitura D", None, None, workspace="two"),
    "typed": Row("draft", "Consulenza gennaio", "configured", "Consulenza gennaio"),
    # Words added to the wording are a person's.
    "typed around it": Row("draft", f"{LEGACY}.", "plain", f"{LEGACY}."),
    # A release copied the first wording, and the one of the draft's own issuer.
    "second wording": Row("draft", "Ritenuta A", "configured", "Ritenuta A"),
    "another issuer's": Row("draft", "Dicitura A", "plain", "Dicitura A"),
    "another workspace's": Row("draft", "Dicitura D", None, "Dicitura D"),
    "none": Row("draft", None, "configured", None),
    "issued, legacy": Row("transmitted", LEGACY, "plain", LEGACY, BOLLO),
    "issued, current": Row("delivered", CURRENT, "plain", CURRENT, BOLLO),
    "issued, configured": Row("transmitted", "Dicitura A", "configured", "Dicitura A", "Bollo A"),
    "issued, default issuer": Row("transmitted", None, None, None, "Bollo D", workspace="two"),
    "issued, no issuer": Row("transmitted", None, None, None, BOLLO),
    # It still has its XML: ``purpose`` says where the notes start in it.
    "rejected": Row("rejected", LEGACY, "plain", LEGACY, BOLLO),
    "rejected, configured": Row("rejected", "Dicitura A", "configured", "Dicitura A", "Bollo A"),
}

_KEPT = (
    "SELECT id, state, xml, stamp_duty, version, updated_at, composed_version"
    " FROM invoices ORDER BY id"
)


def _seed(conn: sa.Connection) -> dict[str, uuid.UUID]:
    conn.execute(sa.text("SET LOCAL session_replication_role = replica"))
    workspaces = {"one": uuid.uuid4(), "two": uuid.uuid4()}
    issuers: dict[str | None, uuid.UUID | None] = {None: None}
    for name, (workspace, is_default, causali, bollo) in ISSUERS.items():
        issuers[name] = uuid.uuid4()
        conn.execute(
            sa.text(
                "INSERT INTO issuer_profiles (id, org_id, label, tax_regime, is_default,"
                " statutory_causali, stamp_duty_wording)"
                " VALUES (:id, :org, :label, 'RF19', :is_default, :causali, :bollo)"
            ),
            {
                "id": issuers[name],
                "org": workspaces[workspace],
                "label": name,
                "is_default": is_default,
                "causali": causali,
                "bollo": bollo,
            },
        )
    ids: dict[str, uuid.UUID] = {}
    for name, row in ROWS.items():
        ids[name] = uuid.uuid4()
        conn.execute(
            sa.text(
                "INSERT INTO invoices (id, org_id, client_tag_id, issuer_profile_id, year, state,"
                " purpose, xml, stamp_duty, version, composed_version, updated_at)"
                " VALUES (:id, :org, :id, :issuer, 2027, CAST(:state AS invoice_state), :purpose,"
                " :xml, 2, 7, 7, '2026-12-20 10:00+00')"
            ),
            {
                "id": ids[name],
                "org": workspaces[row.workspace],
                "issuer": issuers[row.issuer],
                "state": row.state,
                "purpose": row.purpose,
                "xml": None if row.state == "draft" else "<x>filed</x>",
            },
        )
    return ids


def _column(conn: sa.Connection, column: str) -> dict[uuid.UUID, str | None]:
    invoices = sa.table("invoices", sa.column("id"), sa.column(column))
    rows = conn.execute(sa.select(invoices.c.id, invoices.c[column])).all()
    return {r[0]: r[1] for r in rows}


def _causali(purpose: str | None) -> list[str]:
    inv, client, lines, _ = _doc()
    inv.purpose = purpose
    xml = _build_xml(inv, _issuer(), client, lines, "202700001", document_date=dt.date(2027, 1, 5))
    return re.findall(r"<Causale>(.*?)</Causale>", xml)


def test_what_a_release_wrote_is_emptied_on_drafts_and_recorded_on_issued_documents(
    own_migrated_database: str,
) -> None:
    cfg = Config(CFG)
    command.downgrade(cfg, BEFORE)
    engine = sa.create_engine(own_migrated_database)
    try:
        with engine.begin() as conn:
            ids = _seed(conn)
            before = conn.execute(sa.text(_KEPT)).all()
            stored = _column(conn, "purpose")
        # The defect, on the row as the release before left it.
        assert _causali(stored[ids["legacy default"]]) == [LEGACY, FORFETTARIO_CAUSALE]

        purposes = {ids[name]: row.purpose_after for name, row in ROWS.items()}
        recorded = {ids[name]: row.bollo_after for name, row in ROWS.items()}
        command.upgrade(cfg, AFTER)
        with engine.begin() as conn:
            assert conn.execute(sa.text(_KEPT)).all() == before
            assert _column(conn, "purpose") == purposes
            assert _column(conn, "emitted_stamp_duty_wording") == recorded
            # What is recorded does not follow the profile.
            conn.execute(
                sa.text("UPDATE issuer_profiles SET stamp_duty_wording = 'Bollo B' WHERE true")
            )
            assert _column(conn, "emitted_stamp_duty_wording") == recorded
        assert _causali(purposes[ids["legacy default"]]) == [FORFETTARIO_CAUSALE]
        assert _causali(purposes[ids["current default"]]) == [FORFETTARIO_CAUSALE]

        # Back and up again: the column goes and returns, the documents stay.
        command.downgrade(cfg, BEFORE)
        with engine.connect() as conn:
            assert conn.execute(sa.text(_KEPT)).all() == before
            assert _column(conn, "purpose") == purposes
            columns = {c["name"] for c in sa.inspect(conn).get_columns("invoices")}
            assert "emitted_stamp_duty_wording" not in columns
        command.upgrade(cfg, "head")
        with engine.connect() as conn:
            assert conn.execute(sa.text(_KEPT)).all() == before
            assert _column(conn, "purpose") == purposes
    finally:
        engine.dispose()


@pytest.mark.parametrize("configured", [["Dicitura A"], ["Dicitura A", "Ritenuta A"]])
def test_a_copy_of_the_configured_wording_adds_nothing_to_a_draft(configured: list[str]) -> None:
    """Why emptying it loses nothing: the XML is the same byte for byte, and
    once the wording changes only the copy tells the two drafts apart. On a
    draft with notes the causali are the same and the wording follows the notes."""
    documents = {}
    for purpose in ("Dicitura A", None):
        for wordings in (configured, ["Dicitura B"]):
            inv, client, lines, _ = _doc()
            inv.purpose = purpose
            issuer = _issuer(statutory_causali=wordings)
            documents[purpose, wordings[0]] = _build_xml(
                inv, issuer, client, lines, "202700001", document_date=dt.date(2027, 1, 5)
            )
    assert documents["Dicitura A", "Dicitura A"] == documents[None, "Dicitura A"]
    causali = {k: re.findall(r"<Causale>(.*?)</Causale>", xml) for k, xml in documents.items()}
    assert causali["Dicitura A", "Dicitura B"] == ["Dicitura A", "Dicitura B"]
    assert causali[None, "Dicitura B"] == ["Dicitura B"]


def test_the_recorded_wording_is_not_blank_and_stands_beside_an_xml(
    own_migrated_database: str,
) -> None:
    engine = sa.create_engine(own_migrated_database)
    record = sa.text("UPDATE invoices SET emitted_stamp_duty_wording = :wording WHERE id = :id")
    try:
        with engine.begin() as conn:
            ids = _seed(conn)
            conn.execute(record, {"wording": "b" * 300, "id": ids["issued, legacy"]})
            duty = conn.execute(
                sa.text("SELECT stamp_duty FROM invoices WHERE emitted_stamp_duty_wording <> ''")
            ).scalar_one()
            assert duty == Decimal("2.00")
        for wording, name, constraint in (
            ("  ", "issued, legacy", "emitted_stamp_duty_wording_nonblank"),
            ("Bollo", "typed", "emitted_stamp_duty_wording_with_xml"),
        ):
            with (
                pytest.raises(sa.exc.IntegrityError, match=f"ck_invoices_{constraint}"),
                engine.begin() as conn,
            ):
                conn.execute(record, {"wording": wording, "id": ids[name]})
        # A document that goes back to draft drops both, or neither.
        with (
            pytest.raises(sa.exc.IntegrityError, match="wording_with_xml"),
            engine.begin() as conn,
        ):
            conn.execute(
                sa.text("UPDATE invoices SET xml = NULL WHERE id = :id"),
                {"id": ids["issued, legacy"]},
            )
    finally:
        engine.dispose()
