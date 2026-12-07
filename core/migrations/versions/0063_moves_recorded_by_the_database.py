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
    verification of task b871a510). Which assistant is the runtime is fixed
    when the row is written: a trigger refuses any change of the flag, and
    an insert that sets it for an assistant a token already names (eighth
    verification: an assistant holding a live token was made the runtime
    by one UPDATE). Nor is it deleted: a trigger refuses a DELETE aimed at
    it to every session that armed a caller, a person and the system
    included, and the delete its workspace or owner cascades to a model;
    a migration, which arms none, may (ninth verification: the application
    role deleted it by SQL).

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

``tasks_record_move()`` also records a handoff, a ``handoff`` row in the
round the task enters (the setting ``app.move_handed_over``), and
``task_leases_record_take()`` a possession: the insert of a lease writes a
``take`` with its holder, round and station flag. The authors of a round
are read from ``task_moves`` alone, which the application may only append
to (migration 0060): one UPDATE of ``tasks.handed_over_by_worker_id`` and
two DELETEs, of the leases and of the moves, erased an author, which then
closed its own work (tenth verification of task b871a510). The column is
dropped, its value backfilled as a handoff, and every lease on record as a
take.

``task_leases_only_forward()`` and the privileges on ``task_leases``
    The budget of a task is summed from its leases: the costs the holders
    reported, and the seconds from ``acquired_at`` to ``released_at`` (or
    to now). The application keeps no DELETE on the table, and UPDATE only
    of the columns a renewal, a release and a reported cost write
    (``_extend``, ``_end_leases``, ``release_on_transition``): the
    deadline, the release, the costs, ``version`` and ``updated_at``. The
    trigger holds the rest against every session, whatever settings it
    armed: a lease is born live, and its ``acquired_at`` is never after the
    database's now; a release is dated no earlier than now and is never
    undone nor rewritten, nor is a released lease renewed; a cost is not
    negative and never goes down; the task, the round, the station flag and
    ``acquired_at`` never change, and the worker, the user, the principal
    and the state only to nothing, when the foreign key empties one that is
    gone. Those keys were CASCADE on the user and the state: deleting a
    state no task is in (``workflow.update_workflow``) took the possessions
    taken in it, and their spend, with it (eleventh verification). They are
    SET NULL, and a lease names nobody, or no state, rather than vanish. So
    no write takes spend away from a task.

``tasks_round_only_on_reopen()``
    ``tasks.work_round`` changes by one, and only in the write that
    reopens the task as the code defines it (``services.tasks.reopens``:
    out of a state that is terminal or closes the work into one that is
    neither), and every reopen moves it. The application writes the
    column, so the rule is a trigger for every session: one UPDATE moving
    the round took every author of the work away (eleventh verification).

``task_verifications``
    The record of the checks, from which the send-backs are counted, is
    inserted and read by the application, which deletes none and updates
    only the three columns a reopen writes (``verifications.mark_reopened``,
    measured). ``task_verifications_reopened_once()`` dates a reopen by the
    database, and keeps it, and the rest of the record, as written.

``task_verifications.authors_known``, ``reopen_cause``
    A round a model whose principal nobody named worked in has no authors
    the server can list: the record says so instead of listing every
    worker. A reopen says whether it was a reopen of the work or a person
    changing the workflow (``reconfiguration``), which the rate of escaped
    defects leaves out.

``person_decisions`` and ``person_decision_tasks``
    A person's decision not to do a set of tasks (``wontfix``), written as
    an act: who decided, why, which tasks. A model closing one of them as
    ``wontfix`` cites the decision, where it used to cite a comment whose
    text named the task (eighth verification of task b871a510). A trigger
    on each table admits a row only from a session acting as a person, for
    that person's own identity in the workspace; the application role may
    insert and read them, never update or delete them. A task joins a
    decision at the round the service read when the person decided: a
    round that changed since (a reopen committed in between) is refused,
    not overwritten (tenth verification).

``<table>_born()`` and the insert of the tables of evidence
    The application inserts only the columns its code names
    (``INSERT_COLUMNS_WRITTEN``, measured), and a trigger before each
    insert writes the row open and dated by the database, for every
    session: an escalation unresolved, a check not reopened, a decision not
    revoked, a move dated now; a lease is held, taken now, in the task's
    round and flagged by its state, with nothing renewed or reported. An
    escalation inserted already resolved in 2100 kept the count of
    send-backs, read since the latest resolution, from ever reaching the
    threshold (twelfth verification).

Revision ID: 0063
Revises: 0062
Create Date: 2026-12-07
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID as PG_UUID

