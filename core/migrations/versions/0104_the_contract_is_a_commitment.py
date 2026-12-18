"""The task's contract as a commitment, the two lists of a verdict, and the
round no other worker can check (task 7e6e9af5, docs/adr/0124).

Before this revision the acceptance of a task was prose in its description,
which any member, the author model of the round included, could rewrite
between the take and the check; and the record of a check held one list of
commands whose red exits could be an attack the checker expected or a
failure it closed over (40 of the 77 closes models made from 8 to 16
December 2026 carried at least one command that did not exit 0: 75 of 204
commands, 72 exiting 1 and 3 exiting 2; task_check_log, read 2026-12-18).

``task_contract_revisions``
    The contract, as numbered assertions each binding a command or declared
    a judgment, plus optional sections. One row per revision, appended: the
    application's role may insert and read, never update nor delete, so a
    revision once written is the evidence of who wrote what when. The last
    revision is the one in force.

``task_commitments``
    One row per attempt (``tasks.check_round``): conditional, detached at
    the take (freezing the revision in force, the base commit and the
    repository), then satisfied, violated, pending, expired or terminated.
    The trigger ``task_commitments_transition`` admits only the transitions
    of the model (theory/Close.sym, ``CSTEP``): no exit from an ending state,
    violated only from detached, and nothing frozen at the detach rewritten
    after it. The application's role may insert, read and update; no delete.

``task_contract_revisions_waiting_guard``
    A model writes no revision of a task waiting for a person's decision,
    as it writes no checklist item of one (migration 0093).

``task_commitments_follow_escalation``
    An escalation opened while the current attempt is detached makes it
    pending; the last one of the task resolved makes it detached again. In
    the database, because escalations are resolved there too (migration
    0097, an answer closing its escalation), and every door that opens one
    would otherwise have to remember the commitment.

``task_verifications``
    The verdict's two lists (``assertions``, ``attacks``), the base tests
    rerun, the paths the round changed and the judgment of each criterion
    among them, the commitment the check ended and the revision it read.
    Insertable by the application's role, as the other columns are
    (migration 0063): a column the insert grant does not name is refused.

``task_rounds_needing_person`` (view)
    Before: the rounds a model nobody could name worked in. Now also the
    rounds no worker other than an author can check: every principal of the
    workspace that can check (a member who is not a guest, an assistant)
    worked in the round with no worker of its own, or through a worker an
    execution was minted (``authorship.round_author``'s principal's work).
    Then every worker any of them can open is an author, so no model closes
    the round, and it waits for a person instead of staying in its station
    (theory/Close.sym, ``NO_OTHER_GOES_TO_PERSON``). Only a person's act
    changes who can check (membership, an assistant defined or deleted), so
    no model's write takes a round off the list.

``ix_task_moves_principal_work``
    The moves and takes with no worker, outside a station, under a named
    principal: what the second branch of the view reads, so the list of
    what waits for a person does not scan every move of the workspace.

Nothing is backfilled. A round taken before this revision has no
commitment, and its check reads the contract in force when it closes
(``services.contracts.check_close``).

Revision ID: 0104
Revises: 0103
Create Date: 2026-12-18
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID

from mycelium_core.migration_rls import create_owner_session_policy

revision: str = "0104"
down_revision: str | None = "0103"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_ORG_PRED = "org_id = (NULLIF(current_setting('app.current_org'::text, true), ''::text))::uuid"

_REVISIONS = "task_contract_revisions"
_COMMITMENTS = "task_commitments"

# The columns of a check's record this revision adds, inserted by
# ``verifications.record``.
VERIFICATION_COLUMNS_ADDED = (
    "assertions",
    "attacks",
    "base_tests",
    "changed_paths",
    "criteria",
    "commitment_id",
    "contract_revision",
)

_TRANSITION = """
CREATE FUNCTION task_commitments_transition() RETURNS trigger
LANGUAGE plpgsql SET search_path = public, pg_temp AS $fn$
BEGIN
    IF NEW.org_id IS DISTINCT FROM OLD.org_id OR NEW.task_id IS DISTINCT FROM OLD.task_id
       OR NEW.work_round IS DISTINCT FROM OLD.work_round
       OR NEW.check_round IS DISTINCT FROM OLD.check_round THEN
        RAISE EXCEPTION 'a commitment belongs to one attempt of one task'
            USING ERRCODE = 'check_violation';
    END IF;
    IF OLD.state IN ('satisfied', 'violated', 'expired', 'terminated') THEN
        IF NEW.state IS DISTINCT FROM OLD.state
           OR NEW.contract_revision IS DISTINCT FROM OLD.contract_revision
           OR NEW.base_sha IS DISTINCT FROM OLD.base_sha
           OR NEW.repository IS DISTINCT FROM OLD.repository
           OR NEW.detached_at IS DISTINCT FROM OLD.detached_at
           OR NEW.ended_at IS DISTINCT FROM OLD.ended_at THEN
            RAISE EXCEPTION 'commitment % ended %: an ending state has no exit', OLD.id, OLD.state
                USING ERRCODE = 'check_violation';
        END IF;
        RETURN NEW;
    END IF;
    IF NEW.state IS DISTINCT FROM OLD.state AND NOT (
           (OLD.state = 'conditional' AND NEW.state IN ('detached', 'expired', 'terminated'))
        OR (OLD.state = 'detached'
            AND NEW.state IN ('satisfied', 'violated', 'pending', 'terminated'))
        OR (OLD.state = 'pending' AND NEW.state IN ('detached', 'satisfied', 'terminated'))
    ) THEN
        RAISE EXCEPTION 'commitment % cannot go from % to %', OLD.id, OLD.state, NEW.state
            USING ERRCODE = 'check_violation';
    END IF;
    IF OLD.state <> 'conditional' AND (
           NEW.contract_revision IS DISTINCT FROM OLD.contract_revision
        OR NEW.base_sha IS DISTINCT FROM OLD.base_sha
        OR NEW.repository IS DISTINCT FROM OLD.repository
        OR NEW.detached_at IS DISTINCT FROM OLD.detached_at
        -- A worker or an identity deleted leaves NULL (the foreign keys'
        -- SET NULL): forgetting who detached is not rewriting it.
        OR (NEW.detached_by_worker_id IS NOT NULL
            AND NEW.detached_by_worker_id IS DISTINCT FROM OLD.detached_by_worker_id)
        OR (NEW.detached_by_identity_id IS NOT NULL
            AND NEW.detached_by_identity_id IS DISTINCT FROM OLD.detached_by_identity_id)
    ) THEN
        RAISE EXCEPTION 'commitment %: what the detach froze is not rewritten', OLD.id
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END
$fn$
"""

_REVISIONS_GUARD = """
CREATE FUNCTION task_contract_revisions_waiting_guard() RETURNS trigger
LANGUAGE plpgsql SET search_path = public, pg_temp AS $fn$
DECLARE
    why text;
