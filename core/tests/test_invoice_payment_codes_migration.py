"""Migration 0132 gives every issued invoice the payment codes of the XML that
was filed, and touches nothing else (docs/adr/0132 point 9, task 77a7b948).

The rows are written on revision 0131, as it leaves them."""

from __future__ import annotations

import pathlib
import uuid
from typing import Any

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config

CFG = str(pathlib.Path(__file__).resolve().parents[1] / "alembic.ini")
BEFORE, AFTER = "0131", "0132"


def filed(conditions: str, method: str) -> str:
    # A line that names a code in its text, escaped as the serializer does.
    return (
        "<x><Descrizione>&lt;ModalitaPagamento&gt;MP01&lt;/ModalitaPagamento&gt;</Descrizione>"
        f"<DatiPagamento><CondizioniPagamento>{conditions}</CondizioniPagamento>"
        f"<DettaglioPagamento><ModalitaPagamento>{method}</ModalitaPagamento>"
        "</DettaglioPagamento></DatiPagamento></x>"
    )


IBAN = {"payment_iban": "IT60X0542811101000000123456"}
NOTHING = (None, None)

#: name -> (issued, frozen XML, the row's own columns, client with codes,
#: names its issuer, conditions and method after). Today the client says TP01
#: and MP12, its issuer TP03 and MP08, the default one MP19, so a value taken
#: from them in place of the filed one shows.
ROWS: dict[
    str, tuple[bool, str | None, dict[str, Any], bool, bool, tuple[str | None, str | None]]
] = {
    "filed": (True, filed("TP02", "MP05"), IBAN, True, True, ("TP02", "MP05")),
    "filed with its own": (
        True,
        filed("TP01", "MP01"),
        {"payment_method_code": "MP01", "payment_conditions_code": "TP01"},
        True,
        True,
        ("TP01", "MP01"),
    ),
    "filed without a block": (True, "<x/>", {}, True, True, NOTHING),
    # Nothing filed: what the release before would have sent again.
    "sent back, its own": (
        True,
        None,
        {"payment_method_code": "MP02"},
        True,
        True,
        ("TP01", "MP02"),
    ),
    "sent back, client's": (True, None, IBAN, True, True, ("TP01", "MP12")),
    "sent back, issuer's": (True, None, IBAN, False, True, ("TP03", "MP08")),
    "sent back, default issuer's": (True, None, IBAN, False, False, ("TP02", "MP19")),
    "sent back, a due date alone": (
        True,
        None,
        {"payment_due_date": "2026-07-31"},
        False,
        True,
        ("TP03", "MP08"),
    ),
    "sent back, terms alone": (
        True,
        None,
        {"payment_terms_days": 0},
        False,
        True,
        ("TP03", "MP08"),
    ),
    "sent back, no block": (True, None, {"payment_iban": ""}, True, True, NOTHING),
    "draft": (False, None, IBAN, True, True, NOTHING),
}

_KEPT = (
    "SELECT id, xml, payment_iban, payment_method_code, payment_conditions_code,"
    " payment_terms_days, payment_due_date, stated_terms_days, version, updated_at"
    " FROM invoices ORDER BY id"
)


def test_each_issued_invoice_keeps_the_codes_it_stated(own_migrated_database: str) -> None:
    cfg = Config(CFG)
    command.downgrade(cfg, BEFORE)
    engine = sa.create_engine(own_migrated_database)
    ids = {name: uuid.uuid4() for name in ROWS}
    org, issuer, default, with_codes, without, alone = (uuid.uuid4() for _ in range(6))
    try:
        with engine.begin() as conn:
            conn.execute(sa.text("SET LOCAL session_replication_role = replica"))
            conn.execute(
                sa.text(
                    "INSERT INTO issuer_profiles (id, org_id, label, is_default,"
                    " default_payment_conditions_code, default_payment_method_code)"
                    " VALUES (:a, :org, 'P', false, 'TP03', 'MP08'),"
                    " (:b, :org, 'D', true, '', 'MP19')"
                ),
                {"org": org, "a": issuer, "b": default},
            )
            conn.execute(
                sa.text(
                    "INSERT INTO client_profile (org_id, tag_id, legal_name,"
                    " default_payment_conditions_code, default_payment_method_code)"
                    " VALUES (:org, :a, 'A', 'TP01', 'MP12'), (:org, :b, 'B', NULL, '')"
                ),
                {"org": org, "a": with_codes, "b": without},
            )
            for name, (issued, xml, own, client_codes, names_issuer, _) in ROWS.items():
                conn.execute(
                    sa.text(
                        "INSERT INTO invoices (id, org_id, client_tag_id, issuer_profile_id, year,"
                        " issued_at, document_date, payment_due_date_from_terms, xml, payment_iban,"
                        " payment_method_code, payment_conditions_code, payment_due_date,"
                        " payment_terms_days, version, updated_at)"
                        " VALUES (:id, :org, :tag, :issuer, 2026,"
                        " CAST(:issued AS timestamptz), CAST(:issued AS date), false, :xml,"
                        " :payment_iban, :payment_method_code, :payment_conditions_code,"
                        " CAST(:payment_due_date AS date), :payment_terms_days, 7,"
                        " '2026-08-01 10:00+00')"
                    ),
                    {
                        "payment_iban": None,
                        "payment_method_code": None,
                        "payment_conditions_code": None,
                        "payment_due_date": None,
                        "payment_terms_days": None,
                        **own,
                        "id": ids[name],
                        "org": org,
                        "tag": with_codes if client_codes else without,
                        "issuer": issuer if names_issuer else None,
                        "issued": "2026-07-01" if issued else None,
                        "xml": xml,
                    },
                )
            # In a workspace with no default issuer: another's is not asked.
            conn.execute(
                sa.text(
                    "INSERT INTO invoices (id, org_id, client_tag_id, year, issued_at,"
                    " document_date, payment_due_date_from_terms, payment_iban)"
                    " VALUES (:id, :org, :tag, 2026, '2026-07-01', '2026-07-01', false, 'IT60')"
                ),
                {"id": alone, "org": uuid.uuid4(), "tag": uuid.uuid4()},
            )
            before = conn.execute(sa.text(_KEPT)).all()
        command.upgrade(cfg, AFTER)
        with engine.connect() as conn:
            assert conn.execute(sa.text(_KEPT)).all() == before
            stored = {
                row.id: (row.stated_payment_conditions_code, row.stated_payment_method_code)
                for row in conn.execute(
                    sa.text(
                        "SELECT id, stated_payment_conditions_code, stated_payment_method_code"
                        " FROM invoices"
                    )
                )
            }
        assert {name: stored[ids[name]] for name in ROWS} == {n: r[5] for n, r in ROWS.items()}
        assert stored[alone] == ("TP02", "MP05")

        for name, values in (
            (
                "draft",
                "stated_payment_conditions_code = 'TP02', stated_payment_method_code = 'MP05'",
            ),
            ("filed", "stated_payment_method_code = NULL"),
        ):
            with (
                pytest.raises(sa.exc.IntegrityError, match="stated_payment_codes_when_issued"),
                engine.begin() as conn,
            ):
                conn.execute(
                    sa.text(f"UPDATE invoices SET {values} WHERE id = :id"),  # noqa: S608 - literals above
                    {"id": ids[name]},
                )

        command.downgrade(cfg, BEFORE)
        with engine.connect() as conn:
            assert conn.execute(sa.text(_KEPT)).all() == before
    finally:
        engine.dispose()
