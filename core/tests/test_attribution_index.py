"""``attribution.writes_by_workers`` reads by index, measured with EXPLAIN on
PostgreSQL (task 06283377, migration 0079).

The data is shaped like a workspace's: most of the activity log and of the
revisions name no worker (a person's writes, the server's, everything
written before migration 0079), the rest is spread over many workers, and
another workspace writes alongside. The sessions row asks for two workers
over the last day. What is asserted is what the plan reads, not how long it
took: both tables are reached through the partial indexes of migration 0079,
and the rows read from each are bounded by what those two workers wrote,
not by the size of the tables.

Seen failing (2026-12-09, PostgreSQL 16): with the two indexes dropped
before the read, the plan reaches the tables through neither of them (the
indexes it picks instead are on the workspace or the entity), and
``test_the_writes_of_two_workers_are_read_by_index`` fails on the first
assertion.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy import text

from mycelium_core.db import admin_session, tenant_session
from mycelium_core.services import attribution
from mycelium_core.services.auth import signup


@pytest.fixture
def owner() -> Iterator[sa.Engine]:
    engine = sa.create_engine(os.environ["MYCELIUM_DATABASE_URL_SYNC"], future=True)
    try:
        yield engine
    finally:
        engine.dispose()


async def _org(name: str) -> tuple[uuid.UUID, uuid.UUID]:
    async with admin_session() as s:
        email = f"{uuid.uuid4().hex[:10]}@example.test"
        a = await signup(s, email=email, password="pw-strong-123", org_name=name)
    return a.org_id, a.user_id


def _seed(owner: sa.Engine, org: uuid.UUID, user: uuid.UUID, workers: list[uuid.UUID]) -> None:
    """200,000 log rows with no worker, 20,000 over the workers; 30,000
    revisions with none, 10,000 over the workers; spread over 30 days.
    Inserted as the owner with triggers off, so the worker is the one
    written here rather than the session's."""
    with owner.begin() as c:
        c.execute(text("SET LOCAL session_replication_role = replica"))
        c.execute(
            text(
                "INSERT INTO activity_log (org_id, actor_id, entity, entity_id, action, ts,"
                " actor_kind, worker_id)"
                " SELECT :o, :u, (ARRAY['task', 'note', 'memory_blob', 'tag'])[1 + i % 4],"
                "        gen_random_uuid(), 'update',"
                "        now() - (i % 43200) * interval '1 minute', 'mcp_token',"
                "        CASE WHEN i % 11 = 0 THEN (CAST(:w AS uuid[]))[1 + i % :n] END"
                "   FROM generate_series(1, 220000) AS i"
            ),
            {"o": org, "u": user, "w": workers, "n": len(workers)},
        )
        c.execute(
            text(
                "INSERT INTO entity_revision (org_id, entity_kind, entity_id, snapshot, channel,"
                " actor_id, actor_kind, version_from, version_to, started_at, last_edit_at,"
                " sealed_at, worker_id)"
                " SELECT :o, (ARRAY['task', 'note'])[1 + i % 2], gen_random_uuid(), '{}', 'mcp',"
                "        :u, 'mcp_token', 1, 1, t, t, t,"
                "        CASE WHEN i % 4 = 0 THEN (CAST(:w AS uuid[]))[1 + i % :n] END"
                "   FROM generate_series(1, 40000) AS i,"
                "        LATERAL (SELECT now() - (i % 43200) * interval '1 minute' AS t) AS x"
            ),
            {"o": org, "u": user, "w": workers, "n": len(workers)},
        )
        c.execute(text("ANALYZE activity_log"))
        c.execute(text("ANALYZE entity_revision"))


def _scans(plan: dict[str, Any], relation: str) -> list[dict[str, Any]]:
    found = [plan] if plan.get("Relation Name") == relation else []
    for child in plan.get("Plans", []):
        found += _scans(child, relation)
    return found


def _indexes(plan: dict[str, Any]) -> set[str]:
    found = {plan["Index Name"]} if "Index Name" in plan else set()
    for child in plan.get("Plans", []):
        found |= _indexes(child)
    return found


def _rows_read(scan: dict[str, Any]) -> int:
    rows = scan.get("Actual Rows", 0) + scan.get("Rows Removed by Filter", 0)
    rows += scan.get("Rows Removed by Index Recheck", 0)
    return int(rows * scan.get("Actual Loops", 1))


async def test_the_writes_of_two_workers_are_read_by_index(owner: sa.Engine) -> None:
    org, user = await _org("ATTRIB-SCALE")
    other_org, other_user = await _org("ATTRIB-OTHER")
    workers = [uuid.uuid4() for _ in range(200)]
    _seed(owner, org, user, workers)
    _seed(owner, other_org, other_user, [uuid.uuid4() for _ in range(50)])
    asked = workers[:2]
    since = dt.datetime.now(dt.UTC) - dt.timedelta(days=1)

    async with tenant_session(str(org), str(user)) as s:
        raw = (
            await s.execute(
                text("EXPLAIN (ANALYZE, FORMAT JSON) " + attribution._WRITES.text),
                {"workers": asked, "since": since},
            )
        ).scalar_one()
        plan = (json.loads(raw) if isinstance(raw, str) else raw)[0]["Plan"]
        found = await attribution.writes_by_workers(s, asked, since)

    log_scans = _scans(plan, "activity_log")
    rev_scans = _scans(plan, "entity_revision")
    # A bitmap heap scan names its relation and its child the index, so the
    # indexes are read from the whole plan and the scans of each relation
    # must not be sequential.
    assert {"ix_activity_log_worker_ts", "ix_entity_revision_worker_edit"} <= _indexes(plan)
    assert all(x["Node Type"] != "Seq Scan" for x in log_scans + rev_scans), log_scans + rev_scans
    # Two of 200 workers over one day of 30: tens of rows each, not the
    # 220,000 and 40,000 of the tables.
    assert sum(_rows_read(x) for x in log_scans) < 500
    assert sum(_rows_read(x) for x in rev_scans) < 500
    assert found and {w.worker_id for w in found} <= set(asked)