from mycelium_core.migration_rls import create_owner_session_policy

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
    op.execute(_RUNTIME_FIXED)
    op.execute(_RUNTIME_KEPT)
    op.execute(
        "CREATE TRIGGER trg_ai_assistants_workspace_runtime_kept BEFORE DELETE ON ai_assistants "
        "FOR EACH ROW EXECUTE FUNCTION ai_assistants_workspace_runtime_kept()"
    )
    op.execute(
        "CREATE TRIGGER trg_ai_assistants_workspace_runtime_fixed "
        "BEFORE INSERT OR UPDATE OF is_workspace_runtime ON ai_assistants "
        "FOR EACH ROW EXECUTE FUNCTION ai_assistants_workspace_runtime_fixed()"
    )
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
    op.execute(_RECORD_TAKE)
    op.execute(
        "CREATE TRIGGER trg_task_leases_record_take AFTER INSERT ON task_leases "
        "FOR EACH ROW EXECUTE FUNCTION task_leases_record_take()"
    )
    op.execute(_LEASE_ONLY_FORWARD)
    op.execute(
        "CREATE TRIGGER trg_task_leases_only_forward BEFORE INSERT OR UPDATE ON task_leases "
        "FOR EACH ROW EXECUTE FUNCTION task_leases_only_forward()"
    )
    _authors_from_the_moves()
    _create_person_decisions()
    _evidence_kept()


# The takes of the leases on record, written as the trigger writes one: the
# principal only for a lease taken with a token. ``where`` filters the
# leases (the tests record one planted lease the same way).
TAKES_FROM_LEASES = """
INSERT INTO task_moves (id, org_id, task_id, work_round, from_state_id, into_state_id,
                        from_station, mover_class, worker_id, principal_identity_id,
                        principal_named, moved_at, kind)
SELECT gen_random_uuid(), l.org_id, l.task_id, l.work_round, l.state_id, l.state_id,
       l.in_station,
       CASE WHEN l.holder_token_id IS NULL AND l.holder_worker_id IS NULL
            THEN 'person' ELSE 'agent' END,
       l.holder_worker_id,
       CASE WHEN l.holder_token_id IS NOT NULL THEN l.holder_identity_id END,
       true, l.acquired_at, 'take'
  FROM task_leases l
 WHERE {where}
"""


def _authors_from_the_moves() -> None:
    # Every lease on record is a take: the authors the leases made, the
    # moves now make.
    op.execute(TAKES_FROM_LEASES.format(where="true"))
    # The handoff the column held is a move into the task's station, in its
    # round, by that worker.
    op.execute(
        """
        INSERT INTO task_moves (id, org_id, task_id, work_round, from_state_id, into_state_id,
                                from_station, mover_class, worker_id, principal_identity_id,
                                principal_named, moved_at, kind)
        SELECT gen_random_uuid(), t.org_id, t.id, t.work_round, NULL, t.state_id,
               true, 'agent', t.handed_over_by_worker_id, NULL, true, now(), 'handoff'
          FROM tasks t
         WHERE t.handed_over_by_worker_id IS NOT NULL
        """
    )
    op.drop_column("tasks", "handed_over_by_worker_id")
    op.execute("REVOKE DELETE, UPDATE ON TABLE task_leases FROM mycelium_app")
    op.execute(
        f"GRANT UPDATE ({', '.join(LEASE_COLUMNS_WRITTEN)}) ON TABLE task_leases TO mycelium_app"
    )


# The columns of a lease the application writes, measured on the code: a
# renewal (``task_leases._extend``: the deadline), a release
# (``_end_leases``, by the holder, the owner, a move or the sweep), the cost
# the holder reports (``release_on_transition``), and the version and the
# timestamp every write bumps. Nothing else of a lease is the
# application's to change.
LEASE_COLUMNS_WRITTEN = (
    "expires_at",
    "renewed_at",
    "released_at",
    "release_reason",
    "cost_tokens",
    "cost_credits",
    "version",
    "updated_at",
)


# The keys of a lease that the delete of a user or of a state emptied rather
# than took the lease with them.
_LEASE_KEYS = (("holder_user_id", "users"), ("state_id", "workflow_states"))
# The columns of a check's record the application writes, measured on the
# code: the reopen (``verifications.mark_reopened``).
VERIFICATION_COLUMNS_WRITTEN = ("reopened_at", "reopened_by_identity_id", "reopen_cause")


