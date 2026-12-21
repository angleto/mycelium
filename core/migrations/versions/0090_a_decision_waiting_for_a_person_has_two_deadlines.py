"""A decision waiting for a person has two deadlines (task 1aa26d26,
docs/adr/0104 amendment of 13 December 2026).

``workflow_defs.escalation_at_risk_hours``  how long an escalation of a task
                     of this workflow may stay open before the person is
                     told it is at risk. Default 24.

``workflow_defs.escalation_overdue_hours``  how long before it is overdue,
                     and the person is told the decision is late. Default 72.

Both are attributes of the workflow beside ``escalate_after_failures``: they
govern how work of that kind comes back to a person. Every existing workflow
takes the defaults. A deadline never resolves anything; it only notifies.

Revision ID: 0090
Revises: 0089
Create Date: 2026-12-13
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0090"
down_revision: str | None = "0089"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.add_column(
        "workflow_defs",
        sa.Column(
            "escalation_at_risk_hours", sa.Integer(), nullable=False, server_default=sa.text("24")
        ),
    )
    op.add_column(
        "workflow_defs",
        sa.Column(
            "escalation_overdue_hours", sa.Integer(), nullable=False, server_default=sa.text("72")
        ),
    )
    op.create_check_constraint(
        op.f("ck_workflow_defs_escalation_deadlines_ordered"),
        "workflow_defs",
        "escalation_at_risk_hours >= 1 AND escalation_overdue_hours > escalation_at_risk_hours",
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.drop_constraint(
        op.f("ck_workflow_defs_escalation_deadlines_ordered"), "workflow_defs", type_="check"
    )
    op.drop_column("workflow_defs", "escalation_overdue_hours")
    op.drop_column("workflow_defs", "escalation_at_risk_hours")
