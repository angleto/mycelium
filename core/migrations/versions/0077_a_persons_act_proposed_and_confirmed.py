"""An act reserved to a person, proposed by a model and confirmed by the
person (task 6568cd4d, docs/adr/0066 amendment of 2026-12-08).

``person_confirmations``
    One row per proposal: the operation, its arguments as they will run and
    their digest, the state of each object the act touches, who proposed
    it, when it expires, and the person's decision.

The guarantees are the database's, for every session of the application:

- the proposer is the inserting session (``app.current_actor_kind`` and
  ``app.current_actor_subject``, and the assistant identity behind that
  subject's token), never a value the caller sends, and the row's clock
  is the database's: created now, expiring ``_TTL`` later;
- the application role may update only the decision's columns, so the
  operation, the arguments, their digest and the objects' state are fixed
  once proposed;
- a row is decided once, by the person it is for, in a session that is a
  person's (``caller_class()`` of migration 0074), before it expires;
- no row is deleted by the application.

Downgrade drops the table and its functions: a pending proposal is lost,
which is what a downgrade of a feature means.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID

from mycelium_core.migration_rls import create_owner_session_policy

revision: str = "0077"
down_revision: str | None = "0075"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_T = "person_confirmations"
_ORG_PRED = "org_id = (NULLIF(current_setting('app.current_org'::text, true), ''::text))::uuid"

#: How long a proposal waits for the person. Long enough to switch to the
#: browser and read it, short enough that a forgotten one does not run days
#: later on a world that moved.
_TTL = "30 minutes"

_STAMP = f"""
CREATE FUNCTION person_confirmations_stamp() RETURNS trigger
LANGUAGE plpgsql SET search_path = public, pg_temp AS $fn$
DECLARE
    subj text := coalesce(current_setting('app.current_actor_subject', true), '');
BEGIN
    NEW.proposed_by_kind := coalesce(nullif(current_setting('app.current_actor_kind', true), ''),
                                     'system');
    NEW.proposed_by_subject := CASE WHEN subj ~ '^[0-9a-fA-F-]{{36}}$' THEN subj::uuid END;
    -- The assistant behind the token, read from the token, never taken from
    -- the row: the page names the proposer by this identity, and a session
    -- that could write it could name anyone, the person included. The same
    -- join as ``operations.executor_identity``; none for a person's session,
    -- for stdio, and for a token bound to no assistant.
    NEW.proposed_by_identity_id := CASE
        WHEN NEW.proposed_by_kind IN ('mcp_token', 'human_api')
             AND NEW.proposed_by_subject IS NOT NULL
        THEN (SELECT i.id
                FROM agent_tokens t
                JOIN identities i ON i.ai_assistant_id = t.assistant_id
               WHERE t.id = NEW.proposed_by_subject
                 AND i.org_id = NEW.org_id)
    END;
    NEW.created_at := now();
    NEW.expires_at := now() + interval '{_TTL}';
    NEW.decided_at := NULL;
    NEW.outcome := NULL;
    NEW.result := NULL;
    RETURN NEW;
END
$fn$
"""

_DECIDED_ONCE = """
CREATE FUNCTION person_confirmations_decided_once() RETURNS trigger
LANGUAGE plpgsql SET search_path = public, pg_temp AS $fn$
BEGIN
    IF OLD.decided_at IS NOT NULL THEN
        RAISE EXCEPTION 'a confirmation is decided once'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF coalesce(caller_class(), '') <> 'person' THEN
        RAISE EXCEPTION 'a confirmation is decided by a person, in their own session'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF OLD.person_id::text <> coalesce(current_setting('app.current_user', true), '') THEN
        RAISE EXCEPTION 'a confirmation is decided by the person it is for'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF OLD.expires_at <= now() THEN
        RAISE EXCEPTION 'a confirmation past its time is not decided'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF NEW.outcome IS NULL THEN
        RAISE EXCEPTION 'a decision says confirmed or declined'
            USING ERRCODE = 'check_violation';
    END IF;
    NEW.decided_at := now();
    RETURN NEW;
END
$fn$
"""


def upgrade() -> None:
    op.create_table(
        _T,
        sa.Column("id", PG_UUID(as_uuid=True), nullable=False),
        sa.Column("org_id", PG_UUID(as_uuid=True), nullable=False),
        sa.Column("person_id", PG_UUID(as_uuid=True), nullable=False),
        sa.Column("operation", sa.String(120), nullable=False),
        sa.Column("params", JSONB(), nullable=False),
        sa.Column("params_digest", sa.String(64), nullable=False),
        sa.Column("targets", JSONB(), nullable=False),
        sa.Column("proposed_by_kind", sa.String(32), nullable=False),
        sa.Column("proposed_by_subject", PG_UUID(as_uuid=True), nullable=True),
        sa.Column("proposed_by_identity_id", PG_UUID(as_uuid=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("outcome", sa.String(16), nullable=True),
        sa.Column("result", JSONB(), nullable=True),
        sa.PrimaryKeyConstraint("id", name=f"pk_{_T}"),
        sa.ForeignKeyConstraint(
            ["org_id"],
            ["organizations.id"],
            name=f"fk_{_T}_org_id_organizations",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["person_id"], ["users.id"], name=f"fk_{_T}_person_id_users", ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["proposed_by_identity_id"],
            ["identities.id"],
            name=f"fk_{_T}_proposed_by_identity_id_identities",
            ondelete="SET NULL",
        ),
        sa.CheckConstraint(
            "outcome IS NULL OR outcome IN ('confirmed', 'declined')",
            name=f"ck_{_T}_outcome_known",
        ),
        sa.CheckConstraint(
            "(decided_at IS NULL) = (outcome IS NULL)", name=f"ck_{_T}_decision_whole"
        ),
    )
    op.create_index(f"ix_{_T}_org_id", _T, ["org_id"])
    op.create_index(
        f"ix_{_T}_person_pending",
        _T,
        ["person_id", "created_at"],
        postgresql_where=sa.text("decided_at IS NULL"),
    )
    op.execute(f"ALTER TABLE {_T} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {_T} FORCE ROW LEVEL SECURITY")
    op.execute(f"CREATE POLICY p_{_T} ON {_T} USING ({_ORG_PRED}) WITH CHECK ({_ORG_PRED})")
    create_owner_session_policy(op.get_bind(), _T)
    # The privilege is the guarantee: no DELETE, and UPDATE of the
    # decision's columns only.
    op.execute(f"GRANT SELECT, INSERT ON TABLE {_T} TO mycelium_app")
    op.execute(f"GRANT UPDATE (decided_at, outcome, result) ON TABLE {_T} TO mycelium_app")
    op.execute(_STAMP)
    op.execute(
        f"CREATE TRIGGER {_T}_stamp BEFORE INSERT ON {_T} "
        "FOR EACH ROW EXECUTE FUNCTION person_confirmations_stamp()"
    )
    op.execute(_DECIDED_ONCE)
    op.execute(
        f"CREATE TRIGGER {_T}_decided_once BEFORE UPDATE ON {_T} "
        "FOR EACH ROW EXECUTE FUNCTION person_confirmations_decided_once()"
    )


def downgrade() -> None:
    op.drop_table(_T)
    op.execute("DROP FUNCTION IF EXISTS person_confirmations_decided_once()")
    op.execute("DROP FUNCTION IF EXISTS person_confirmations_stamp()")
