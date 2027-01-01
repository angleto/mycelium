"""Migration 0145 empties the purposes a release wrote, and nothing else
(docs/adr/0054, task 2f46331f).

The rows are written on revision 0144, as the releases before left them, and
the new code then builds their documents. Without the UPDATE the two drafts
"legacy default" and "current default" keep their purpose and
``test_only_what_a_release_wrote_is_emptied`` fails, and the first of them
carries two causali: the defect as it was reported.
"""

from __future__ import annotations

import datetime as dt
import pathlib
import re
import uuid
from decimal import Decimal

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

#: name -> (state, purpose, frozen XML, stamp duty, the purpose afterwards).
ROWS: dict[str, tuple[str, str | None, str | None, str, str | None]] = {
    "legacy default": ("draft", LEGACY, None, "2.00", None),
    "current default": ("draft", CURRENT, None, "2.00", None),
    "typed": ("draft", "Consulenza gennaio", None, "2.00", "Consulenza gennaio"),
    # Words added to the wording are a person's.
    "typed around it": ("draft", f"{LEGACY}.", None, "0.00", f"{LEGACY}."),
    "configured wording": ("draft", "Dicitura A", None, "0.00", "Dicitura A"),
    "none": ("draft", None, None, "0.00", None),
    "issued, legacy": ("transmitted", LEGACY, "<x>filed</x>", "2.00", LEGACY),
    "issued, current": ("delivered", CURRENT, "<x>filed</x>", "2.00", CURRENT),
    "rejected": ("rejected", LEGACY, "<x>filed</x>", "2.00", LEGACY),
}

_KEPT = (
    "SELECT id, state, xml, stamp_duty, version, updated_at, composed_version"
    " FROM invoices ORDER BY id"
)


def _seed(conn: sa.Connection) -> dict[str, uuid.UUID]:
    conn.execute(sa.text("SET LOCAL session_replication_role = replica"))
    org = uuid.uuid4()
    ids: dict[str, uuid.UUID] = {}
    for name, (state, purpose, xml, stamp_duty, _) in ROWS.items():
        ids[name] = uuid.uuid4()
        conn.execute(
            sa.text(
                "INSERT INTO invoices (id, org_id, client_tag_id, year, state, purpose, xml,"
                " stamp_duty, version, composed_version, updated_at)"
                " VALUES (:id, :org, :id, 2027, CAST(:state AS invoice_state), :purpose, :xml,"
                " :stamp_duty, 7, 7, '2026-12-20 10:00+00')"
            ),
            {
                "id": ids[name],
                "org": org,
                "state": state,
                "purpose": purpose,
                "xml": xml,
                "stamp_duty": stamp_duty,
            },
        )
    return ids


def _purposes(conn: sa.Connection) -> dict[uuid.UUID, str | None]:
    return dict(conn.execute(sa.text("SELECT id, purpose FROM invoices")).tuples().all())


def _causali(purpose: str | None) -> list[str]:
    inv, client, lines, _ = _doc()
    inv.purpose = purpose
    xml = _build_xml(inv, _issuer(), client, lines, "202700001", document_date=dt.date(2027, 1, 5))
    return re.findall(r"<Causale>(.*?)</Causale>", xml)


def test_only_what_a_release_wrote_is_emptied(own_migrated_database: str) -> None:
    cfg = Config(CFG)
    command.downgrade(cfg, BEFORE)
    engine = sa.create_engine(own_migrated_database)
    try:
        with engine.begin() as conn:
            ids = _seed(conn)
            before = conn.execute(sa.text(_KEPT)).all()
            stored = _purposes(conn)
        # The defect, on the row as the release before left it.
        assert _causali(stored[ids["legacy default"]]) == [LEGACY, FORFETTARIO_CAUSALE]

        command.upgrade(cfg, AFTER)
        with engine.connect() as conn:
            assert conn.execute(sa.text(_KEPT)).all() == before
            after = _purposes(conn)
            recorded = conn.execute(
                sa.text("SELECT DISTINCT emitted_stamp_duty_wording FROM invoices")
            ).all()
        assert {name: after[ids[name]] for name in ROWS} == {n: r[4] for n, r in ROWS.items()}
        # Nobody recorded what the documents already issued were printed with.
        assert [r[0] for r in recorded] == [None]
        assert _causali(after[ids["legacy default"]]) == [FORFETTARIO_CAUSALE]
        assert _causali(after[ids["current default"]]) == [FORFETTARIO_CAUSALE]

        # Back and up again: the column goes and returns, the documents stay.
        command.downgrade(cfg, BEFORE)
        with engine.connect() as conn:
            assert conn.execute(sa.text(_KEPT)).all() == before
            assert _purposes(conn) == after
            columns = {c["name"] for c in sa.inspect(conn).get_columns("invoices")}
            assert "emitted_stamp_duty_wording" not in columns
        command.upgrade(cfg, "head")
        with engine.connect() as conn:
            assert conn.execute(sa.text(_KEPT)).all() == before
            assert _purposes(conn) == after
    finally:
        engine.dispose()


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
