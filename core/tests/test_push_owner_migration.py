"""Migration 0064 on rows the old rules let anyone store: an endpoint that is
not https, and one endpoint held by two people in two workspaces.

The statements the migration runs are run here on planted rows, inside a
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


async def test_rows_that_break_the_rules_are_removed_and_each_endpoint_gets_one_owner() -> None:
    m = _migration()
    org_a, a = await _person()
    org_b, b = await _person()
    shared = f"https://fcm.googleapis.com/fcm/send/{uuid.uuid4().hex}"
    own_b = f"https://fcm.googleapis.com/fcm/send/{uuid.uuid4().hex}"
    metadata = f"http://169.254.169.254/latest/{uuid.uuid4().hex}"
    early = dt.datetime(2026, 1, 1, tzinfo=dt.UTC)
    late = dt.datetime(2026, 6, 1, tzinfo=dt.UTC)
    engine = sa.create_engine(get_settings().database_url_sync)
    try:
        with engine.connect() as conn:
            tx = conn.begin()
            try:
                conn.execute(
                    sa.text(
                        "ALTER TABLE push_subscriptions "
                        "DROP CONSTRAINT fk_push_subscriptions_endpoint_owner, "
                        "DROP CONSTRAINT ck_push_subscriptions_ck_push_subscriptions_endpoint_https"
                    )
                )
                for org, user, ep, at in (
                    (org_a, a, shared, early),
                    (org_b, b, shared, late),
                    (org_b, b, own_b, late),
                    (org_a, a, metadata, early),
                ):
                    conn.execute(
                        sa.text(
                            "INSERT INTO push_subscriptions "
                            "(id, org_id, user_id, endpoint, p256dh, auth, created_at) "
                            "VALUES (gen_random_uuid(), :o, :u, :e, 'k', 'a', :t)"
                        ),
                        {"o": org, "u": user, "e": ep, "t": at},
                    )
                for statement in m.STATEMENTS:
                    conn.execute(sa.text(statement))
                subs = conn.execute(
                    sa.text(
                        "SELECT endpoint, user_id FROM push_subscriptions "
                        "WHERE user_id IN (:a, :b) ORDER BY endpoint"
                    ),
                    {"a": a, "b": b},
                ).all()
                owners = dict(
                    conn.execute(
                        sa.text(
                            "SELECT endpoint, user_id FROM push_endpoint_owners "
                            "WHERE endpoint IN (:s, :o, :m)"
                        ),
                        {"s": shared, "o": own_b, "m": metadata},
                    ).all()
                )
            finally:
                tx.rollback()
    finally:
        engine.dispose()
    assert sorted((e, u) for e, u in subs) == sorted([(shared, a), (own_b, b)])
    assert owners == {shared: a, own_b: b}
