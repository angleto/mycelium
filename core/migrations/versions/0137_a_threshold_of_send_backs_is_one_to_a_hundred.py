"""The send-backs that bring a task back to a person are 1 to 100, held where
the value is stored (task 30a95707).

Measured on 2026-12-08: ``escalations.set_threshold(failures=101)`` was
accepted, the check of migration 0062 asking only for 1 or more, while the
import of a workflow refused anything past 100. A workflow whose threshold a
person had set to 101 exported a document its own import refused, and the
highest threshold, which bounds how long agents work with no person
(theory/README.md, the escalation slice), was not the 100 stated there.

``ck_workflow_defs_escalate_after_failures_range`` replaces
``ck_workflow_defs_escalate_after_failures_positive``.

A stored value above 100 becomes 100, the nearest one the bound admits, and
the migration says how many it lowered: the tasks of that workflow come back
to a person at the hundredth send-back instead of later. The number that was
there is not kept, and the downgrade, which only widens the check, does not
put it back.

Revision ID: 0137
Revises: 0136
Create Date: 2026-12-25
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0137"
down_revision: str | None = "0136"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_T = "workflow_defs"
_POSITIVE = "ck_workflow_defs_escalate_after_failures_positive"
_RANGE = "ck_workflow_defs_escalate_after_failures_range"

_LOWER = """
DO $do$
DECLARE
    lowered integer;
BEGIN
    UPDATE workflow_defs SET escalate_after_failures = 100, version = version + 1
     WHERE escalate_after_failures > 100;
    GET DIAGNOSTICS lowered = ROW_COUNT;
    IF lowered > 0 THEN
        RAISE NOTICE '0137: % workflow threshold(s) above 100 lowered to 100', lowered;
    END IF;
END
$do$
"""


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.execute(_LOWER)
    op.drop_constraint(op.f(_POSITIVE), _T, type_="check")
    op.create_check_constraint(op.f(_RANGE), _T, "escalate_after_failures BETWEEN 1 AND 100")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.drop_constraint(op.f(_RANGE), _T, type_="check")
    op.create_check_constraint(op.f(_POSITIVE), _T, "escalate_after_failures >= 1")
