"""A task returned to a person as a decision: the escalation, the threshold
of send-backs and the budget (task f17b0650, docs/adr/0104).

An agent loop on one task had no bound the server knew: a checker could send
the work back and an author redo it indefinitely, a task could cost any
amount, and the decision to cut a task's scope was a sentence in a workflow
description. This revision types the four ways a task comes back to a
person, and what stops the agents meanwhile.

``task_escalations``
    One row per time the task came back for a reason (rounds, budget,
    spec, scope): the proposal the agent wrote, what the
    server measured, who raised it, and the person's resolution. Several
    reasons may be open together, at most one open per task and reason
    (partial unique index), and resolving one leaves the others open.
    Row-level security binds a row to its workspace, FORCE, like every
    table of tenant data. The application inserts and reads the rows and
    may update only the three columns of a resolution; it deletes none
    (tenth verification: by SQL from a model's session the application
    role resolved or deleted its own escalation and moved the waiting
    task). A trigger keeps a resolution from being undone, repeated or
    rewritten, and dates it by the database; that much holds whoever the
    session says it is. It also refuses a resolution to a session armed as
    a model, which is a second line against a bug of the server, not a
    bound on whoever runs SQL as the application: such a caller arms the
    settings it likes (docs/adr/0104).

``workflow_defs.escalate_after_failures``
    How many send-backs from a checking station since the task last came
    back escalate it. 3 by default, at least 1.

``tasks.budget_tokens`` / ``budget_credits`` / ``budget_seconds``
    What the task's possessions may cost; NULL is no limit. Nothing is
    backfilled: no task had a budget.

``caller_is_model()`` and the triggers on ``tasks``, ``task_tags`` and ``task_leases``
    While a task waits for a person, a model does not delete it, move its
    state, archive, restore or soft-delete it, change its project, take it
    or extend a possession of it. The services refused it door by door, and
    each verification found a door that did not ask (soft delete, a change
    of project, the purge of the project, a renewal, a project re-pointed
    by an update). The rule now lives where every door ends: a row trigger,
    which also fires on the rows a cascade touches. Who is calling is read
    from the session settings every app session arms (``tenant_session``,
    ``admin_session``), as ``services.caller.classify`` reads them; a
    connection that armed none (a migration, the owner's maintenance) is
    not a request and is not judged. The services still ask first
    (``escalations.assert_not_waiting``) for the readable refusal; the
    trigger's is mapped to the same one (``db._refusal_from_trigger``).

``task_round_needs_person(task, round)``
    Whether a model whose principal nobody named worked in the round, so
    only a person may close it: the one definition the services read
    (``task_leases.round_needs_person``) and the trigger on ``tasks`` reads.
    A task in such a round, in any state but one that closes the work, is
    not deleted, archived or soft-deleted by a model: the round would be gone
    from the person's view without anyone deciding it (eighth and ninth
    verifications of task f17b0650; the eighth correction held it only in a
    checking station, and a checker sent the work back and then deleted
    it). A state that closes the work is left out because in such a round
    only a person reaches one: no model closes it.

Revision ID: 0062
Revises: 0061
Create Date: 2026-12-07
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID

from mycelium_core.migration_rls import create_owner_session_policy

revision: str = "0062"
down_revision: str | None = "0061"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_ORG_PRED = "org_id = (NULLIF(current_setting('app.current_org'::text, true), ''::text))::uuid"

_T = "task_escalations"


def upgrade() -> None:
    # Adding columns with a constant default is a catalog change that queues
    # behind any open reader of the table: same budget as 0060 and 0061.
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.add_column(
        "workflow_defs",
        sa.Column(
            "escalate_after_failures", sa.Integer(), nullable=False, server_default=sa.text("3")
        ),
    )
    op.create_check_constraint(
        op.f("ck_workflow_defs_escalate_after_failures_positive"),
        "workflow_defs",
        "escalate_after_failures >= 1",
    )
    op.add_column("tasks", sa.Column("budget_tokens", sa.BigInteger(), nullable=True))
    op.add_column("tasks", sa.Column("budget_credits", sa.Numeric(14, 4), nullable=True))
    op.add_column("tasks", sa.Column("budget_seconds", sa.Integer(), nullable=True))
    op.create_check_constraint(
        op.f("ck_tasks_budget_not_negative"),
        "tasks",
        "(budget_tokens IS NULL OR budget_tokens >= 0) "
        "AND (budget_credits IS NULL OR budget_credits >= 0) "
        "AND (budget_seconds IS NULL OR budget_seconds >= 0)",
    )
    op.create_table(
        _T,
        sa.Column("id", PG_UUID(as_uuid=True), nullable=False),
        sa.Column("org_id", PG_UUID(as_uuid=True), nullable=False),
        sa.Column("task_id", PG_UUID(as_uuid=True), nullable=False),
        sa.Column("reason", sa.String(16), nullable=False),
        sa.Column("proposal", sa.Text(), nullable=True),
        sa.Column("detail", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("work_round", sa.Integer(), nullable=False),
        sa.Column("raised_by_identity_id", PG_UUID(as_uuid=True), nullable=True),
        sa.Column("worker_id", PG_UUID(as_uuid=True), nullable=True),
        sa.Column(
            "raised_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("resolved_by_identity_id", PG_UUID(as_uuid=True), nullable=True),
        sa.Column("resolution", sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint("id", name=f"pk_{_T}"),
        sa.ForeignKeyConstraint(
            ["org_id"],
            ["organizations.id"],
            name=f"fk_{_T}_org_id_organizations",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["task_id"], ["tasks.id"], name=f"fk_{_T}_task_id_tasks", ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["raised_by_identity_id"],
            ["identities.id"],
            name=f"fk_{_T}_raised_by_identity_id_identities",
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["worker_id"],
            ["agent_workers.id"],
            name=f"fk_{_T}_worker_id_agent_workers",
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["resolved_by_identity_id"],
            ["identities.id"],
            name=f"fk_{_T}_resolved_by_identity_id_identities",
            ondelete="SET NULL",
        ),
        sa.CheckConstraint(
            "reason IN ('rounds', 'budget', 'spec', 'scope')",
            name=f"ck_{_T}_reason_known",
        ),
        # Who resolved it is named at the resolution (the trigger below)
        # and emptied by its foreign key when that identity is deleted: a
        # resolution whose resolver is gone stays a resolution. Requiring
        # the resolver here refused the delete of any identity that had
        # resolved an escalation (measured in the tenth correction).
        sa.CheckConstraint(
            "(resolved_at IS NULL) = (resolution IS NULL) "
            "AND (resolved_at IS NOT NULL OR resolved_by_identity_id IS NULL)",
            name=f"ck_{_T}_resolution_whole",
        ),
    )
    op.create_index(f"ix_{_T}_org_id", _T, ["org_id"])
    op.create_index(f"ix_{_T}_task_id_raised_at", _T, ["task_id", "raised_at"])
    op.create_index(
        "uq_task_escalations_open",
        _T,
        ["task_id", "reason"],
        unique=True,
        postgresql_where=sa.text("resolved_at IS NULL"),
    )
    op.execute(f"ALTER TABLE {_T} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {_T} FORCE ROW LEVEL SECURITY")
    op.execute(f"CREATE POLICY p_{_T} ON {_T} USING ({_ORG_PRED}) WITH CHECK ({_ORG_PRED})")
    create_owner_session_policy(op.get_bind(), _T)
    # The privilege is the guarantee: no DELETE, and UPDATE of the
    # resolution's columns only. The foreign keys' actions run as the
    # table's owner.
    op.execute(f"GRANT SELECT, INSERT ON TABLE {_T} TO mycelium_app")
    op.execute(
        f"GRANT UPDATE (resolved_at, resolved_by_identity_id, resolution) ON TABLE {_T} "
        "TO mycelium_app"
    )
    op.execute(_CALLER_IS_MODEL)
    op.execute(_ROUND_NEEDS_PERSON)
    # Asked by the triggers, which run as the caller: the app role calls them.
    op.execute("GRANT EXECUTE ON FUNCTION caller_is_model() TO mycelium_app")
    op.execute("GRANT EXECUTE ON FUNCTION task_round_needs_person(uuid, integer) TO mycelium_app")
    op.execute(_RESOLVED_ONCE)
    op.execute(
        f"CREATE TRIGGER trg_{_T}_resolved_once BEFORE UPDATE ON {_T} "
        "FOR EACH ROW EXECUTE FUNCTION task_escalations_resolved_once()"
    )
    op.execute(_GUARD_TASKS)
    op.execute(_GUARD_TASK_TAGS)
    op.execute(_GUARD_TASK_LEASES)
    op.execute(
        "CREATE TRIGGER trg_tasks_waiting_guard BEFORE UPDATE OR DELETE ON tasks "
        "FOR EACH ROW EXECUTE FUNCTION tasks_waiting_guard()"
    )
    op.execute(
        "CREATE TRIGGER trg_task_tags_waiting_guard "
        "BEFORE INSERT OR UPDATE OR DELETE ON task_tags "
        "FOR EACH ROW EXECUTE FUNCTION task_tags_waiting_guard()"
    )
    # Ending a possession (``released_at``, ``release_reason``) is not
    # judged: a model gives back what it holds, and the refusal of a renewal
    # past the budget ends the possession on purpose.
    op.execute(
        "CREATE TRIGGER trg_task_leases_waiting_guard BEFORE INSERT OR UPDATE ON task_leases "
        "FOR EACH ROW EXECUTE FUNCTION task_leases_waiting_guard()"
    )


# The class of the caller, as ``services.caller.classify`` computes it: a
# person is ``human_api`` with no subject, the system is ``system`` or
# ``human_direct`` with none, anything else is a model (an agent, a person's
# words turned into calls by one). Unlike ``classify``, a session with no
# kind at all is not judged: every app session arms one, so none means a
# connection that is not a request.
_CALLER_IS_MODEL = """
CREATE FUNCTION caller_is_model() RETURNS boolean
LANGUAGE sql STABLE SET search_path = public, pg_temp AS $fn$
    SELECT k <> ''
       AND NOT (s = '' AND k IN ('human_api', 'system', 'human_direct'))
      FROM (SELECT coalesce(current_setting('app.current_actor_kind', true), '') AS k,
                   coalesce(current_setting('app.current_actor_subject', true), '') AS s) AS c
