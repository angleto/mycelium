"""The principal of a run, the moves recorded by the database, and what a
check can say about its authors (sixth verification of tasks b871a510 and
17559804).

``ai_assistants.is_workspace_runtime``
    The assistant a run of a task bound to no assistant acts for: the
    workspace's own runtime (docs/adr/0028, the scheduler's ordinary
    dispatch of an ``llm_agent`` task). One per workspace at most (partial
    unique index). Created here for every workspace that has an owner, and
    by ``identities.workspace_runtime`` for one created later. Its identity
    comes from the insert trigger every assistant has. Nothing outside the
    server acts as it: a CHECK keeps its scope empty and a trigger on
    ``agent_tokens`` refuses it a token, the same line
    ``identities.refuse_workspace_runtime`` holds for every door (seventh
    verification of task b871a510).

``agent_runs.principal_identity_id``
    Who a run acts for, fixed when it starts (``agent_runtime.start_run``):
    the assistant the task is assigned to, or the workspace's runtime. Read
    when the run moves the task, so a reassignment afterwards changes
    nothing about whose work it was. Backfilled the same way.

``tasks_record_move()`` and ``trg_tasks_record_move``
    Every change of ``tasks.state_id`` writes its ``task_moves`` row, from
    the database: the round and the station flag the move left, read from
    the old row, the caller's class from the session settings every app
    session arms, and the worker and the principal from the settings the
    service arms for that task (``task_leases.arm_move``). A write that did
    not arm them, a path written later included, is recorded with no
    worker and a principal nobody named.

``task_verifications.authors_known``, ``reopen_cause``
    A round a model whose principal nobody named worked in has no authors
    the server can list: the record says so instead of listing every
    worker. A reopen says whether it was a reopen of the work or a person
    changing the workflow (``reconfiguration``), which the rate of escaped
    defects leaves out.

Revision ID: 0063
Revises: 0062
Create Date: 2026-12-07
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID as PG_UUID

revision: str = "0063"
down_revision: str | None = "0062"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.add_column(
        "ai_assistants",
        sa.Column("is_workspace_runtime", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.create_index(
        "uq_ai_assistants_workspace_runtime",
        "ai_assistants",
        ["org_id"],
        unique=True,
        postgresql_where=sa.text("is_workspace_runtime"),
    )
    op.add_column(
        "agent_runs",
        sa.Column("principal_identity_id", PG_UUID(as_uuid=True), nullable=True),
    )
    op.create_foreign_key(
        op.f("fk_agent_runs_principal_identity_id_identities"),
        "agent_runs",
        "identities",
        ["principal_identity_id"],
        ["id"],
        ondelete="SET NULL",
    )
    # One runtime per workspace with an owner, under a handle no identity of
    # the workspace has: the insert trigger skips a handle already taken.
    op.execute(
        """
        INSERT INTO ai_assistants (org_id, user_id, label, handle, scope, is_active,
                                   runtime, is_workspace_runtime)
        SELECT o.id, m.user_id, 'Workspace runtime',
               CASE WHEN EXISTS (SELECT 1 FROM identities i
                                  WHERE i.org_id = o.id AND i.handle = 'workspace-runtime')
                      OR EXISTS (SELECT 1 FROM ai_assistants a
                                  WHERE a.org_id = o.id AND a.handle = 'workspace-runtime')
                    THEN 'workspace-runtime-' || left(md5(o.id::text), 8)
                    ELSE 'workspace-runtime' END,
               '[]'::jsonb, true, 'internal', true
          FROM organizations o
          JOIN LATERAL (SELECT user_id FROM memberships
                         WHERE org_id = o.id AND role = 'owner'
                         ORDER BY created_at, user_id LIMIT 1) m ON true
        """
    )
    op.create_check_constraint(
        op.f("ck_ai_assistants_workspace_runtime_unscoped"),
        "ai_assistants",
        "NOT is_workspace_runtime OR scope = '[]'::jsonb",
    )
    op.execute(_REFUSE_RUNTIME_KEY)
    op.execute(
        "CREATE TRIGGER trg_agent_tokens_refuse_workspace_runtime "
        "BEFORE INSERT OR UPDATE OF assistant_id ON agent_tokens "
        "FOR EACH ROW WHEN (NEW.assistant_id IS NOT NULL) "
        "EXECUTE FUNCTION agent_tokens_refuse_workspace_runtime()"
    )
    op.execute(
        """
        UPDATE agent_runs r
           SET principal_identity_id = coalesce(
                 (SELECT i.id FROM tasks t JOIN identities i ON i.id = t.assignee_id
                   WHERE t.id = r.task_id AND i.kind = 'ai_assistant'),
                 (SELECT i.id FROM ai_assistants a JOIN identities i ON i.ai_assistant_id = a.id
                   WHERE a.org_id = r.org_id AND a.is_workspace_runtime))
        """
    )
    op.add_column(
        "task_verifications",
        sa.Column("authors_known", sa.Boolean(), nullable=False, server_default=sa.true()),
    )
    op.add_column("task_verifications", sa.Column("reopen_cause", sa.String(16), nullable=True))
    op.execute(
        "UPDATE task_verifications SET reopen_cause = 'reopen' WHERE reopened_at IS NOT NULL"
    )
    op.create_check_constraint(
        op.f("ck_task_verifications_reopen_cause_known"),
        "task_verifications",
        "reopen_cause IS NULL OR reopen_cause IN ('reopen', 'reconfiguration')",
    )
    op.create_check_constraint(
        op.f("ck_task_verifications_reopen_whole"),
        "task_verifications",
        "(reopened_at IS NULL) = (reopen_cause IS NULL)",
    )
    op.execute(_RECORD_MOVE)
    op.execute(
        "CREATE TRIGGER trg_tasks_record_move AFTER UPDATE OF state_id ON tasks "
        "FOR EACH ROW WHEN (NEW.state_id IS DISTINCT FROM OLD.state_id) "
        "EXECUTE FUNCTION tasks_record_move()"
    )


# A token bound to the workspace runtime would let its bearer act as the
# principal of every run of a task bound to no assistant. The assistant row
# is read in the writer's tenant session, where the token's own assistant is
# visible: a token is minted in the workspace of its assistant.
_REFUSE_RUNTIME_KEY = """
CREATE FUNCTION agent_tokens_refuse_workspace_runtime() RETURNS trigger
LANGUAGE plpgsql SET search_path = public, pg_temp AS $fn$
BEGIN
    IF EXISTS (SELECT 1 FROM ai_assistants a
                WHERE a.id = NEW.assistant_id AND a.is_workspace_runtime) THEN
        RAISE EXCEPTION 'the workspace runtime takes no token'
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END
$fn$
"""


# The caller's class as ``services.caller.classify`` computes it, except a
# session that armed no kind, which is not a request (``caller_is_model``)
# and is recorded as the system. The worker and the principal are the ones
# the service armed for this very task, and they are spent here: a second
# update in the same transaction does not inherit them.
_RECORD_MOVE = """
CREATE FUNCTION tasks_record_move() RETURNS trigger
LANGUAGE plpgsql SET search_path = public, pg_temp AS $fn$
DECLARE
    k text := coalesce(current_setting('app.current_actor_kind', true), '');
    s text := coalesce(current_setting('app.current_actor_subject', true), '');
    armed boolean := coalesce(current_setting('app.move_task', true), '') = NEW.id::text;
    w text := '';
    p text := '';
    cls text;