def _evidence_kept() -> None:
    for column, table in _LEASE_KEYS:
        name = f"fk_task_leases_{column}_{table}"
        op.drop_constraint(name, "task_leases", type_="foreignkey")
        op.alter_column("task_leases", column, nullable=True)
        op.create_foreign_key(name, "task_leases", table, [column], ["id"], ondelete="SET NULL")
    op.execute(_ROUND_ONLY_ON_REOPEN)
    op.execute(
        "CREATE TRIGGER trg_tasks_round_only_on_reopen BEFORE UPDATE ON tasks "
        "FOR EACH ROW EXECUTE FUNCTION tasks_round_only_on_reopen()"
    )
    op.execute("REVOKE UPDATE, DELETE ON TABLE task_verifications FROM mycelium_app")
    op.execute(
        f"GRANT UPDATE ({', '.join(VERIFICATION_COLUMNS_WRITTEN)}) "
        "ON TABLE task_verifications TO mycelium_app"
    )
    op.execute(_VERIFICATION_REOPENED_ONCE)
    op.execute(
        "CREATE TRIGGER trg_task_verifications_reopened_once BEFORE UPDATE ON task_verifications "
        "FOR EACH ROW EXECUTE FUNCTION task_verifications_reopened_once()"
    )
    for table, body in _BORN.items():
        op.execute(
            f"CREATE FUNCTION {table}_born() RETURNS trigger LANGUAGE plpgsql "
            f"SET search_path = public, pg_temp AS $fn$ BEGIN {body} RETURN NEW; END $fn$"
        )
        op.execute(
            f"CREATE TRIGGER trg_{table}_born BEFORE INSERT ON {table} "
            f"FOR EACH ROW EXECUTE FUNCTION {table}_born()"
        )
    for table, columns in INSERT_COLUMNS_WRITTEN.items():
        op.execute(f"REVOKE INSERT ON TABLE {table} FROM mycelium_app")
        op.execute(f"GRANT INSERT ({', '.join(columns)}) ON TABLE {table} TO mycelium_app")


def _evidence_kept_back() -> None:
    # The keys of a lease stay SET NULL and nullable: a lease whose state or
    # user is gone is spend and a take, and the revision below has no row to
    # hold it in otherwise (as migration 0060's downgrade keeps the arcs).
    for table in INSERT_COLUMNS_WRITTEN:
        op.execute(f"GRANT INSERT ON TABLE {table} TO mycelium_app")
    for table in _BORN:
        op.execute(f"DROP TRIGGER trg_{table}_born ON {table}")
        op.execute(f"DROP FUNCTION {table}_born()")
    op.execute("DROP TRIGGER trg_task_verifications_reopened_once ON task_verifications")
    op.execute("DROP FUNCTION task_verifications_reopened_once()")
    op.execute("GRANT UPDATE, DELETE ON TABLE task_verifications TO mycelium_app")
    op.execute("DROP TRIGGER trg_tasks_round_only_on_reopen ON tasks")
    op.execute("DROP FUNCTION tasks_round_only_on_reopen()")


# What a row of evidence is when it is written, whatever the insert names:
# dated by the database, and open (nothing closed, resolved, reopened or
# revoked yet). A row born closed and dated by its caller was the twelfth
# verification's: an escalation inserted already resolved in 2100 kept the
# count of send-backs from reaching the threshold. ``task_leases`` holds its own birth in
# ``task_leases_only_forward``; a decision is dated by
# ``person_decisions_by_a_person``; ``person_decision_tasks`` has no date and
# its round is checked by ``person_decision_tasks_by_its_person``.
_BORN = {
    "task_moves": "NEW.moved_at := now();",
    "task_escalations": (
        "NEW.raised_at := now(); NEW.resolved_at := NULL; "
        "NEW.resolved_by_identity_id := NULL; NEW.resolution := NULL;"
    ),
    "task_verifications": (
        "NEW.recorded_at := now(); NEW.reopened_at := NULL; "
        "NEW.reopened_by_identity_id := NULL; NEW.reopen_cause := NULL;"
    ),
    "person_decisions": ("NEW.revoked_at := NULL; NEW.revoked_by_identity_id := NULL;"),
}

