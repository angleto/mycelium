"""Migration 0064 on rows the old rules let anyone store: an endpoint that is
not https, one endpoint held by two people in two workspaces, and one
endpoint written in several spellings. The URL each kept row stores is the
one it was registered with; only its key is computed.

The steps the migration runs are run here on planted rows, inside a
transaction that drops the new constraints first (the rows could not exist
otherwise) and is rolled back at the end.
"""

from __future__ import annotations

import datetime as dt
import importlib.util
import uuid
from pathlib import Path
from types import ModuleType

import sqlalchemy as sa

from mycelium_core.config import get_settings
from mycelium_core.db import admin_session
from mycelium_core.services.auth import signup

_ROOT = Path(__file__).resolve().parents[2]

Planted = tuple[uuid.UUID, uuid.UUID, str, dt.datetime]


def _migration() -> ModuleType:
    path = next((_ROOT / "core" / "migrations" / "versions").glob("0064_*.py"))
    spec = importlib.util.spec_from_file_location("m0064", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


async def _person() -> tuple[uuid.UUID, uuid.UUID]:
    async with admin_session() as s:
        r = await signup(
            s, email=f"{uuid.uuid4().hex[:10]}@example.test", password="pw-strong-123", org_name="M"
        )
    return r.org_id, r.user_id


def _migrate(
    planted: list[Planted], users: list[uuid.UUID]
) -> tuple[list[tuple[uuid.UUID, str, str, uuid.UUID]], dict[str, uuid.UUID]]:
    """Plant the rows, run the migration's data steps, and read back the
    subscriptions (org, endpoint, key, user) and owners (key: user) of
    ``users``."""
    m = _migration()
    engine = sa.create_engine(get_settings().database_url_sync)
    try:
        with engine.connect() as conn:
            tx = conn.begin()
            try:
                conn.execute(
                    sa.text(
                        "ALTER TABLE push_subscriptions "
                        "DROP CONSTRAINT fk_push_subscriptions_endpoint_owner, "
                        "DROP CONSTRAINT ck_push_subscriptions_endpoint_key_canonical, "
                        "DROP CONSTRAINT ck_push_subscriptions_endpoint_https, "
                        "ALTER COLUMN endpoint_key DROP NOT NULL"
                    )
                )
                for org, user, ep, at in planted:
                    conn.execute(
                        sa.text(
                            "INSERT INTO push_subscriptions "
                            "(id, org_id, user_id, endpoint, p256dh, auth, created_at) "
                            "VALUES (gen_random_uuid(), :o, :u, :e, 'k', 'a', :t)"
                        ),
                        {"o": org, "u": user, "e": ep, "t": at},
                    )
                m.key_endpoints(conn)
                for statement in m.STATEMENTS:
                    conn.execute(sa.text(statement))
                subs = conn.execute(
                    sa.text(
                        "SELECT org_id, endpoint, endpoint_key, user_id FROM push_subscriptions "
                        "WHERE user_id = ANY(:u)"
                    ),
                    {"u": users},
                ).all()
                owners = conn.execute(
                    sa.text(
                        "SELECT endpoint, user_id FROM push_endpoint_owners WHERE user_id = ANY(:u)"
                    ),
                    {"u": users},
                ).all()
            finally:
                tx.rollback()
    finally:
        engine.dispose()
    return sorted((o, e, k, u) for o, e, k, u in subs), {e: u for e, u in owners}


def _at(day: int) -> dt.datetime:
    return dt.datetime(2026, 1, day, tzinfo=dt.UTC)


async def test_rows_that_break_the_rules_are_removed_and_each_endpoint_gets_one_owner() -> None:
    org_a, a = await _person()
    org_b, b = await _person()
    shared = f"https://fcm.googleapis.com/fcm/send/{uuid.uuid4().hex}"
    own_b = f"https://fcm.googleapis.com/fcm/send/{uuid.uuid4().hex}"
    metadata = f"http://169.254.169.254/latest/{uuid.uuid4().hex}"
    subs, owners = _migrate(
        [
            (org_a, a, shared, _at(1)),
            (org_b, b, shared, _at(20)),
            (org_b, b, own_b, _at(20)),
            (org_a, a, metadata, _at(1)),
        ],
        [a, b],
    )
    assert subs == sorted([(org_a, shared, shared, a), (org_b, own_b, own_b, b)])
    assert owners == {shared: a, own_b: b}


async def test_spellings_of_one_endpoint_become_one_and_the_earliest_row_is_kept() -> None:
    """Step 1 keys every row and deletes the rows that have no key; step 2
    keeps a workspace's earliest row where two spellings meet; step 3 gives
    the key to its earliest registrant everywhere. No URL is rewritten."""
    org_a, a = await _person()
    org_b, b = await _person()
    token = uuid.uuid4().hex
    canonical = f"https://fcm.googleapis.com/fcm/send/{token}"
    other = f"https://fcm.googleapis.com/fcm/send/{uuid.uuid4().hex}"
    subs, owners = _migrate(
        [
            # One workspace, two people, two spellings: A registered first.
            (org_a, a, f"HTTPS://FCM.googleapis.com/fcm/send/{token}", _at(1)),
            (org_a, b, f"https://fcm.googleapis.com:443/fcm/send/{token}", _at(2)),
            # A's same device in A's second workspace, a third spelling: kept.
            (org_b, a, f"https://fcm.googleapis.com/fcm/send/{token}?", _at(3)),
            # Same person, same workspace, two spellings: the earliest stays.
            (org_b, b, other.replace("/send/", "/%73end/"), _at(4)),
            (org_b, b, other + "#", _at(5)),
            # A spelling with no single reading: deleted.
            (org_b, b, canonical.replace("/send/", "/send//"), _at(6)),
            (org_b, b, canonical + "#frag", _at(6)),
        ],
        [a, b],
    )
    assert subs == sorted(
        [
            (org_a, f"HTTPS://FCM.googleapis.com/fcm/send/{token}", canonical, a),
            (org_b, f"https://fcm.googleapis.com/fcm/send/{token}?", canonical, a),
            (org_b, other.replace("/send/", "/%73end/"), other, b),
        ]
    )
    assert owners == {canonical: a, other: b}