BEGIN
    IF NOT caller_is_model() THEN
        RETURN NEW;
    END IF;
    why := task_waiting_reason(NEW.task_id);
    IF why IS NOT NULL THEN
        RAISE EXCEPTION 'task_escalated:%', why USING ERRCODE = 'MW001';
    END IF;
    RETURN NEW;
END
$fn$
"""

_FOLLOW_ESCALATION = """
CREATE FUNCTION task_commitments_follow_escalation() RETURNS trigger
LANGUAGE plpgsql SET search_path = public, pg_temp AS $fn$
BEGIN
    IF TG_OP = 'INSERT' AND NEW.resolved_at IS NULL THEN
        UPDATE task_commitments c SET state = 'pending'
          FROM tasks t
         WHERE t.id = NEW.task_id AND c.task_id = t.id AND c.check_round = t.check_round
           AND c.state = 'detached';
    ELSIF TG_OP = 'UPDATE' AND OLD.resolved_at IS NULL AND NEW.resolved_at IS NOT NULL
          AND NOT EXISTS (SELECT 1 FROM task_escalations e
                           WHERE e.task_id = NEW.task_id AND e.resolved_at IS NULL
                             AND e.id <> NEW.id) THEN
        UPDATE task_commitments c SET state = 'detached'
          FROM tasks t
         WHERE t.id = NEW.task_id AND c.task_id = t.id AND c.check_round = t.check_round
           AND c.state = 'pending';
    END IF;
    RETURN NULL;
END
$fn$
"""

# The work a principal did with no worker of its own, outside a station:
# the rows ``authorship.round_author`` reads as making every worker of that
# principal an author. Two branches, so each reads an index: the rows with
# no worker (``ix_task_moves_principal_work``), and the rows of a worker an
# execution was minted (few, by ``ix_task_moves_worker``'s key).
_PRINCIPAL_WORK = """
CREATE VIEW task_principal_work WITH (security_invoker = true) AS
SELECT m.org_id, m.task_id, m.work_round, m.principal_identity_id
  FROM task_moves m
 WHERE m.worker_id IS NULL
   AND NOT m.from_station
   AND m.principal_identity_id IS NOT NULL
   AND (m.kind = 'take' OR (m.kind = 'move' AND m.mover_class IN ('agent', 'mediated')))
