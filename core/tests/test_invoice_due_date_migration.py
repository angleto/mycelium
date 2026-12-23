"""Migration 0131 moves no due date already on an invoice, and says of each
document whether its payment terms give it (docs/adr/0132 point 7, task
2a31548a).

The rows are written on revision 0130, as the release before left them."""

from __future__ import annotations

import pathlib
import uuid

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config

CFG = str(pathlib.Path(__file__).resolve().parents[1] / "alembic.ini")
BEFORE, AFTER = "0130", "0131"

#: name -> (issued, due date, written by a connector, from the terms after).
ROWS: dict[str, tuple[bool, str | None, bool, bool]] = {
    # Filled by the service or typed by a person: nobody can tell.
    "draft with a date": (False, "2027-01-09", False, False),
    "draft without": (False, None, False, True),
    # Left out on purpose by the connector.
    "connector's draft without": (False, None, True, False),
    "issued with a date": (True, "2026-07-31", False, False),
    # A scarto reopened later is the same document: still without a date.
    "issued without": (True, None, False, False),
}

_KEPT = "SELECT id, payment_due_date, version, updated_at FROM invoices ORDER BY id"


def test_no_due_date_moves_and_each_says_where_it_comes_from(own_migrated_database: str) -> None:
    cfg = Config(CFG)
    command.downgrade(cfg, BEFORE)
    engine = sa.create_engine(own_migrated_database)
    ids = {name: uuid.uuid4() for name in ROWS}
    try:
        with engine.begin() as conn:
            conn.execute(sa.text("SET LOCAL session_replication_role = replica"))
            for name, (issued, due, connector, _) in ROWS.items():
                conn.execute(
                    sa.text(
                        "INSERT INTO invoices (id, org_id, client_tag_id, year, issued_at,"
                        " document_date, payment_due_date, version, updated_at)"
                        " VALUES (:id, gen_random_uuid(), gen_random_uuid(), 2026,"
                        " CAST(:issued AS timestamptz), CAST(:issued AS date),"
                        " CAST(:due AS date), 7, '2026-08-01 10:00+00')"
                    ),
                    {"id": ids[name], "issued": "2026-07-01" if issued else None, "due": due},
                )
                if connector:
                    conn.execute(
                        sa.text(
                            "INSERT INTO payment_object_links"
                            " (id, org_id, connector_id, object_kind, object_id, invoice_id)"
                            " VALUES (:id, gen_random_uuid(), gen_random_uuid(),"
                            " 'charge', 'c', :id)"
                        ),
                        {"id": ids[name]},
                    )
            before = conn.execute(sa.text(_KEPT)).all()
        command.upgrade(cfg, AFTER)
        with engine.connect() as conn:
            assert conn.execute(sa.text(_KEPT)).all() == before
            stored = dict(
                conn.execute(sa.text("SELECT id, payment_due_date_from_terms FROM invoices"))
                .tuples()
                .all()
            )
        assert {name: stored[ids[name]] for name in ROWS} == {n: r[3] for n, r in ROWS.items()}

        # What the release before writes when it saves a draft, if it is still
        # running: refused, not taken for a date to be counted again.
        with (
            pytest.raises(sa.exc.IntegrityError, match="due_date_from_terms_at_issue"),
            engine.begin() as conn,
        ):
            conn.execute(
                sa.text("UPDATE invoices SET payment_due_date = '2027-01-09' WHERE id = :id"),
                {"id": ids["draft without"]},
            )

        command.downgrade(cfg, BEFORE)
        with engine.connect() as conn:
            assert conn.execute(sa.text(_KEPT)).all() == before
    finally:
        engine.dispose()