BEGIN
    IF armed THEN
        w := coalesce(current_setting('app.move_worker', true), '');
        p := coalesce(current_setting('app.move_principal', true), '');
        PERFORM set_config('app.move_task', '', true),
                set_config('app.move_worker', '', true),
                set_config('app.move_principal', '', true);
    END IF;
    cls := CASE
        WHEN k = '' THEN 'system'
        WHEN k = 'human_api' AND s = '' THEN 'person'
        WHEN k = 'human_telegram' THEN 'mediated'
        WHEN k IN ('system', 'human_direct') AND s = '' THEN 'system'
        ELSE 'agent'
    END;
    INSERT INTO task_moves (id, org_id, task_id, work_round, from_state_id, into_state_id,
                            from_station, mover_class, worker_id, principal_identity_id,
                            principal_named, moved_at)
    SELECT gen_random_uuid(), NEW.org_id, NEW.id, OLD.work_round, OLD.state_id, NEW.state_id,
           coalesce((SELECT ws.checks_work FROM workflow_states ws WHERE ws.id = OLD.state_id),
                    false),
           cls, NULLIF(w, '')::uuid, NULLIF(p, '')::uuid, p <> '', now();
    RETURN NULL;
END
$fn$
"""


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.execute("DROP TRIGGER trg_tasks_record_move ON tasks")
    op.execute("DROP FUNCTION tasks_record_move()")
    op.drop_constraint(
        op.f("ck_task_verifications_reopen_whole"), "task_verifications", type_="check"
    )
    op.drop_constraint(
        op.f("ck_task_verifications_reopen_cause_known"), "task_verifications", type_="check"
    )
    op.drop_column("task_verifications", "reopen_cause")
    op.drop_column("task_verifications", "authors_known")
    op.drop_constraint(
        op.f("fk_agent_runs_principal_identity_id_identities"), "agent_runs", type_="foreignkey"
    )
    op.drop_column("agent_runs", "principal_identity_id")
    op.execute("DROP TRIGGER trg_agent_tokens_refuse_workspace_runtime ON agent_tokens")
    op.execute("DROP FUNCTION agent_tokens_refuse_workspace_runtime()")
    op.drop_constraint(
        op.f("ck_ai_assistants_workspace_runtime_unscoped"), "ai_assistants", type_="check"
    )
    op.execute("DELETE FROM ai_assistants WHERE is_workspace_runtime")
    op.drop_index("uq_ai_assistants_workspace_runtime", table_name="ai_assistants")
    op.drop_column("ai_assistants", "is_workspace_runtime")
