"""Migration 0139 there and back (task 23608528): the counters stay in the
table with their values, for the version before it, which still serves while the
new pods arrive, and the way back leaves nothing that version cannot read.
"""

from __future__ import annotations

import datetime as dt
import uuid
from decimal import Decimal
from pathlib import Path

import sqlalchemy as sa
from alembic import command
from alembic.config import Config

CFG = str(Path(__file__).resolve().parents[1] / "alembic.ini")
BEFORE = "0138"
_COUNTERS = {"access_count", "access_score", "last_accessed_at", "tier"}


def _columns(engine: sa.Engine) -> set[str]:
    return {c["name"] for c in sa.inspect(engine).get_columns("memory_blobs")}


def test_the_counters_stay_and_the_way_back_leaves_no_citation_of_a_memory(
    own_migrated_database: str,
) -> None:
    cfg = Config(CFG)
    engine = sa.create_engine(own_migrated_database)
    org, blob, note, source = (uuid.uuid4() for _ in range(4))
    seen_at = dt.datetime(2026, 12, 20, 12, 34, 56, tzinfo=dt.UTC)
    expected_counters = (7, Decimal("1.500000"), seen_at, "cold")
    select_counters = sa.text(
        "SELECT access_count, access_score, last_accessed_at, tier FROM memory_blobs WHERE id = :b"
    )
    try:
        command.downgrade(cfg, BEFORE)
        assert _columns(engine) >= _COUNTERS
        with engine.begin() as c:
            c.execute(sa.text("SET LOCAL session_replication_role = replica"))
            c.execute(
                sa.text(
                    "INSERT INTO memory_blobs (id, org_id, namespace, text, access_count,"
                    " access_score, last_accessed_at, tier)"
                    " VALUES (:id, :org, 'note', 'x', :count, :score, :seen, :tier)"
                ),
                {
                    "id": blob,
                    "org": org,
                    "count": expected_counters[0],
                    "score": expected_counters[1],
                    "seen": expected_counters[2],
                    "tier": expected_counters[3],
                },
            )
        command.upgrade(cfg, "0139")
        assert _columns(engine) >= _COUNTERS
        with engine.connect() as c:
            assert tuple(c.execute(select_counters, {"b": blob}).one()) == expected_counters
        with engine.begin() as c:
            c.execute(sa.text("SET LOCAL session_replication_role = replica"))
            c.execute(
                sa.text(
                    "INSERT INTO memory_exposure (org_id, blob_id, event) VALUES (:o, :b, 'opened')"
                ),
                {"o": org, "b": blob},
            )
            for ordinal, (kind, target) in enumerate((("memory", blob), ("note", note))):
                c.execute(
                    sa.text(
                        "INSERT INTO body_reference (org_id, source_id, token, syntax,"
                        " ordinal, status, target_kind, target_id)"
                        " VALUES (:o, :s, :token, 'at', :n, 'resolved', :kind, :target)"
                    ),
                    {
                        "o": org,
                        "s": source,
                        "token": str(target)[:8],
                        "n": ordinal,
                        "kind": kind,
                        "target": target,
                    },
                )
        command.downgrade(cfg, BEFORE)
        with engine.connect() as c:
            cited = c.execute(
                sa.text(
                    "SELECT status, target_kind, target_id FROM body_reference"
                    " WHERE source_id = :s ORDER BY ordinal"
                ),
                {"s": source},
            ).all()
            counted = c.execute(
                sa.text(
                    "SELECT text, access_count, access_score, last_accessed_at, tier"
                    " FROM memory_blobs WHERE id = :b"
                ),
                {"b": blob},
            ).one()
        assert "memory_exposure" not in sa.inspect(engine).get_table_names()
        assert [tuple(r) for r in cited] == [
            ("dangling", None, None),
            ("resolved", "note", note),
        ]
        assert tuple(counted) == ("x", *expected_counters)
        command.upgrade(cfg, "0139")
        assert _columns(engine) >= _COUNTERS
        with engine.connect() as c:
            assert tuple(c.execute(select_counters, {"b": blob}).one()) == expected_counters
    finally:
        engine.dispose()