UNION ALL
SELECT m.org_id, m.task_id, m.work_round, m.principal_identity_id
  FROM task_moves m
  JOIN agent_workers w ON w.id = m.worker_id AND w.hosted_kind IS NOT NULL
 WHERE NOT m.from_station
   AND m.principal_identity_id IS NOT NULL
   AND (m.kind = 'take' OR (m.kind = 'move' AND m.mover_class IN ('agent', 'mediated')))
"""

# The principals of a workspace that can check: a member who is not a
# guest, and an assistant of the workspace.
_CHECKING_PRINCIPALS = """
CREATE VIEW task_checking_principals WITH (security_invoker = true) AS
SELECT i.org_id, i.id AS identity_id
  FROM identities i
 WHERE i.kind = 'ai_assistant'
    OR EXISTS (SELECT 1 FROM memberships ms
                WHERE ms.org_id = i.org_id AND ms.user_id = i.user_id
                  AND ms.role IN ('owner', 'admin', 'member'))
"""

_ROUNDS_VIEW = """
CREATE OR REPLACE VIEW task_rounds_needing_person WITH (security_invoker = true) AS
SELECT m.task_id, m.work_round
  FROM task_moves m
 WHERE m.needs_person
UNION
SELECT w.task_id, w.work_round
  FROM task_principal_work w
 WHERE NOT EXISTS (
        SELECT 1 FROM task_checking_principals c
         WHERE c.org_id = w.org_id
           AND NOT EXISTS (
                SELECT 1 FROM task_principal_work v
                 WHERE v.task_id = w.task_id AND v.work_round = w.work_round
                   AND v.principal_identity_id = c.identity_id))
"""

# Migration 0075's body, which the downgrade puts back.
_ROUNDS_VIEW_0075 = """
CREATE OR REPLACE VIEW task_rounds_needing_person WITH (security_invoker = true) AS
SELECT m.task_id, m.work_round
  FROM task_moves m
 WHERE m.needs_person
