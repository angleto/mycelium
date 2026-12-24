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

The rows already there say it by what the database recorded when each was
taken: its ``take`` in ``task_moves`` (migration 0063) holds the class of the
caller, and has the lease's task and instant, one insert having written both.
What stays a guess is a lease older than 0063: that migration wrote its take
from the lease, a model's where the holder had presented a token or named a
worker, so a person who took a task under a worker before then is counted as
a model. A lease with no take at all is counted as one too. Both leave a spend
unknown and never make one up.

The table is closed to its readers for the change of the schema and no
longer. The column is added holding true, which PostgreSQL keeps in the
catalog without writing a row, and that is committed; the leases a person or
the server took are then set to false by an update, which shuts out no reader
and only the writers of those same rows: the live ones, which their holder
writes, in a first statement of their own. Every migration of a run shares one
transaction (``env.py``), so an update left inside it holds the lock to its
end, and with it whatever lock an earlier revision of the run took.

Measured on PostgreSQL 16 over 300,000 leases, with a reader and a holder
renewing its lease throughout, on a host with a load of 45: a third of them
taken by persons, the upgrade took 25 s and the longest read 64 ms, the
longest renewal 48 ms; all of them, 77 s, 45 ms and 45 ms. With the update
under the lock of the column no read was answered for 48.5 s of 49; with the
live leases among the others, a renewal waited 50.6 s. Behind a transaction
that has read the table and stays open, the upgrade gives up after its 10 s,
which are what a reader then waits.

Nothing reads the column in between: the release that does refuses to start
on a schema at another revision (``schema_revision``). The trigger stamps the
leases born meanwhile, and refuses a change of the column only once the
update is done.

As in 0079, what precedes the commit can be run again: an upgrade that fails
at the update leaves the revision at 0133, the column in place and a rerun to
finish it. The downgrade drops the column, a change of the catalog alone, and
stays in the migration's transaction for the reason 0034 gives.

Revision ID: 0134
Revises: 0133
Create Date: 2026-12-24
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0134"
down_revision: str | None = "0133"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_NOT_A_MODELS = """
UPDATE task_leases l SET by_model = false
  FROM task_moves m
 WHERE l.by_model
   AND m.kind = 'take' AND m.task_id = l.task_id AND m.moved_at = l.acquired_at
   AND m.mover_class NOT IN ('agent', 'mediated')
"""
_LIVE = " AND l.released_at IS NULL"


def _only_forward(*, stamped: bool, kept: bool) -> str:
    """The guard of migration 0063; ``stamped`` writes the new column at a
    lease's birth, ``kept`` refuses to change it afterwards."""
    born = "NEW.by_model := caller_is_model();" if stamped else ""
    same = "OR NEW.by_model IS DISTINCT FROM OLD.by_model" if kept else ""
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
       {same}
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
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.execute(
        "ALTER TABLE task_leases ADD COLUMN IF NOT EXISTS by_model boolean NOT NULL DEFAULT true"
    )
    op.execute("ALTER TABLE task_leases ALTER COLUMN by_model SET DEFAULT false")
    op.execute(_only_forward(stamped=True, kept=False))
    with op.get_context().autocommit_block():
        # A live lease its holder is writing is waited for no longer.
        op.execute("SET lock_timeout = '10s'")
        try:
            op.execute(_NOT_A_MODELS + _LIVE)
            op.execute(_NOT_A_MODELS)
        finally:
            op.execute("RESET lock_timeout")
    op.execute(_only_forward(stamped=True, kept=True))


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.execute(_only_forward(stamped=False, kept=False))
    op.execute("ALTER TABLE task_leases DROP COLUMN by_model")
