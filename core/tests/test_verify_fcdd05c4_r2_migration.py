"""Second-round adversarial verification of migration 0111 as modified in
place on 992b06fa (task fcdd05c4): rows the old code could store, including
spellings of one device that collide on the new key, and endpoints that have
no key at all, through the real upgrade, downgrade and upgrade again."""

from __future__ import annotations

import uuid

import sqlalchemy as sa
from alembic import command
from test_verify_fcdd05c4_migration import (  # type: ignore[import-not-found]
    _cfg,
    _org,
    _sub,
    _user,
)

from mycelium_core.push_endpoints import canonical_endpoint

F = "https://fcm.googleapis.com/fcm/send/"


def test_r2_0111_collisions_and_keyless_rows(own_migrated_database: str) -> None:
    """Observed on 992b06fa: GREEN. Within a workspace and across
    workspaces the earliest spelling of a device is kept with its owner;
    rows with no key (double slash, two query pairs, non-ASCII path, a host
    that is no push service) are deleted; ``endpoint`` is never rewritten and every key is the
    function's; downgrade and a second upgrade succeed on what is left. Kept
    by design and recorded in the report: a row ending in an empty fragment,
    which the send refuses. The row on a host that is no push service was
    kept at 992b06fa and is deleted since each service has its own grammar
    (38a3f0d8): this expectation moved with that stricter rule."""
    engine = sa.create_engine(own_migrated_database, future=True)
    tag = uuid.uuid4().hex[:6]
    try:
        command.downgrade(_cfg(), "0110")
        with engine.begin() as conn:
            a, b = _user(conn), _user(conn)
            o1, o2 = _org(conn), _org(conn)
            rows = [
                # same workspace, two people, two spellings: B was first
                (o1, b, f"https://FCM.googleapis.com/fcm/send/coll{tag}", "2026-01-01"),
                (o1, a, f"{F}coll{tag}", "2026-01-02"),
                # same person, same workspace, two spellings
                (o2, a, f"https://fcm.googleapis.com:443/fcm/send/self{tag}", "2026-01-01"),
                (o2, a, f"{F}self{tag}", "2026-01-02"),
                # across workspaces, percent-encoding: A first
                (o1, a, f"{F}cross%3a{tag}", "2026-01-01"),
                (o2, b, f"{F}cross:{tag}", "2026-01-02"),
                # no key
                (o1, a, f"https://fcm.googleapis.com/fcm//send/dbl{tag}", "2026-01-01"),
                (o1, a, f"{F}q{tag}?a=1&b=2", "2026-01-01"),
                (o1, a, f"{F}ué{tag}", "2026-01-01"),
                (o1, a, f"https://evil.example/x{tag}", "2026-01-01"),
                # a key, but nothing the send would contact
                (o1, a, f"{F}frag{tag}#", "2026-01-01"),
                (o1, a, f"HTTPS://fcm.googleapis.com/fcm/send/upper{tag}", "2026-01-01"),
            ]
            for o, u, ep, at in rows:
                _sub(conn, o, u, ep, at)
        command.upgrade(_cfg(), "0111")
        with engine.connect() as conn:
            subs = conn.execute(
                sa.text(
                    "SELECT org_id, user_id, endpoint, endpoint_key FROM push_subscriptions"
                    " WHERE user_id IN (:a, :b)"
                ),
                {"a": a, "b": b},
            ).all()
            owners = dict(
                conn.execute(
                    sa.text(
                        "SELECT endpoint, user_id FROM push_endpoint_owners"
                        " WHERE user_id IN (:a, :b)"
                    ),
                    {"a": a, "b": b},
                ).all()
            )
        planted = {ep for _, _, ep, _ in rows}
        kept = {(o, u, ep) for o, u, ep, _ in subs}
        assert all(ep in planted for _, _, ep in kept)  # never rewritten
        assert all(key == canonical_endpoint(ep) for _, _, ep, key in subs)
        assert kept == {
            (o1, b, f"https://FCM.googleapis.com/fcm/send/coll{tag}"),
            (o2, a, f"https://fcm.googleapis.com:443/fcm/send/self{tag}"),
            (o1, a, f"{F}cross%3a{tag}"),
            (o1, a, f"{F}frag{tag}#"),
            (o1, a, f"HTTPS://fcm.googleapis.com/fcm/send/upper{tag}"),
        }
        assert owners[f"{F}coll{tag}"] == b
        assert owners[f"{F}self{tag}"] == a
        assert owners[f"{F}cross:{tag}"] == a
        command.downgrade(_cfg(), "0110")
        with engine.connect() as conn:
            left = conn.execute(
                sa.text("SELECT count(*) FROM push_subscriptions WHERE user_id IN (:a, :b)"),
                {"a": a, "b": b},
            ).scalar_one()
        assert left == len(kept)
        command.upgrade(_cfg(), "head")
    finally:
        engine.dispose()
