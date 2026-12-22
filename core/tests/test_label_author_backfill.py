"""The migration that adds the author of a revision label backfills it (task 160c6565).

Every label that exists when the migration runs becomes ``model``, except the
two fixed texts ``migrate_references`` writes, which become ``system``; a
revision with no label keeps no author. The limit is the migration's own: a
person's label written before it reads ``model``.

Observed failing on 2026-12-21 before the migration existed: the
``summary_author`` column was missing (UndefinedColumn).
"""

from __future__ import annotations

import uuid
from pathlib import Path

import sqlalchemy as sa
from alembic import command
from alembic.config import Config

from mycelium_core import migrate_references as mr

_CFG = Config(str(Path(__file__).resolve().parents[2] / "core" / "alembic.ini"))


def _revision(conn: sa.Connection, org: uuid.UUID, summary: str | None) -> uuid.UUID:
    rid = uuid.uuid4()
    conn.execute(
        sa.text(
            "INSERT INTO entity_revision (id, org_id, entity_kind, entity_id, snapshot,"
            " changed_fields, channel, actor_kind, version_from, version_to, edit_count,"
            " sealed_at, summary)"
            " VALUES (:id, :org, 'note', :eid, '{}'::jsonb, ARRAY['title'], 'web',"
            " 'human_direct', 1, 1, 1, now(), :summary)"
        ),
        {"id": rid, "org": org, "eid": uuid.uuid4(), "summary": summary},
    )
    return rid


def test_existing_labels_are_marked_as_the_models(own_migrated_database: str) -> None:
    engine = sa.create_engine(own_migrated_database, future=True)
    org = uuid.uuid4()
    try:
        command.downgrade(_CFG, "0110")
        with engine.begin() as conn:
            conn.execute(
                sa.text("SELECT set_config('app.current_org', :org, true)"), {"org": str(org)}
            )
            conn.execute(
                sa.text("INSERT INTO organizations (id, name) VALUES (:org, 'labels')"),
                {"org": org},
            )
            labelled = _revision(conn, org, "Renamed the task and moved it to General")
            # The script's own constants: the migration copies them as
            # literals, and this is what keeps the two equal.
            migrated = _revision(conn, org, mr.SUMMARY)
            undone = _revision(conn, org, mr.UNDO_SUMMARY)
            bare = _revision(conn, org, None)
        command.upgrade(_CFG, "head")
        with engine.begin() as conn:
            conn.execute(
                sa.text("SELECT set_config('app.current_org', :org, true)"), {"org": str(org)}
            )
            got = dict(
                conn.execute(
                    sa.text(
                        "SELECT id, summary_author::text FROM entity_revision WHERE org_id = :org"
                    ),
                    {"org": org},
                ).all()
            )
        assert got == {labelled: "model", migrated: "system", undone: "system", bare: None}
    finally:
        engine.dispose()