$fn$
"""

# A round only a person may close: a model's move, not out of a checking
# station, holding nothing, for a principal nobody named, in this round of
# the task (``task_leases.round_needs_person`` reads this function). Not
# inlined by the planner (its SET search_path forbids it, and a body with a
# subquery is not inlined either): each row calls it, an index scan on
# task_moves(task_id, work_round). Measured with EXPLAIN ANALYZE on the test
# database, a workspace of 20,000 tasks and 100,000 moves: about 14
# microseconds a call, so listing what waits for a person scans the
# workspace's tasks in about 300 ms (2,000 tasks: about 30 ms).
_ROUND_NEEDS_PERSON = """
CREATE FUNCTION task_round_needs_person(task uuid, round integer) RETURNS boolean
LANGUAGE sql STABLE SET search_path = public, pg_temp AS $fn$
    SELECT EXISTS (
        SELECT 1 FROM task_moves m
         WHERE m.task_id = task AND m.work_round = round
           AND NOT m.from_station
           AND m.mover_class IN ('agent', 'mediated')
           AND m.worker_id IS NULL
           AND NOT m.principal_named)
$fn$
"""

# A resolution is written once, dated by the database, and never undone nor
# rewritten: an open escalation is what keeps the agents off the task, and
# reopening it or resolving it again would rewrite what the person decided.
# A resolution names who resolved it; once resolved, its columns change
# only by the foreign key emptying an identity that is gone. Refused to a
# session armed as a model as well: a second line behind the service, not
# against a caller that arms the settings itself.
_RESOLVED_ONCE = """
CREATE FUNCTION task_escalations_resolved_once() RETURNS trigger
LANGUAGE plpgsql SET search_path = public, pg_temp AS $fn$
BEGIN
    IF OLD.resolved_at IS NOT NULL THEN
        IF NEW.resolved_at IS DISTINCT FROM OLD.resolved_at
           OR NEW.resolution IS DISTINCT FROM OLD.resolution
           OR (NEW.resolved_by_identity_id IS DISTINCT FROM OLD.resolved_by_identity_id
               AND NEW.resolved_by_identity_id IS NOT NULL) THEN
            RAISE EXCEPTION 'an escalation is resolved once, and stays resolved'
                USING ERRCODE = 'insufficient_privilege';
        END IF;
        RETURN NEW;
    END IF;
    IF NEW.resolved_at IS NULL THEN
        RETURN NEW;
    END IF;
    IF caller_is_model() THEN
        RAISE EXCEPTION 'an escalation is resolved by a person'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF NEW.resolved_by_identity_id IS NULL OR NEW.resolution IS NULL THEN
        RAISE EXCEPTION 'a resolution names who resolved it and what they decided'
            USING ERRCODE = 'check_violation';
    END IF;
    NEW.resolved_at := now();
    RETURN NEW;
