"""Migration 0131 moves no due date already on an invoice, and says of each
document whether its payment terms give it and, once issued, which days it
states (docs/adr/0132 points 7 and 8, task 2a31548a).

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
    # Left out on purpose by the connector, which may be purged since: the
    # activity log is all that is left of it. Seen failing on ffed2432, which
    # asked the links a purge deletes.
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
    org, person, purged = (uuid.uuid4() for _ in range(3))
    log = sa.text(
        "INSERT INTO activity_log (org_id, actor_id, entity, entity_id, action)"
        " VALUES (:org, :actor, :entity, :id, :action)"
    )
    try:
        with engine.begin() as conn:
            conn.execute(sa.text("SET LOCAL session_replication_role = replica"))
            for action in ("create", "revoke", "purge"):
                conn.execute(
                    log,
                    {
                        "org": org,
                        "actor": person,
                        "entity": "payment_connector",
                        "id": purged,
                        "action": action,
                    },
                )
            for name, (issued, due, connector, _) in ROWS.items():
                conn.execute(
                    sa.text(
                        "INSERT INTO invoices (id, org_id, client_tag_id, year, issued_at,"
                        " document_date, payment_due_date, version, updated_at)"
                        " VALUES (:id, :org, gen_random_uuid(), 2026,"
                        " CAST(:issued AS timestamptz), CAST(:issued AS date),"
                        " CAST(:due AS date), 7, '2026-08-01 10:00+00')"
                    ),
                    {
                        "id": ids[name],
                        "org": org,
                        "issued": "2026-07-01" if issued else None,
                        "due": due,
                    },
                )
                # A person's later edit does not make a document theirs, nor
                # does a connector's (a payment recorded) make it a connector's.
                writers = (purged, person) if connector else (person, purged)
                for action, actor in zip(("create_draft", "update_draft"), writers, strict=True):
                    conn.execute(
                        log,
                        {
                            "org": org,
                            "actor": actor,
                            "entity": "invoice",
                            "id": ids[name],
                            "action": action,
                        },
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


def filed(days: int | None) -> str:
    stated = "" if days is None else f"<GiorniTerminiPagamento>{days}</GiorniTerminiPagamento>"
    return f"<x><DettaglioPagamento>{stated}<ImportoPagamento/></DettaglioPagamento></x>"


#: name -> (issued, has a due date, frozen XML, own days, client has terms,
#: days stated after, days recorded after). The client's terms are 60 today
#: and the issuer's 90, so a value taken from them in place of the filed one
#: shows.
STATED: dict[str, tuple[bool, bool, str | None, int | None, bool, int | None, int | None]] = {
    "filed with a date and days": (True, True, filed(30), None, True, 30, 30),
    "filed with zero days": (True, True, filed(0), None, True, 0, 0),
    "filed with a date alone": (True, True, filed(None), None, True, None, None),
    "filed with days and no date": (True, False, filed(30), None, True, 30, 30),
    # Nothing filed: what the release before would have sent again.
    "sent back, own days": (True, True, None, 15, True, 15, 15),
    "sent back, client's": (True, True, None, None, True, 60, 60),
    "sent back, issuer's": (True, True, None, None, False, 90, 90),
    "sent back, no payment block": (True, False, None, None, True, None, None),
    "draft with its own days": (False, True, None, 15, True, None, 15),
    "draft": (False, False, None, None, True, None, None),
}


def test_each_issued_invoice_keeps_the_days_it_stated(own_migrated_database: str) -> None:
    cfg = Config(CFG)
    command.downgrade(cfg, BEFORE)
    engine = sa.create_engine(own_migrated_database)
    ids = {name: uuid.uuid4() for name in STATED}
    org, with_terms, without = (uuid.uuid4() for _ in range(3))
    try:
        with engine.begin() as conn:
            conn.execute(sa.text("SET LOCAL session_replication_role = replica"))
            conn.execute(
                sa.text(
                    "INSERT INTO issuer_profiles"
                    " (id, org_id, label, is_default, default_payment_terms_days)"
                    " VALUES (gen_random_uuid(), :org, 'P', true, 90)"
                ),
                {"org": org},
            )
            conn.execute(
                sa.text(
                    "INSERT INTO client_profile"
                    " (org_id, tag_id, legal_name, default_payment_terms_days)"
                    " VALUES (:org, :a, 'A', 60),"
                    " (:org, :b, 'B', NULL)"
                ),
                {"org": org, "a": with_terms, "b": without},
            )
            for name, (issued, dated, xml, own, client_terms, _, _) in STATED.items():
                conn.execute(
                    sa.text(
                        "INSERT INTO invoices (id, org_id, client_tag_id, year, issued_at,"
                        " document_date, payment_due_date, payment_terms_days, xml, version,"
                        " updated_at) VALUES (:id, :org, :tag, 2026,"
                        " CAST(:issued AS timestamptz), CAST(:issued AS date),"
                        " CAST(:due AS date), :own, :xml, 7, '2026-08-01 10:00+00')"
                    ),
                    {
                        "id": ids[name],
                        "org": org,
                        "tag": with_terms if client_terms else without,
                        "issued": "2026-07-01" if issued else None,
                        "due": "2026-07-31" if dated else None,
                        "own": own,
                        "xml": xml,
                    },
                )
            before = conn.execute(sa.text(_KEPT)).all()
        command.upgrade(cfg, AFTER)
        with engine.connect() as conn:
            assert conn.execute(sa.text(_KEPT)).all() == before
            stored = {
                row.id: (row.stated_terms_days, row.payment_terms_days)
                for row in conn.execute(
                    sa.text("SELECT id, stated_terms_days, payment_terms_days FROM invoices")
                )
            }
        assert {name: stored[ids[name]] for name in STATED} == {
            name: row[5:] for name, row in STATED.items()
        }

        with (
            pytest.raises(sa.exc.IntegrityError, match="stated_terms_days_when_issued"),
            engine.begin() as conn,
        ):
            conn.execute(
                sa.text("UPDATE invoices SET stated_terms_days = 15 WHERE id = :id"),
                {"id": ids["draft"]},
            )

        command.downgrade(cfg, BEFORE)
        with engine.connect() as conn:
            assert conn.execute(sa.text(_KEPT)).all() == before
    finally:
        engine.dispose()
