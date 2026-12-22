"""Third independent check of task fcdd05c4, on 582c34aa: what the database
leaves of a person's devices once the account or a workspace is deleted. The
foreign key from a subscription to its endpoint's owner has no cascade, so a
deletion that reached the owner row first would be refused, or leave it."""

from __future__ import annotations

import uuid

import sqlalchemy as sa
from test_verify_fcdd05c4_migration import (  # type: ignore[import-not-found]
    _org,
    _user,
)


def _device(conn: sa.Connection, org: uuid.UUID, user: uuid.UUID, ep: str) -> None:
    conn.execute(
        sa.text(
            "INSERT INTO push_endpoint_owners (endpoint, user_id) VALUES (:e, :u)"
            " ON CONFLICT DO NOTHING"
        ),
        {"e": ep, "u": user},
    )
    conn.execute(
        sa.text(
            "INSERT INTO push_subscriptions (id, org_id, user_id, endpoint, endpoint_key,"
            " p256dh, auth) VALUES (gen_random_uuid(), :o, :u, :e, :e, 'k', 'a')"
        ),
        {"o": org, "u": user, "e": ep},
    )


def _left(conn: sa.Connection, table: str) -> set[uuid.UUID]:
    return set(conn.execute(sa.text(f"SELECT user_id FROM {table}")).scalars())  # noqa: S608 -- a constant of this file


def test_an_account_or_a_workspace_deleted_takes_its_devices_with_it(
    own_migrated_database: str,
) -> None:
    engine = sa.create_engine(own_migrated_database, future=True)
    base = "https://fcm.googleapis.com/fcm/send/"
    try:
        with engine.begin() as conn:
            a, b = _user(conn), _user(conn)
            o1, o2 = _org(conn), _org(conn)
            _device(conn, o1, a, base + "a")
            _device(conn, o2, a, base + "a")
            _device(conn, o1, b, base + "b")
        with engine.begin() as conn:
            conn.execute(sa.text("DELETE FROM users WHERE id = :u"), {"u": a})
        with engine.connect() as conn:
            assert _left(conn, "push_subscriptions") == {b}
            assert _left(conn, "push_endpoint_owners") == {b}
        with engine.begin() as conn:
            conn.execute(sa.text("DELETE FROM organizations WHERE id = :o"), {"o": o1})
        with engine.connect() as conn:
            assert _left(conn, "push_subscriptions") == set()
            assert _left(conn, "push_endpoint_owners") == set()
    finally:
        engine.dispose()