END
$fn$
"""

# The message carries the escalation's reason after a fixed prefix, which
# the application reads back into its refusal (``db._refusal_from_trigger``).
# A task in a round only a person may close, in any state but one that
# closes the work, stays in that round and out of such a state for every
# model's write: a model does not delete it, archive it, move it into a
# state that closes the work, or reopen it into a new round (leaving a
# terminal state starts one). Any of these took the round off the person's
# view (``escalations.waiting_for_a_person``) with nobody having decided
# it; a model's other moves keep it there.
_GUARD_TASKS = """
CREATE FUNCTION tasks_waiting_guard() RETURNS trigger
LANGUAGE plpgsql SET search_path = public, pg_temp AS $fn$
DECLARE
    why text;
BEGIN
    IF NOT caller_is_model() THEN
        RETURN coalesce(NEW, OLD);
    END IF;
    IF TG_OP = 'UPDATE'
       AND NEW.state_id IS NOT DISTINCT FROM OLD.state_id
       AND NEW.deleted_at IS NOT DISTINCT FROM OLD.deleted_at
       AND NEW.is_archived IS NOT DISTINCT FROM OLD.is_archived
       AND NEW.work_round IS NOT DISTINCT FROM OLD.work_round THEN
        RETURN NEW;
    END IF;
    SELECT e.reason INTO why
      FROM task_escalations e
     WHERE e.task_id = OLD.id AND e.resolved_at IS NULL;
    IF why IS NULL
       AND (TG_OP = 'DELETE'
            OR (NEW.deleted_at IS NOT NULL AND OLD.deleted_at IS NULL)
            OR (NEW.is_archived AND NOT OLD.is_archived)
            OR NEW.work_round IS DISTINCT FROM OLD.work_round
            OR EXISTS (SELECT 1 FROM workflow_states s
                        WHERE s.id = NEW.state_id AND s.closes_work))
       AND NOT EXISTS (SELECT 1 FROM workflow_states s
                        WHERE s.id = OLD.state_id AND s.closes_work)
       AND task_round_needs_person(OLD.id, OLD.work_round) THEN
        why := 'round_needs_person';
    END IF;
    IF why IS NOT NULL THEN
        RAISE EXCEPTION 'task_escalated:%', why USING ERRCODE = 'MW001';
    END IF;
    RETURN coalesce(NEW, OLD);
