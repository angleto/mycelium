"""Adversarial verification of migration 0064 (task fcdd05c4), by a verifier
that did not write it: the real alembic steps, on a database of the test's
own holding the rows the old code could store. Observed on 1bb4dd4f: see
each test's docstring."""

from __future__ import annotations

import sys
import uuid
from pathlib import Path

import sqlalchemy as sa
from alembic import command
from alembic.config import Config

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _cfg() -> Config:
    return Config(str(ROOT / "core" / "alembic.ini"))


def _user(conn: sa.Connection) -> uuid.UUID:
    u = uuid.uuid4()
    conn.execute(
        sa.text("INSERT INTO users (id, email, password_hash) VALUES (:u, :e, 'x')"),
        {"u": u, "e": f"{u.hex[:10]}@example.test"},
    )
    return u


def _org(conn: sa.Connection) -> uuid.UUID:
    o = uuid.uuid4()
    conn.execute(sa.text("INSERT INTO organizations (id, name) VALUES (:o, 'm')"), {"o": o})
    return o


def _sub(conn: sa.Connection, org: uuid.UUID, user: uuid.UUID, ep: str, at: str) -> None:
    conn.execute(
        sa.text(
            "INSERT INTO push_subscriptions (id, org_id, user_id, endpoint, p256dh, auth,"
            " created_at, updated_at) VALUES (gen_random_uuid(), :o, :u, :e, 'k', 'a',"
            " CAST(:t AS timestamptz), CAST(:t AS timestamptz))"
        ),
        {"o": org, "u": user, "e": ep, "t": at},
    )


def test_0064_upgrade_and_downgrade_on_rows_the_old_code_stored(
    own_migrated_database: str,
) -> None:
    """Observed on 1bb4dd4f: GREEN. The not-https row and the later
    registrant of a shared endpoint are deleted; a person's device held in
    two workspaces is kept in both under one owner; downgrade restores
    ``target`` from the proved sources and drops the owner table; a second
    upgrade succeeds."""
    engine = sa.create_engine(own_migrated_database, future=True)
    try:
        command.downgrade(_cfg(), "0063")
        with engine.begin() as conn:
            a, b = _user(conn), _user(conn)
            o1, o2 = _org(conn), _org(conn)
            for o, u in ((o1, a), (o1, b), (o2, a), (o2, b)):
                conn.execute(
                    sa.text(
                        "INSERT INTO memberships (org_id, user_id, role) VALUES (:o, :u, 'member')"
                    ),
                    {"o": o, "u": u},
                )
            _sub(conn, o1, a, "http://169.254.169.254/latest/bare_cli", "2026-01-01")
            _sub(conn, o1, a, "https://fcm.googleapis.com/fcm/send/shared", "2026-01-02")
            _sub(conn, o2, b, "https://fcm.googleapis.com/fcm/send/shared", "2026-01-03")
            _sub(conn, o1, a, "https://fcm.googleapis.com/fcm/send/mine", "2026-01-04")
            _sub(conn, o2, a, "https://fcm.googleapis.com/fcm/send/mine", "2026-01-05")
            # B registered first in o2, A later in o1: the earliest wins.
            _sub(conn, o2, b, "https://fcm.googleapis.com/fcm/send/b-first", "2026-01-01")
            _sub(conn, o1, a, "https://fcm.googleapis.com/fcm/send/b-first", "2026-01-06")
            conn.execute(
                sa.text(
                    "INSERT INTO notification_prefs (org_id, user_id, channel, enabled, target)"
                    " VALUES (:o, :u, 'email', true, 'attacker@evil.test')"
                ),
                {"o": o1, "u": a},
            )
        command.upgrade(_cfg(), "0064")
        with engine.connect() as conn:
            subs = sorted(
                (r[0].rsplit("/", 1)[1], r[1], r[2])
                for r in conn.execute(
                    sa.text(
                        "SELECT endpoint, org_id, user_id FROM push_subscriptions"
                        " WHERE user_id IN (:a, :b)"
                    ),
                    {"a": a, "b": b},
                )
            )
            owners = dict(
                (r[0].rsplit("/", 1)[1], r[1])
                for r in conn.execute(
                    sa.text(
                        "SELECT endpoint, user_id FROM push_endpoint_owners"
                        " WHERE user_id IN (:a, :b)"
                    ),
                    {"a": a, "b": b},
                )
            )
            has_target = conn.execute(
                sa.text(
                    "SELECT count(*) FROM information_schema.columns"
                    " WHERE table_name = 'notification_prefs' AND column_name = 'target'"
                )
            ).scalar_one()
        assert subs == sorted(
            [
                ("b-first", o2, b),
                ("mine", o1, a),
                ("mine", o2, a),
                ("shared", o1, a),
            ]
        )
        assert owners == {"b-first": b, "mine": a, "shared": a}
        assert has_target == 0

        command.downgrade(_cfg(), "0063")
        with engine.connect() as conn:
            target = conn.execute(
                sa.text(
                    "SELECT p.target, u.email FROM notification_prefs p JOIN users u"
                    " ON u.id = p.user_id WHERE p.org_id = :o AND p.user_id = :a"
                ),
                {"o": o1, "a": a},
            ).one()
            owner_table = conn.execute(
                sa.text("SELECT to_regclass('push_endpoint_owners') IS NOT NULL")
            ).scalar_one()
            kept = conn.execute(
                sa.text("SELECT count(*) FROM push_subscriptions WHERE user_id IN (:a, :b)"),
                {"a": a, "b": b},
            ).scalar_one()
        # The destination restored is the account address, not the one an
        # attacker wrote before 0064.
        assert target[0] == target[1]
        assert owner_table is False
        assert kept == 4
        command.upgrade(_cfg(), "head")
    finally:
        engine.dispose()
