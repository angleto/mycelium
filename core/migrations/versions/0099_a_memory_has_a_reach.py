"""A memory has an origin and a reach (task 56077e57, docs/adr/0123).

``memory_blobs.reach`` is how far a memory is recalled from:

- ``project``: from its own project only. Every existing row takes it, so
  no recall changes when this revision runs.
- ``workspace``: from every project of the workspace, labelled with its
  origin. The origin is still ``project_id`` (ADR-0114): reach widens where
  a memory is found, never where it comes from.

``ck_memory_blobs_reach`` refuses any other value, for every role.
``ix_memory_blobs_reach_workspace`` is partial on ``reach = 'workspace'``:
the recall predicate ORs that set into the project's members, and the set
is small (the lessons and decisions written to travel), so the planner
reads it as one more bitmap rather than a filter over the workspace.

``ADD COLUMN ... DEFAULT`` with a constant is a catalogue change, not a
rewrite, on the partitioned parent and its partitions; the check is
validated by a scan, and so is the index build. Both run inside the
transaction, under the lock timeout below.

Revision ID: 0099
Revises: 0098
Create Date: 2026-12-15
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0099"
down_revision: str | None = "0098"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.execute("ALTER TABLE memory_blobs ADD COLUMN reach varchar(16) NOT NULL DEFAULT 'project'")
    op.execute(
        "ALTER TABLE memory_blobs ADD CONSTRAINT ck_memory_blobs_reach "
        "CHECK (reach IN ('project', 'workspace'))"
    )
    op.execute(
        "CREATE INDEX ix_memory_blobs_reach_workspace ON memory_blobs (org_id) "
        "WHERE reach = 'workspace'"
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.execute("DROP INDEX IF EXISTS ix_memory_blobs_reach_workspace")
    op.execute("ALTER TABLE memory_blobs DROP CONSTRAINT IF EXISTS ck_memory_blobs_reach")
    op.execute("ALTER TABLE memory_blobs DROP COLUMN IF EXISTS reach")