"""


def _tenant(table: str) -> None:
    op.create_index(f"ix_{table}_org_id", table, ["org_id"])
    op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
    op.execute(f"CREATE POLICY p_{table} ON {table} USING ({_ORG_PRED}) WITH CHECK ({_ORG_PRED})")
    create_owner_session_policy(op.get_bind(), table)


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.create_table(
        _REVISIONS,
        sa.Column("id", PG_UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "org_id",
            PG_UUID(as_uuid=True),
            sa.ForeignKey("organizations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "task_id",
            PG_UUID(as_uuid=True),
            sa.ForeignKey("tasks.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("assertions", JSONB(), nullable=False),
        sa.Column("sections", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("description_snapshot", sa.Text(), nullable=True),
        sa.Column("work_round", sa.Integer(), nullable=False),
        sa.Column("check_round", sa.Integer(), nullable=False),
        sa.Column("author_class", sa.String(8), nullable=False),
        sa.Column(
            "author_identity_id",
            PG_UUID(as_uuid=True),
            sa.ForeignKey("identities.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "worker_id",
            PG_UUID(as_uuid=True),
            sa.ForeignKey("agent_workers.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.UniqueConstraint("task_id", "revision", name=f"uq_{_REVISIONS}_task_revision"),
        sa.CheckConstraint("revision >= 1", name=f"ck_{_REVISIONS}_revision_positive"),
        sa.CheckConstraint(
            "author_class IN ('person', 'model', 'system')",
            name=f"ck_{_REVISIONS}_author_class_known",
        ),
        sa.CheckConstraint(
            "jsonb_typeof(assertions) = 'array'", name=f"ck_{_REVISIONS}_assertions_array"
        ),
    )
    _tenant(_REVISIONS)
    op.execute(f"GRANT SELECT, INSERT ON TABLE {_REVISIONS} TO mycelium_app")
    op.execute(_REVISIONS_GUARD)
    op.execute(
        f"CREATE TRIGGER trg_{_REVISIONS}_waiting_guard BEFORE INSERT ON {_REVISIONS} "
        "FOR EACH ROW EXECUTE FUNCTION task_contract_revisions_waiting_guard()"
    )
    # The revision's worker is the call's, stamped as every other write's
    # (migration 0079): a value the insert carries is overwritten.
    op.execute(
        f"CREATE TRIGGER trg_{_REVISIONS}_stamp_worker BEFORE INSERT ON {_REVISIONS} "
        "FOR EACH ROW EXECUTE FUNCTION stamp_current_worker()"
    )

    op.create_table(
        _COMMITMENTS,
        sa.Column("id", PG_UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "org_id",
            PG_UUID(as_uuid=True),
            sa.ForeignKey("organizations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "task_id",
            PG_UUID(as_uuid=True),
            sa.ForeignKey("tasks.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("work_round", sa.Integer(), nullable=False),
        sa.Column("check_round", sa.Integer(), nullable=False),
        sa.Column("state", sa.String(12), nullable=False),
        sa.Column("contract_revision", sa.Integer(), nullable=True),
        sa.Column("base_sha", sa.String(64), nullable=True),
        sa.Column("repository", sa.String(500), nullable=True),
        sa.Column("detached_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "detached_by_worker_id",
            PG_UUID(as_uuid=True),
            sa.ForeignKey("agent_workers.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "detached_by_identity_id",
            PG_UUID(as_uuid=True),
            sa.ForeignKey("identities.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "verification_id",
            PG_UUID(as_uuid=True),
            sa.ForeignKey("task_verifications.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.UniqueConstraint("task_id", "check_round", name=f"uq_{_COMMITMENTS}_task_check_round"),
        sa.CheckConstraint(
            "state IN ('conditional', 'detached', 'pending', 'satisfied', 'violated', "
            "'expired', 'terminated')",
            name=f"ck_{_COMMITMENTS}_state_known",
        ),
        sa.CheckConstraint(
            "(state = 'conditional') = (detached_at IS NULL) OR state IN ('expired', 'terminated')",
            name=f"ck_{_COMMITMENTS}_detached_iff_taken",
        ),
    )
    _tenant(_COMMITMENTS)
    op.execute(_TRANSITION)
    op.execute(
        f"CREATE TRIGGER trg_{_COMMITMENTS}_transition BEFORE UPDATE ON {_COMMITMENTS} "
        "FOR EACH ROW EXECUTE FUNCTION task_commitments_transition()"
    )
    op.execute(f"GRANT SELECT, INSERT, UPDATE ON TABLE {_COMMITMENTS} TO mycelium_app")
    op.execute(_FOLLOW_ESCALATION)
    op.execute(
        "CREATE TRIGGER trg_task_escalations_commitment AFTER INSERT OR UPDATE OF resolved_at "
        "ON task_escalations FOR EACH ROW EXECUTE FUNCTION task_commitments_follow_escalation()"
    )

    for name in ("assertions", "attacks", "criteria"):
        op.add_column(
            "task_verifications",
            sa.Column(name, JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        )
    op.add_column("task_verifications", sa.Column("base_tests", JSONB(), nullable=True))
    op.add_column("task_verifications", sa.Column("changed_paths", JSONB(), nullable=True))
    op.add_column(
        "task_verifications",
        sa.Column(
            "commitment_id",
            PG_UUID(as_uuid=True),
            sa.ForeignKey(f"{_COMMITMENTS}.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    op.add_column("task_verifications", sa.Column("contract_revision", sa.Integer(), nullable=True))
    op.execute(
        f"GRANT INSERT ({', '.join(VERIFICATION_COLUMNS_ADDED)}) "
        "ON TABLE task_verifications TO mycelium_app"
    )

    op.execute(
        "CREATE INDEX ix_task_moves_principal_work "
        "ON task_moves (org_id, task_id, work_round, principal_identity_id) "
        "WHERE worker_id IS NULL AND NOT from_station AND principal_identity_id IS NOT NULL"
    )
    op.execute(_PRINCIPAL_WORK)
    op.execute(_CHECKING_PRINCIPALS)
    op.execute(_ROUNDS_VIEW)
    op.execute("GRANT SELECT ON task_principal_work, task_checking_principals TO mycelium_app")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.execute(_ROUNDS_VIEW_0075)
    op.execute("DROP VIEW task_checking_principals")
    op.execute("DROP VIEW task_principal_work")
    op.execute("DROP INDEX ix_task_moves_principal_work")
    for name in reversed(VERIFICATION_COLUMNS_ADDED):
        op.drop_column("task_verifications", name)
    op.execute("DROP TRIGGER trg_task_escalations_commitment ON task_escalations")
    op.execute("DROP FUNCTION task_commitments_follow_escalation()")
    op.drop_table(_COMMITMENTS)
    op.execute("DROP FUNCTION task_commitments_transition()")
    op.drop_table(_REVISIONS)
    op.execute("DROP FUNCTION task_contract_revisions_waiting_guard()")
