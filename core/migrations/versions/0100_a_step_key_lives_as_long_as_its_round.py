"""An executor's step key lives as long as the round of the task it names
(task 3aa8edfe, P3 of ADR-0121).

An executor that resumes a run after a kill repeats the calls of the step it
was in. It derives one key per call from the task, the task's round, the step
and the call's index in the step (``services/idempotency.StepKey``), and the
hub applies each key once. Before this revision the claim table held only the
keys of a client's creates, kept for ever, scoped to an endpoint.

``tasks.check_round``
    The round of verification the task is in: how many times its work has
    left a checking station (sent back, closed, or taken out by a change of
    workflow), or been reopened. Kept by the database
    (``tasks_check_round``, BEFORE UPDATE), which ignores any value a
    writer sets, so it only grows and every surface reads the same number.
    Not ``work_round``: that one moves only when work that ended is
    reopened (migration 0060), and a send-back from the station leaves it
    where it was. Measured on this branch: a task sent back from the
    station kept ``work_round`` 0, so a key bound to it outlived the round
    of verification it was written in, and a new run that numbered its
    steps from the start again would have been answered with the old run's
    answers and applied nothing.

``api_idempotency.task_id``, ``api_idempotency.check_round``
    The task and round a step key names, both set or both NULL, and only on
    an actor's claim (``ck_api_idempotency_step_round``). NULL on every row
    this revision did not write: an invoice claim and a client's create keep
    their meaning. ``task_id`` cascades, so a purged task takes its keys.

``uq_api_idempotency_step_claim``
    A step key is unique per caller and key, without the endpoint: the key
    names one call of one step, so the same key on another tool is the same
    call with another body (refused), not a second call. The actor's create
    index now leaves step keys out, so one row never answers to two claims.

``trg_tasks_step_keys_end``
    When a task's ``check_round`` advances from r to r + 1, the keys of the
    rounds before r are deleted in the same transaction; the keys of r stay
    until the next advance. The call that closes a round (a verifier's
    verdict out of the checking station, a reopen) takes its claim in round
    r and closes it in the same transaction, and it is the last call of
    every verification run, the one a resumed verifier repeats. Measured on
    this branch (api/tests/test_rest_step_keys.py, the verifier's repeated
    send-back): deleting every key below r + 1 deleted that claim in the
    transaction that took it, the answer was kept nowhere and the repeat
    was refused as a key of a closed round. Rejected: keeping only the
    closing call's own claim, since the run's earlier calls of the round (a
    comment before the verdict) are repeated by the same resume and would
    be refused mid-run. A key of the round just closed is answered and
    never applied (``claim_step``); older keys are deleted, so the claim
    refuses them rather than apply them again. The end is a round and not a
    time because a lease is renewed without a ceiling: a step can be
    repeated an hour or a week after it ran.

What this does not cover: a claim that read the round just before a
concurrent advance committed may insert a key of the round that has just
closed; that row is answered like every key of the round just closed and
is deleted by the advance after, or with the task. Taking ``FOR SHARE`` on the
task to exclude the case would make two keyed writers of the same task that
both update it deadlock on each other.

Revision ID: 0100
Revises: 0099
Create Date: 2026-12-16
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID as PG_UUID

revision: str = "0100"
down_revision: str | None = "0099"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_CHECK_ROUND = """
CREATE FUNCTION tasks_check_round() RETURNS trigger
LANGUAGE plpgsql SET search_path = public, pg_temp AS $fn$
BEGIN
    NEW.check_round := OLD.check_round;
    IF NEW.work_round > OLD.work_round
       OR (NEW.state_id IS DISTINCT FROM OLD.state_id
           AND EXISTS (SELECT 1 FROM workflow_states
                        WHERE id = OLD.state_id AND checks_work)) THEN
        NEW.check_round := OLD.check_round + 1;
    END IF;
    RETURN NEW;
END
$fn$
"""

_END_OF_ROUND = """
CREATE FUNCTION tasks_step_keys_end() RETURNS trigger
LANGUAGE plpgsql SET search_path = public, pg_temp AS $fn$
BEGIN
    DELETE FROM api_idempotency
     WHERE task_id = NEW.id AND check_round < OLD.check_round;
    RETURN NULL;
END
$fn$
"""


def upgrade() -> None:
    op.add_column(
        "tasks",
        sa.Column("check_round", sa.Integer(), nullable=False, server_default=sa.text("0")),
    )
    op.execute(_CHECK_ROUND)
    op.execute(
        "CREATE TRIGGER trg_tasks_check_round BEFORE UPDATE ON tasks "
        "FOR EACH ROW EXECUTE FUNCTION tasks_check_round()"
    )
    op.add_column(
        "api_idempotency",
        sa.Column(
            "task_id",
            PG_UUID(as_uuid=True),
            sa.ForeignKey("tasks.id", ondelete="CASCADE", name="fk_api_idempotency_task_id_tasks"),
            nullable=True,
        ),
    )
    op.add_column("api_idempotency", sa.Column("check_round", sa.Integer(), nullable=True))
    op.create_check_constraint(
        "ck_api_idempotency_step_round",
        "api_idempotency",
        "(task_id IS NULL) = (check_round IS NULL) AND (task_id IS NULL OR actor_id IS NOT NULL)",
    )
    op.drop_index("uq_api_idempotency_actor_claim", table_name="api_idempotency")
    op.create_index(
        "uq_api_idempotency_actor_claim",
        "api_idempotency",
        ["org_id", "actor_id", "endpoint", "idempotency_key"],
        unique=True,
        postgresql_where=sa.text("actor_id IS NOT NULL AND task_id IS NULL"),
    )
    op.create_index(
        "uq_api_idempotency_step_claim",
        "api_idempotency",
        ["org_id", "actor_id", "idempotency_key"],
        unique=True,
        postgresql_where=sa.text("task_id IS NOT NULL"),
    )
    # The end of a round deletes by task and round.
    op.create_index(
        "ix_api_idempotency_task_round",
        "api_idempotency",
        ["task_id", "check_round"],
        postgresql_where=sa.text("task_id IS NOT NULL"),
    )
    op.execute(_END_OF_ROUND)
    op.execute(
        "CREATE TRIGGER trg_tasks_step_keys_end AFTER UPDATE OF state_id, work_round ON tasks "
        "FOR EACH ROW WHEN (NEW.check_round > OLD.check_round) "
        "EXECUTE FUNCTION tasks_step_keys_end()"
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS trg_tasks_step_keys_end ON tasks")
    op.execute("DROP FUNCTION IF EXISTS tasks_step_keys_end()")
    op.execute("DELETE FROM api_idempotency WHERE task_id IS NOT NULL")
    op.drop_index("ix_api_idempotency_task_round", table_name="api_idempotency")
    op.drop_index("uq_api_idempotency_step_claim", table_name="api_idempotency")
    op.drop_index("uq_api_idempotency_actor_claim", table_name="api_idempotency")
    op.create_index(
        "uq_api_idempotency_actor_claim",
        "api_idempotency",
        ["org_id", "actor_id", "endpoint", "idempotency_key"],
        unique=True,
        postgresql_where=sa.text("actor_id IS NOT NULL"),
    )
    op.drop_constraint("ck_api_idempotency_step_round", "api_idempotency", type_="check")
    op.drop_column("api_idempotency", "check_round")
    op.drop_column("api_idempotency", "task_id")
    op.execute("DROP TRIGGER IF EXISTS trg_tasks_check_round ON tasks")
    op.execute("DROP FUNCTION IF EXISTS tasks_check_round()")
    op.drop_column("tasks", "check_round")
