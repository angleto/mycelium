"""Migration 0138 on memories that merges touched before it (task 5e0b8329).

Their replaced texts are gone; what the activity log says of the last merge is
written on the memory, so that a text a later write put there is not dated and
signed as the first one.
"""

from __future__ import annotations

import uuid
from pathlib import Path

import sqlalchemy as sa
from alembic import command
from alembic.config import Config

CFG = str(Path(__file__).resolve().parents[1] / "alembic.ini")
BEFORE = "0137"
_DAY = "2026-10-0{} 10:00+00"


def test_a_memory_merged_before_says_when_its_text_was_written(
    own_migrated_database: str,
) -> None:
    cfg = Config(CFG)
    command.downgrade(cfg, BEFORE)
    engine = sa.create_engine(own_migrated_database)
    merged, untouched, elsewhere = (uuid.uuid4() for _ in range(3))
    org, other_org, worker = (uuid.uuid4() for _ in range(3))
    try:
        with engine.begin() as c:
            c.execute(sa.text("SET LOCAL session_replication_role = replica"))
            for blob, home in ((merged, org), (untouched, org), (elsewhere, other_org)):
                c.execute(
                    sa.text(
                        "INSERT INTO memory_blobs (id, org_id, namespace, text, created_at)"
                        " VALUES (:id, :org, 'note', 'x', CAST(:at AS timestamptz))"
                    ),
                    {"id": blob, "org": home, "at": _DAY.format(1)},
                )
            for blob, action, day, by in (
                (merged, "deduplicate", 2, None),
                (merged, "deduplicate", 4, worker),
                (merged, "set_reach", 5, None),
                (untouched, "write", 1, worker),
            ):
                c.execute(
                    sa.text(
                        "INSERT INTO activity_log"
                        " (org_id, entity, entity_id, action, ts, worker_id)"
                        " VALUES (:org, 'memory_blob', :id, :action,"
                        " CAST(:at AS timestamptz), :by)"
                    ),
                    {"org": org, "id": blob, "action": action, "at": _DAY.format(day), "by": by},
                )
        command.upgrade(cfg, "head")
        with engine.connect() as c:
            said = {
                r.id: (r.day, r.text_worker_id, r.text_written_by)
                for r in c.execute(
                    sa.text(
                        "SELECT id, text_worker_id, text_written_by,"
                        " to_char(text_written_at AT TIME ZONE 'UTC', 'YYYY-MM-DD') AS day"
                        " FROM memory_blobs WHERE id = ANY(:ids)"
                    ),
                    {"ids": [merged, untouched, elsewhere]},
                )
            }
    finally:
        engine.dispose()
    assert said == {
        merged: ("2026-10-04", worker, None),
        untouched: (None, None, None),
        elsewhere: (None, None, None),
    }