# The columns of each table of evidence the application's inserts name,
# measured on the code (the statements the server sends, logged over the
# suites that write them, and the inserts of the triggers that record the
# moves and the takes, which run as the application). An ORM insert names a
# column it leaves empty too, so a column listed is not a column the caller
# fills; what it may not fill, the trigger of the table's birth empties.
INSERT_COLUMNS_WRITTEN = {
    "task_leases": (
        "id",
        "org_id",
        "task_id",
        "holder_worker_id",
        "holder_user_id",
        "holder_identity_id",
        "holder_token_id",
        "state_id",
        "acquired_at",
        "expires_at",
        "renewed_at",
        "released_at",
        "release_reason",
        "fence",
        "work_round",
        "in_station",
        "cost_tokens",
        "cost_credits",
        "version",
    ),
    "task_moves": (
        "id",
        "org_id",
        "task_id",
        "work_round",
        "from_state_id",
        "into_state_id",
        "from_station",
        "mover_class",
        "worker_id",
        "principal_identity_id",
        "principal_named",
        "moved_at",
        "kind",
    ),
    "task_escalations": (
        "id",
        "org_id",
        "task_id",
        "reason",
        "proposal",
        "detail",
        "work_round",
        "raised_by_identity_id",
        "worker_id",
    ),
    "task_verifications": (
        "id",
        "org_id",
        "task_id",
        "work_round",
        "outcome",
        "from_state_id",
        "into_state_id",
        "checker_class",
        "checker_identity_id",
        "worker_id",
        "model",
        "provider",
        "author_worker_ids",
        "author_models",
        "authors_known",
        "sha",
        "commands",
        "cause",
        "decision_id",
        "cost_tokens",
        "cost_credits",
        "held_seconds",
        "reopened_at",
        "reopened_by_identity_id",
        "reopen_cause",
    ),
    "person_decisions": (
        "id",
        "org_id",
        "decided_by_identity_id",
        "kind",
        "reason",
        "revoked_at",
        "revoked_by_identity_id",
    ),
    "person_decision_tasks": ("org_id", "decision_id", "task_id", "work_round"),
}

_ROUND_ONLY_ON_REOPEN = """
CREATE FUNCTION tasks_round_only_on_reopen() RETURNS trigger
LANGUAGE plpgsql SET search_path = public, pg_temp AS $fn$
DECLARE
    was_ending boolean := false;
    now_ending boolean := false;
    reopening boolean := false;
BEGIN
    IF NEW.state_id IS DISTINCT FROM OLD.state_id THEN
        SELECT s.is_terminal OR s.closes_work INTO was_ending
          FROM workflow_states s WHERE s.id = OLD.state_id;
        SELECT s.is_terminal OR s.closes_work INTO now_ending
          FROM workflow_states s WHERE s.id = NEW.state_id;
        reopening := coalesce(was_ending, false) AND NOT coalesce(now_ending, false);
    END IF;
    IF NEW.work_round IS DISTINCT FROM OLD.work_round + reopening::int THEN
        RAISE EXCEPTION 'a task starts a new round by a reopen, and only by one'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    RETURN NEW;
END
$fn$
"""

_VERIFICATION_REOPENED_ONCE = """
CREATE FUNCTION task_verifications_reopened_once() RETURNS trigger
LANGUAGE plpgsql SET search_path = public, pg_temp AS $fn$
DECLARE
    _KEYS_AND_REOPEN text[] := ARRAY['reopened_at', 'reopened_by_identity_id', 'reopen_cause',
                                     'from_state_id', 'into_state_id', 'worker_id',
                                     'checker_identity_id', 'decision_id'];
BEGIN
    -- What a check recorded never changes; a key only to nothing, when the
    -- foreign key empties one that is gone.
    IF to_jsonb(NEW) - _KEYS_AND_REOPEN IS DISTINCT FROM to_jsonb(OLD) - _KEYS_AND_REOPEN
       OR (NEW.from_state_id IS DISTINCT FROM OLD.from_state_id
           AND NEW.from_state_id IS NOT NULL)
       OR (NEW.into_state_id IS DISTINCT FROM OLD.into_state_id
           AND NEW.into_state_id IS NOT NULL)
       OR (NEW.worker_id IS DISTINCT FROM OLD.worker_id AND NEW.worker_id IS NOT NULL)
       OR (NEW.checker_identity_id IS DISTINCT FROM OLD.checker_identity_id
           AND NEW.checker_identity_id IS NOT NULL)
       OR (NEW.decision_id IS DISTINCT FROM OLD.decision_id AND NEW.decision_id IS NOT NULL)
    THEN
        RAISE EXCEPTION 'a check is recorded as it was'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF OLD.reopened_at IS NOT NULL THEN
        IF NEW.reopened_at IS DISTINCT FROM OLD.reopened_at
           OR NEW.reopen_cause IS DISTINCT FROM OLD.reopen_cause
           OR (NEW.reopened_by_identity_id IS DISTINCT FROM OLD.reopened_by_identity_id
               AND NEW.reopened_by_identity_id IS NOT NULL) THEN
            RAISE EXCEPTION 'a reopen is recorded once'
                USING ERRCODE = 'insufficient_privilege';
        END IF;
    ELSIF NEW.reopened_at IS NOT NULL THEN
        NEW.reopened_at := now();
    END IF;
    RETURN NEW;
END
$fn$
"""


