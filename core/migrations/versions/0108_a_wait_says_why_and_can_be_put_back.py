"""A wait between two tasks says why, and a removed one can be put back
(task fe7fa7e7, docs/adr/0129).

``task_dependencies.reason``: why the successor waits, in the words of
whoever set the wait. NULL on every dependency that exists when this runs:
nobody was asked, and a reason made up here would read as theirs. The
service asks for one on every new dependency, so from here on NULL means
"set before reasons were recorded". The column stays nullable because such a
dependency, removed and put back, comes back as it was.

``removed_dependencies``: one row per dependency removed and not put back,
with what it takes to put it back equal, its id included. The id matters:
who set a dependency and when is the ``create`` entry of the activity log
under that id, so a dependency put back keeps its author without a copy.
The rows go with either task, and with them the reason, which is why it is
kept here and not in the activity log, where nothing can be erased.

Revision ID: 0108
Revises: 0107
Create Date: 2026-12-20
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ENUM
from sqlalchemy.dialects.postgresql import UUID as PG_UUID

from mycelium_core.migration_rls import create_owner_session_policy

revision: str = "0108"
down_revision: str | None = "0107"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLE = "removed_dependencies"
_ORG_PRED = "org_id = (NULLIF(current_setting('app.current_org'::text, true), ''::text))::uuid"
_REASON = "btrim(reason) <> '' AND char_length(reason) <= 500"


def _task(name: str) -> sa.Column[object]:
    return sa.Column(
        name, PG_UUID(as_uuid=True), sa.ForeignKey("tasks.id", ondelete="CASCADE"), nullable=False
    )


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.add_column("task_dependencies", sa.Column("reason", sa.Text(), nullable=True))
    op.create_check_constraint("ck_task_dependencies_reason", "task_dependencies", _REASON)
    op.create_table(
        _TABLE,
        sa.Column("id", PG_UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "org_id",
            PG_UUID(as_uuid=True),
            sa.ForeignKey("organizations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        _task("predecessor_id"),
        _task("successor_id"),
        sa.Column(
            "type",
            ENUM("FS", "SS", "FF", "SF", name="dependency_type", create_type=False),
            nullable=False,
        ),
        sa.Column("lag_working_minutes", sa.Integer(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("set_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "removed_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
    )
    for column in ("org_id", "predecessor_id", "successor_id"):
        op.create_index(f"ix_{_TABLE}_{column}", _TABLE, [column])
    op.execute(f"ALTER TABLE {_TABLE} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {_TABLE} FORCE ROW LEVEL SECURITY")
    op.execute(f"CREATE POLICY p_{_TABLE} ON {_TABLE} USING ({_ORG_PRED}) WITH CHECK ({_ORG_PRED})")
    create_owner_session_policy(op.get_bind(), _TABLE)
    op.execute(f"GRANT SELECT, INSERT, DELETE ON TABLE {_TABLE} TO mycelium_app")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.drop_table(_TABLE)
    op.drop_constraint("ck_task_dependencies_reason", "task_dependencies", type_="check")
    op.drop_column("task_dependencies", "reason")