END
$fn$
"""

# An UPDATE is the delete of the old row and the insert of the new one:
# re-pointing ``tag_id`` changes the project as much as the two would, and
# both rows are judged (fourth verification of task f17b0650).
_GUARD_TASK_TAGS = """
CREATE FUNCTION task_tags_waiting_guard() RETURNS trigger
LANGUAGE plpgsql SET search_path = public, pg_temp AS $fn$
DECLARE
    why text;
BEGIN
    IF NOT caller_is_model() THEN
        RETURN coalesce(NEW, OLD);
    END IF;
    IF TG_OP = 'UPDATE'
       AND NEW.task_id IS NOT DISTINCT FROM OLD.task_id
       AND NEW.tag_id IS NOT DISTINCT FROM OLD.tag_id THEN
        RETURN NEW;
    END IF;
    IF TG_OP IN ('UPDATE', 'DELETE') THEN
        SELECT e.reason INTO why
          FROM task_escalations e JOIN tags t ON t.id = OLD.tag_id AND t.kind = 'project'
         WHERE e.task_id = OLD.task_id AND e.resolved_at IS NULL;
    END IF;
    IF why IS NULL AND TG_OP IN ('INSERT', 'UPDATE') THEN
        SELECT e.reason INTO why
          FROM task_escalations e JOIN tags t ON t.id = NEW.tag_id AND t.kind = 'project'
         WHERE e.task_id = NEW.task_id AND e.resolved_at IS NULL;
    END IF;
    IF why IS NOT NULL THEN
        RAISE EXCEPTION 'task_escalated:%', why USING ERRCODE = 'MW001';
    END IF;
    RETURN coalesce(NEW, OLD);