def _authors_back_on_the_task() -> None:
    op.execute("GRANT DELETE, UPDATE ON TABLE task_leases TO mycelium_app")
    op.add_column(
        "tasks",
        sa.Column(
            "handed_over_by_worker_id",
            PG_UUID(as_uuid=True),
            sa.ForeignKey(
                "agent_workers.id",
                ondelete="SET NULL",
                name="fk_tasks_handed_over_by_worker_id_agent_workers",
            ),
            nullable=True,
        ),
    )
    # The takes and the handoffs are this revision's: the revision below
    # reads the leases and the column.
    # The last handoff into the task's station in its round, as the column
    # held it.
    op.execute(
        """
        UPDATE tasks t
           SET handed_over_by_worker_id = (
                 SELECT m.worker_id FROM task_moves m
                  WHERE m.task_id = t.id AND m.kind = 'handoff'
                    AND m.work_round = t.work_round AND m.into_state_id = t.state_id
                  ORDER BY m.moved_at DESC, m.id LIMIT 1)
        """
    )
    op.execute("DELETE FROM task_moves WHERE kind IN ('take', 'handoff')")


_ORG_PRED = "org_id = (NULLIF(current_setting('app.current_org'::text, true), ''::text))::uuid"
_PD = "person_decisions"
_PDT = "person_decision_tasks"


