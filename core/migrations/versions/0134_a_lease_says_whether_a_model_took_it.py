"""A lease says whether a model took it (task dbd0d3df, docs/adr/0104).

``task_leases.by_model``
    What the task spent in tokens and credits is unknown while a model that
    held it did not declare its cost; a person has none to declare. The spend
    first told the two apart by ``holder_worker_id``, and got both wrong: the
    column becomes NULL when the worker's row goes with its account, which
    turned an unknown spend into zero, and a person may open a worker, which
    made theirs an agent's. The database writes it at the row's birth from
    the caller (``caller_is_model()``, migration 0074), like the round and
    the station flag, and it does not change.

The rows already there say it by what they kept: a model's holder presented a
token, or named a worker (a model with neither was refused since task
b871a510). A person who took a task under a worker is counted as a model by
this, which leaves a spend unknown and never makes one up.

Revision ID: 0134
Revises: 0133
Create Date: 2026-12-23
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0134"
down_revision: str | None = "0133"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Its own name so a test runs it against real rows.
BACKFILL = """
UPDATE task_leases SET by_model = true
WHERE holder_token_id IS NOT NULL OR holder_worker_id IS NOT NULL
"""


def _only_forward(*, by_model: bool) -> str:
    """The guard of migration 0063, with the new column or without it."""
    born = "NEW.by_model := caller_is_model();" if by_model else ""
    kept = "OR NEW.by_model IS DISTINCT FROM OLD.by_model" if by_model else ""
    return f"""
CREATE OR REPLACE FUNCTION task_leases_only_forward() RETURNS trigger
LANGUAGE plpgsql SET search_path = public, pg_temp AS $$
BEGIN
    IF NEW.cost_tokens < 0 OR NEW.cost_credits < 0 THEN
        RAISE EXCEPTION 'a lease cost is not negative'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF TG_OP = 'INSERT' THEN
        IF NEW.released_at IS NOT NULL OR NEW.release_reason IS NOT NULL THEN
            RAISE EXCEPTION 'a lease is born held'
                USING ERRCODE = 'insufficient_privilege';
        END IF;
        -- Born as the database sees it: now, in the task's round, flagged
        -- by its state and its caller, never renewed, nothing reported yet.
        NEW.acquired_at := now();
        NEW.created_at := now();
        NEW.updated_at := now();
        NEW.renewed_at := NULL;
        NEW.cost_tokens := NULL;
        NEW.cost_credits := NULL;
        {born}
        NEW.work_round := (SELECT t.work_round FROM tasks t WHERE t.id = NEW.task_id);
        NEW.in_station := coalesce(
            (SELECT s.checks_work FROM workflow_states s WHERE s.id = NEW.state_id), false);
        RETURN NEW;
    END IF;
    IF NEW.task_id IS DISTINCT FROM OLD.task_id
       OR NEW.acquired_at IS DISTINCT FROM OLD.acquired_at
       OR NEW.work_round IS DISTINCT FROM OLD.work_round
       OR NEW.in_station IS DISTINCT FROM OLD.in_station
       {kept}
       OR (NEW.holder_worker_id IS DISTINCT FROM OLD.holder_worker_id
           AND NEW.holder_worker_id IS NOT NULL)
       OR (NEW.holder_user_id IS DISTINCT FROM OLD.holder_user_id
           AND NEW.holder_user_id IS NOT NULL)
       OR (NEW.holder_identity_id IS DISTINCT FROM OLD.holder_identity_id
           AND NEW.holder_identity_id IS NOT NULL)
       OR (NEW.state_id IS DISTINCT FROM OLD.state_id AND NEW.state_id IS NOT NULL)
       OR NEW.cost_tokens < OLD.cost_tokens
       OR (NEW.cost_tokens IS NULL AND OLD.cost_tokens IS NOT NULL)
       OR NEW.cost_credits < OLD.cost_credits
       OR (NEW.cost_credits IS NULL AND OLD.cost_credits IS NOT NULL) THEN
        RAISE EXCEPTION 'a lease keeps its task, its holder, its state, its start and its costs'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF OLD.released_at IS NOT NULL THEN
        IF NEW.released_at IS DISTINCT FROM OLD.released_at
           OR NEW.release_reason IS DISTINCT FROM OLD.release_reason
           OR NEW.expires_at IS DISTINCT FROM OLD.expires_at
           OR NEW.renewed_at IS DISTINCT FROM OLD.renewed_at THEN
            RAISE EXCEPTION 'a released lease stays released as it was'
                USING ERRCODE = 'insufficient_privilege';
        END IF;
    ELSIF NEW.released_at IS NOT NULL THEN
        NEW.released_at := now();
    END IF;
    RETURN NEW;
END
$$
"""


def upgrade() -> None:
    op.add_column(
        "task_leases",
        sa.Column("by_model", sa.Boolean(), server_default=sa.text("false"), nullable=False),
    )
    op.execute(BACKFILL)
    op.execute(_only_forward(by_model=True))


def downgrade() -> None:
    op.execute(_only_forward(by_model=False))
    op.drop_column("task_leases", "by_model")