END
$fn$
"""

# A model does not take a waiting task nor extend a possession of it: an
# insert, or an update that moves the deadline, changes the holder or the
# task, or revives a released row. What ends a possession passes. The
# services admit every such write in one place (``task_leases._admit``);
# this is the same rule for a write that does not go through it (fourth
# verification of task f17b0650: a renewal extended a waiting task).
_GUARD_TASK_LEASES = """
CREATE FUNCTION task_leases_waiting_guard() RETURNS trigger
LANGUAGE plpgsql SET search_path = public, pg_temp AS $fn$
DECLARE
    why text;
BEGIN
    IF NOT caller_is_model() THEN
        RETURN NEW;
    END IF;
    IF TG_OP = 'UPDATE'
       AND NEW.task_id IS NOT DISTINCT FROM OLD.task_id
       AND NEW.expires_at IS NOT DISTINCT FROM OLD.expires_at
       AND NEW.holder_worker_id IS NOT DISTINCT FROM OLD.holder_worker_id
       AND NEW.holder_user_id IS NOT DISTINCT FROM OLD.holder_user_id
       AND NEW.holder_identity_id IS NOT DISTINCT FROM OLD.holder_identity_id
       AND NEW.holder_token_id IS NOT DISTINCT FROM OLD.holder_token_id
       AND NOT (OLD.released_at IS NOT NULL AND NEW.released_at IS NULL) THEN
        RETURN NEW;
    END IF;
    SELECT e.reason INTO why
      FROM task_escalations e
     WHERE e.task_id = NEW.task_id AND e.resolved_at IS NULL;
    IF why IS NOT NULL THEN
        RAISE EXCEPTION 'task_escalated:%', why USING ERRCODE = 'MW001';
    END IF;
    RETURN NEW;
END
$fn$
"""


def downgrade() -> None:
    # Dropping the columns waits behind the same readers adding them did.
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.execute("DROP TRIGGER trg_task_leases_waiting_guard ON task_leases")
    op.execute("DROP TRIGGER trg_task_tags_waiting_guard ON task_tags")
    op.execute("DROP TRIGGER trg_tasks_waiting_guard ON tasks")
    op.execute("DROP FUNCTION task_leases_waiting_guard()")
    op.execute("DROP FUNCTION task_tags_waiting_guard()")
    op.execute("DROP FUNCTION tasks_waiting_guard()")
    op.execute("DROP FUNCTION task_round_needs_person(uuid, integer)")
    op.drop_table(_T)
    op.execute("DROP FUNCTION task_escalations_resolved_once()")
    op.execute("DROP FUNCTION caller_is_model()")
    op.drop_constraint(op.f("ck_tasks_budget_not_negative"), "tasks", type_="check")
    op.drop_column("tasks", "budget_seconds")
    op.drop_column("tasks", "budget_credits")
    op.drop_column("tasks", "budget_tokens")
    op.drop_constraint(
        op.f("ck_workflow_defs_escalate_after_failures_positive"), "workflow_defs", type_="check"
    )
    op.drop_column("workflow_defs", "escalate_after_failures")