def _create_person_decisions() -> None:
    op.create_table(
        _PD,
        sa.Column("id", PG_UUID(as_uuid=True), nullable=False),
        sa.Column("org_id", PG_UUID(as_uuid=True), nullable=False),
        sa.Column("decided_by_identity_id", PG_UUID(as_uuid=True), nullable=True),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_by_identity_id", PG_UUID(as_uuid=True), nullable=True),
        sa.PrimaryKeyConstraint("id", name=op.f(f"pk_{_PD}")),
        sa.ForeignKeyConstraint(
            ["org_id"],
            ["organizations.id"],
            name=op.f(f"fk_{_PD}_org_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["decided_by_identity_id"],
            ["identities.id"],
            name=op.f(f"fk_{_PD}_decided_by_identity_id_identities"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["revoked_by_identity_id"],
            ["identities.id"],
            name=op.f(f"fk_{_PD}_revoked_by_identity_id_identities"),
            ondelete="SET NULL",
        ),
        sa.CheckConstraint("kind IN ('wontfix')", name=op.f(f"ck_{_PD}_kind_known")),
        sa.CheckConstraint("length(btrim(reason)) > 0", name=op.f(f"ck_{_PD}_reason_given")),
    )
    op.create_index(op.f(f"ix_{_PD}_org_id"), _PD, ["org_id"])
    op.create_table(
        _PDT,
        sa.Column("org_id", PG_UUID(as_uuid=True), nullable=False),
        sa.Column("decision_id", PG_UUID(as_uuid=True), nullable=False),
        sa.Column("task_id", PG_UUID(as_uuid=True), nullable=False),
        # The task's round when the person decided: the decision is about
        # that work, and a reopen starts other work it says nothing about.
        sa.Column("work_round", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("decision_id", "task_id", name=op.f(f"pk_{_PDT}")),
        sa.ForeignKeyConstraint(
            ["org_id"],
            ["organizations.id"],
            name=op.f(f"fk_{_PDT}_org_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["decision_id"],
            ["person_decisions.id"],
            name=op.f(f"fk_{_PDT}_decision_id_person_decisions"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["task_id"], ["tasks.id"], name=op.f(f"fk_{_PDT}_task_id_tasks"), ondelete="CASCADE"
        ),
    )
    op.create_index(op.f(f"ix_{_PDT}_org_id"), _PDT, ["org_id"])
    op.create_index(op.f(f"ix_{_PDT}_task_id"), _PDT, ["task_id"])
    # The decision a ``wontfix`` close carried out, kept by its record.
    op.add_column(
        "task_verifications",
        sa.Column("decision_id", PG_UUID(as_uuid=True), nullable=True),
    )
    op.create_foreign_key(
        op.f("fk_task_verifications_decision_id_person_decisions"),
        "task_verifications",
        _PD,
        ["decision_id"],
        ["id"],
        ondelete="SET NULL",
    )
    for t in (_PD, _PDT):
        op.execute(f"ALTER TABLE {t} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {t} FORCE ROW LEVEL SECURITY")
        op.execute(f"CREATE POLICY p_{t} ON {t} USING ({_ORG_PRED}) WITH CHECK ({_ORG_PRED})")
        create_owner_session_policy(op.get_bind(), t)
        # Written once and kept: no delete by the application, and no update
        # but a decision's revocation.
        op.execute(f"GRANT SELECT, INSERT ON TABLE {t} TO mycelium_app")
    op.execute(f"GRANT UPDATE (revoked_at) ON TABLE {_PD} TO mycelium_app")
    op.execute(_CALLER_IS_PERSON)
    op.execute("GRANT EXECUTE ON FUNCTION caller_person_identity(uuid) TO mycelium_app")
    op.execute(_DECISION_BY_A_PERSON)
    op.execute(_DECISION_TASK_BY_ITS_PERSON)
    op.execute(_DECISION_REVOKED_BY_A_PERSON)
    op.execute(
        f"CREATE TRIGGER trg_{_PD}_by_a_person BEFORE INSERT ON {_PD} "
        "FOR EACH ROW EXECUTE FUNCTION person_decisions_by_a_person()"
    )
    op.execute(
        f"CREATE TRIGGER trg_{_PD}_revoked_by_a_person BEFORE UPDATE ON {_PD} "
        "FOR EACH ROW EXECUTE FUNCTION person_decisions_revoked_by_a_person()"
    )
    op.execute(
        f"CREATE TRIGGER trg_{_PDT}_by_its_person BEFORE INSERT ON {_PDT} "
        "FOR EACH ROW EXECUTE FUNCTION person_decision_tasks_by_its_person()"
    )


# The person a session acts as, in a workspace: their identity there, when
# the session is a person's own (``human_api`` with no subject, as
# ``services.caller.classify`` reads it: not the system, not a model, not a
# person's words turned into calls by one); NULL otherwise.
_CALLER_IS_PERSON = """
CREATE FUNCTION caller_person_identity(org uuid) RETURNS uuid
LANGUAGE sql STABLE SET search_path = public, pg_temp AS $fn$
    SELECT i.id
      FROM identities i
     WHERE i.org_id = org
       AND i.kind = 'user'
       AND i.user_id = NULLIF(current_setting('app.current_user', true), '')::uuid
       AND coalesce(current_setting('app.current_actor_kind', true), '') = 'human_api'
       AND coalesce(current_setting('app.current_actor_subject', true), '') = ''
$fn$
"""

# A decision is the person's who writes it, written now: who decided is the
# session's own person, whatever the insert names, and when is the
# transaction's time, so the tasks of the decision can only be added in the
# transaction that wrote it.
_DECISION_BY_A_PERSON = """
CREATE FUNCTION person_decisions_by_a_person() RETURNS trigger
LANGUAGE plpgsql SET search_path = public, pg_temp AS $fn$
DECLARE
    me uuid := caller_person_identity(NEW.org_id);
BEGIN
    IF me IS NULL OR NEW.decided_by_identity_id IS DISTINCT FROM me THEN
        RAISE EXCEPTION 'a decision is written by the person who decides'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    NEW.created_at := now();
    RETURN NEW;
END
$fn$
"""

# A task joins a decision only from the session of the person who decided,
# in the transaction that wrote the decision, and from the decision's own
# workspace: nobody adds a task to a decision a person already made. The
# round the insert names is the one the service read when the person
# decided, and the task must still be in it: a reopen committed in between
# starts work the person had not seen, and the decision is refused rather
# than moved onto it (tenth verification). The refusal is the application's
# (``db._refusal_from_trigger``, SQLSTATE MW002).
_DECISION_TASK_BY_ITS_PERSON = """
CREATE FUNCTION person_decision_tasks_by_its_person() RETURNS trigger
LANGUAGE plpgsql SET search_path = public, pg_temp AS $fn$
DECLARE
    rnd integer;
BEGIN
    SELECT t.work_round INTO rnd
      FROM person_decisions d JOIN tasks t ON t.id = NEW.task_id
     WHERE d.id = NEW.decision_id
       AND d.org_id = NEW.org_id AND t.org_id = NEW.org_id
       AND d.created_at = now()
       AND d.decided_by_identity_id = caller_person_identity(NEW.org_id);
    IF NOT FOUND THEN
        RAISE EXCEPTION 'a decision''s tasks are written with it, by the person who decides'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF NEW.work_round IS DISTINCT FROM rnd THEN
        RAISE EXCEPTION 'decision_round_changed: the task left the round the person decided on'
            USING ERRCODE = 'MW002';
    END IF;
    RETURN NEW;
END
$fn$
"""

# A decision is revoked once, by a person of its workspace, and never
# restored: the revocation is dated by the transaction and names the
# person whose session writes it. The application may update no column but
# revoked_at (the grant); any other update is the foreign keys emptying an
# identity that is gone, which is not judged.
_DECISION_REVOKED_BY_A_PERSON = """
CREATE FUNCTION person_decisions_revoked_by_a_person() RETURNS trigger
LANGUAGE plpgsql SET search_path = public, pg_temp AS $fn$
DECLARE
    me uuid;
BEGIN
    IF NEW.revoked_at IS NOT DISTINCT FROM OLD.revoked_at THEN
        RETURN NEW;
    END IF;
    me := caller_person_identity(OLD.org_id);
    IF me IS NULL OR OLD.revoked_at IS NOT NULL OR NEW.revoked_at IS NULL THEN
        RAISE EXCEPTION 'a decision is revoked once, by a person'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    NEW.revoked_at := now();
    NEW.revoked_by_identity_id := me;
    RETURN NEW;
END
$fn$
"""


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


# Being the runtime is decided once, at the insert, for an assistant no
# token names: turning an assistant that holds a credential into the
# runtime would hand that credential every run of a task bound to no
# assistant, and turning the runtime into an ordinary assistant would let
# it be given one. The foreign key of ``agent_tokens`` keeps a token from
# naming an assistant before its row exists; the insert asks anyway, so the
# rule does not rest on that key staying immediate.
_RUNTIME_FIXED = """
CREATE FUNCTION ai_assistants_workspace_runtime_fixed() RETURNS trigger
LANGUAGE plpgsql SET search_path = public, pg_temp AS $fn$
BEGIN
    IF TG_OP = 'UPDATE' THEN
        IF NEW.is_workspace_runtime IS DISTINCT FROM OLD.is_workspace_runtime THEN
            RAISE EXCEPTION 'which assistant is the workspace runtime is fixed at its insert'
                USING ERRCODE = 'check_violation';
        END IF;
    ELSIF NEW.is_workspace_runtime
          AND EXISTS (SELECT 1 FROM agent_tokens t WHERE t.assistant_id = NEW.id) THEN
        RAISE EXCEPTION 'the workspace runtime takes no token'
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END
$fn$
"""


# The runtime stays as long as its workspace. A DELETE aimed at it (the
# trigger at depth 1) is refused to every session that armed a caller kind;
# one its workspace's or its owner's delete cascades to (depth above 1)
# only to a model, which deleting those is not its to do either. A session
# that armed nothing (a migration, the owner's maintenance) is not judged.
_RUNTIME_KEPT = """
CREATE FUNCTION ai_assistants_workspace_runtime_kept() RETURNS trigger
LANGUAGE plpgsql SET search_path = public, pg_temp AS $fn$
BEGIN
    IF OLD.is_workspace_runtime
       AND coalesce(current_setting('app.current_actor_kind', true), '') <> ''
       AND (pg_trigger_depth() = 1 OR caller_is_model()) THEN
        RAISE EXCEPTION 'the workspace runtime is deleted only with its workspace'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    RETURN OLD;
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
    h boolean := false;
    cls text;
BEGIN
    IF armed THEN
        w := coalesce(current_setting('app.move_worker', true), '');
        p := coalesce(current_setting('app.move_principal', true), '');
        h := coalesce(current_setting('app.move_handed_over', true), '') = 'true' AND w <> '';
        PERFORM set_config('app.move_task', '', true),
                set_config('app.move_worker', '', true),
                set_config('app.move_principal', '', true),
                set_config('app.move_handed_over', '', true);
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
                            principal_named, moved_at, kind)
    SELECT gen_random_uuid(), NEW.org_id, NEW.id, OLD.work_round, OLD.state_id, NEW.state_id,
           coalesce((SELECT ws.checks_work FROM workflow_states ws WHERE ws.id = OLD.state_id),
                    false),
           cls, NULLIF(w, '')::uuid, NULLIF(p, '')::uuid, p <> '', now(), 'move';
    -- The handoff is of the round the task enters (a move records the one
    -- it leaves, which a reopen moves on).
    IF h THEN
        INSERT INTO task_moves (id, org_id, task_id, work_round, from_state_id, into_state_id,
                                from_station, mover_class, worker_id, principal_identity_id,
                                principal_named, moved_at, kind)
        VALUES (gen_random_uuid(), NEW.org_id, NEW.id, NEW.work_round, OLD.state_id,
                NEW.state_id, true, cls, w::uuid, NULLIF(p, '')::uuid, p <> '', now(),
                'handoff');
    END IF;
    RETURN NULL;
END
$fn$
"""

# A possession taken is recorded as a take, from the lease the insert
# wrote: its holder's worker, the round and the station flag the insert
# read, and the principal of a lease taken with a token (an assistant's or
# a person's credential, which makes every worker of that principal an
# author of the round when no worker took it). A person's own lease, with
# no token, names no principal: it is the person's work. The caller's class
# is recorded as the moves record it, for the reader of the log only.
_RECORD_TAKE = """
CREATE FUNCTION task_leases_record_take() RETURNS trigger
LANGUAGE plpgsql SET search_path = public, pg_temp AS $fn$
DECLARE
    k text := coalesce(current_setting('app.current_actor_kind', true), '');
    s text := coalesce(current_setting('app.current_actor_subject', true), '');
BEGIN
    INSERT INTO task_moves (id, org_id, task_id, work_round, from_state_id, into_state_id,
                            from_station, mover_class, worker_id, principal_identity_id,
                            principal_named, moved_at, kind)
    VALUES (gen_random_uuid(), NEW.org_id, NEW.task_id, NEW.work_round, NEW.state_id,
            NEW.state_id, NEW.in_station,
            CASE
                WHEN k = '' THEN 'system'
                WHEN k = 'human_api' AND s = '' THEN 'person'
                WHEN k = 'human_telegram' THEN 'mediated'
                WHEN k IN ('system', 'human_direct') AND s = '' THEN 'system'
                ELSE 'agent'
            END,
            NEW.holder_worker_id,
            CASE WHEN NEW.holder_token_id IS NOT NULL THEN NEW.holder_identity_id END,
            true, now(), 'take');
    RETURN NULL;
END
$fn$
"""


# A refusal is insufficient_privilege, as a column the application is not
# granted is: the lease is spent or not, whoever asks.
_LEASE_ONLY_FORWARD = """
CREATE FUNCTION task_leases_only_forward() RETURNS trigger
LANGUAGE plpgsql SET search_path = public, pg_temp AS $fn$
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
        -- by its state, never renewed, nothing reported yet.
        NEW.acquired_at := now();
        NEW.created_at := now();
        NEW.updated_at := now();
        NEW.renewed_at := NULL;
        NEW.cost_tokens := NULL;
        NEW.cost_credits := NULL;
        NEW.work_round := (SELECT t.work_round FROM tasks t WHERE t.id = NEW.task_id);
        NEW.in_station := coalesce(
            (SELECT s.checks_work FROM workflow_states s WHERE s.id = NEW.state_id), false);
        RETURN NEW;
    END IF;
    IF NEW.task_id IS DISTINCT FROM OLD.task_id
       OR NEW.acquired_at IS DISTINCT FROM OLD.acquired_at
       OR NEW.work_round IS DISTINCT FROM OLD.work_round
       OR NEW.in_station IS DISTINCT FROM OLD.in_station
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
        NEW.released_at := greatest(NEW.released_at, now());
    END IF;
    RETURN NEW;
END
$fn$
"""


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    _evidence_kept_back()
    op.drop_constraint(
        op.f("fk_task_verifications_decision_id_person_decisions"),
        "task_verifications",
        type_="foreignkey",
    )
    op.drop_column("task_verifications", "decision_id")
    op.drop_table(_PDT)
    op.drop_table(_PD)
    op.execute("DROP FUNCTION person_decision_tasks_by_its_person()")
    op.execute("DROP FUNCTION person_decisions_revoked_by_a_person()")
    op.execute("DROP FUNCTION person_decisions_by_a_person()")
    op.execute("DROP FUNCTION caller_person_identity(uuid)")
    op.execute("DROP TRIGGER trg_task_leases_only_forward ON task_leases")
    op.execute("DROP FUNCTION task_leases_only_forward()")
    op.execute("DROP TRIGGER trg_task_leases_record_take ON task_leases")
    op.execute("DROP FUNCTION task_leases_record_take()")
    _authors_back_on_the_task()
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
    op.execute("DROP TRIGGER trg_ai_assistants_workspace_runtime_kept ON ai_assistants")
    op.execute("DROP FUNCTION ai_assistants_workspace_runtime_kept()")
    op.execute("DROP TRIGGER trg_ai_assistants_workspace_runtime_fixed ON ai_assistants")
    op.execute("DROP FUNCTION ai_assistants_workspace_runtime_fixed()")
    op.drop_constraint(
        op.f("ck_ai_assistants_workspace_runtime_unscoped"), "ai_assistants", type_="check"
    )
    op.execute("DELETE FROM ai_assistants WHERE is_workspace_runtime")
    op.drop_index("uq_ai_assistants_workspace_runtime", table_name="ai_assistants")
    op.drop_column("ai_assistants", "is_workspace_runtime")
