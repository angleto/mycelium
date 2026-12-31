"""The releases of a person's methods (task b2b4f38b).

``method_releases``, ``method_release_files``, ``method_blobs``
    A release and its bytes, kept once per person and digest. Written once: a
    trigger refuses an UPDATE, and no role but the owner may DELETE. Not a
    trigger for both: the cascade of a member who leaves fires row triggers,
    and a member with a release could not be removed.
``method_activations``
    Which release a person's sessions and machines receive. At most one is
    open per person, in whatever workspace it was opened.
``method_credentials``
    The credential of one machine of a person, which reads their active
    release and nothing else. It belongs to the person: it has no workspace.

Who writes rows that are not their own is the point of this revision. In
production the tables' owner is under FORCE like everybody (docs/adr/0015), so
an UPDATE that a policy hides touches no row and raises nothing, and a test
run by a superuser owner passes. Measured on 25 December 2026 with a plain
owner and policies keyed by person alone: the erasure of a note reached 0 of
the 2 releases that held it, the sweep 0 of 1, a member removed left both
releases and the open activation. So:

- who leaves a workspace takes their rows along through a foreign key to
  ``memberships``: PostgreSQL runs a cascade outside the owner's policies;
- the erasure of a note, the sweep and the count of what an erasure takes run
  in three functions of the owner, behind the policy ``<table>_upkeep``. It is
  granted to the owner alone and opened by a setting local to the
  transaction, which gives the application nothing when it makes it itself;
- the machine's session declares the digest of its credential, and the
  policies find the person from it, so a revoked or expired one reads no row
  whatever the code above forgets to check.

A build, an activation, an erasure and a sweep of one workspace take the same
advisory lock, after the notes they hold: a sweep that judged a release unused
would otherwise take the activation opened meanwhile with it.

Revision ID: 0141
Revises: 0140
Create Date: 2026-12-25
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID as PG_UUID

from mycelium_core.migration_rls import create_owner_session_policy

revision: str = "0141"
down_revision: str | None = "0140"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_ORG = "org_id = (NULLIF(current_setting('app.current_org', true), ''))::uuid"
_PERSON = "person_id = (NULLIF(current_setting('app.current_user', true), ''))::uuid"
_UPKEEP = "org_id = (NULLIF(current_setting('app.methods_upkeep', true), ''))::uuid"
_TOKEN = (
    "token_sha256 = decode(NULLIF(current_setting('app.current_method_token', true), ''), 'hex')"  # noqa: S105  # the name of a setting, no secret
)
_LIVE = "revoked_at IS NULL AND expires_at > now()"

#: The tables a workspace's upkeep reaches, whoever the rows are of.
KEPT = ("method_releases", "method_blobs", "method_release_files", "method_activations")

PERSON = f"""
CREATE FUNCTION method_person() RETURNS uuid
LANGUAGE sql STABLE SET search_path = public, pg_temp AS $$
  SELECT CASE
    WHEN NULLIF(current_setting('app.current_method_token', true), '') IS NULL
    THEN (NULLIF(current_setting('app.current_user', true), ''))::uuid
    ELSE (SELECT c.person_id FROM method_credentials c
            JOIN users u ON u.id = c.person_id AND u.is_active
           WHERE c.{_TOKEN} AND {_LIVE})
  END
$$
"""

_OPEN = (
    "SELECT a.release_id FROM method_activations a "
    "WHERE a.ended_at IS NULL AND a.person_id = (SELECT method_person())"
)

#: (table, name, the rest of the statement).
POLICIES: tuple[tuple[str, str, str], ...] = (
    *(
        (t, f"{t}_{name}", rest)
        for t in ("method_releases", "method_blobs", "method_release_files")
        for name, rest in (
            ("own", f"FOR SELECT USING ({_ORG} AND {_PERSON})"),
            ("write", f"FOR INSERT WITH CHECK ({_ORG} AND {_PERSON})"),
        )
    ),
    ("method_releases", "method_releases_served", f"FOR SELECT USING (id IN ({_OPEN}))"),
    (
        "method_release_files",
        "method_release_files_served",
        f"FOR SELECT USING (release_id IN ({_OPEN}))",
    ),
    (
        "method_blobs",
        "method_blobs_served",
        "FOR SELECT USING ((org_id, person_id, sha256) IN (SELECT f.org_id, f.person_id, f.sha256 "
        f"FROM method_release_files f WHERE f.release_id IN ({_OPEN})))",
    ),
    # Dates and a reason, no text: a machine whose release was withdrawn reads why.
    (
        "method_activations",
        "method_activations_read",
        "FOR SELECT USING (person_id = (SELECT method_person()))",
    ),
    (
        "method_activations",
        "method_activations_open",
        f"FOR INSERT WITH CHECK ({_ORG} AND {_PERSON})",
    ),
    # From any workspace of theirs: the release being replaced may be elsewhere.
    ("method_activations", "method_activations_end", f"FOR UPDATE USING ({_PERSON})"),
    ("method_credentials", "method_credentials_own", f"USING ({_PERSON})"),
    ("method_credentials", "method_credentials_token", f"FOR SELECT USING ({_TOKEN})"),
    (
        "method_credentials",
        "method_credentials_asked",
        f"FOR UPDATE USING ({_TOKEN} AND {_LIVE})",
    ),
)

NEVER_REWRITTEN = """
CREATE FUNCTION method_content_is_written_once() RETURNS trigger
LANGUAGE plpgsql SET search_path = public, pg_temp AS $$
BEGIN
  RAISE EXCEPTION 'the content of a release is written once'
    USING ERRCODE = 'insufficient_privilege';
END
$$
"""

RELEASE_GUARD = """
CREATE FUNCTION method_releases_only_emptied() RETURNS trigger
LANGUAGE plpgsql SET search_path = public, pg_temp AS $$
BEGIN
  IF OLD.emptied_at IS NULL AND NEW.emptied_at IS NOT NULL AND NEW.manifest IS NULL
     AND (to_jsonb(NEW) - 'manifest' - 'emptied_at' - 'emptied_why')
       = (to_jsonb(OLD) - 'manifest' - 'emptied_at' - 'emptied_why')
  THEN
    RETURN NEW;
  END IF;
  RAISE EXCEPTION 'a release is written once, and only emptied after'
    USING ERRCODE = 'insufficient_privilege';
END
$$
"""

#: Who activates is a person in their own session. The day a class of acts can
#: be delegated (task 8a35f199), this is the check it widens.
ACTIVATION_GUARD = """
CREATE FUNCTION method_activations_by_the_person() RETURNS trigger
LANGUAGE plpgsql SET search_path = public, pg_temp AS $$
BEGIN
  IF TG_OP = 'UPDATE' THEN
    IF OLD.ended_at IS NOT NULL OR NEW.ended_at IS NULL
       OR (to_jsonb(NEW) - 'ended_at' - 'end_reason')
          <> (to_jsonb(OLD) - 'ended_at' - 'end_reason')
    THEN
      RAISE EXCEPTION 'an activation is ended once, and nothing else of it changes'
        USING ERRCODE = 'insufficient_privilege';
    END IF;
    -- The role and not the upkeep setting, which any session can make: an
    -- agent would end its own person's activation with it.
    IF NEW.end_reason = 'withdrawn' THEN
      IF current_user <> (SELECT pg_get_userbyid(relowner) FROM pg_class WHERE oid = TG_RELID)
      THEN
        RAISE EXCEPTION 'only an erasure withdraws a release'
          USING ERRCODE = 'insufficient_privilege';
      END IF;
      RETURN NEW;
    END IF;
  ELSE
    NEW.opened_at := now();
    NEW.ended_at := NULL;
    NEW.end_reason := NULL;
    IF EXISTS (SELECT 1 FROM method_releases
                WHERE id = NEW.release_id AND emptied_at IS NOT NULL) THEN
      RAISE EXCEPTION 'methods.release_emptied' USING ERRCODE = 'P0001';
    END IF;
  END IF;
  -- Not ``caller_person_identity``, which answers for the session's workspace:
  -- the release being replaced may be of another one.
  IF caller_class() IS DISTINCT FROM 'person'
     OR NEW.person_id IS DISTINCT FROM
        (NULLIF(current_setting('app.current_user', true), ''))::uuid
  THEN
    RAISE EXCEPTION 'a release is activated and stopped by its person'
      USING ERRCODE = 'insufficient_privilege';
  END IF;
  RETURN NEW;
END
$$
"""

#: docs/adr/0101: no account-wide credential reaches a personal workspace, and
#: no grant across workspaces has one at either end. The two triggers take
#: locks that conflict on the workspace's row, so neither reads the other stale.
ACTIVATION_NOT_PERSONAL = """
CREATE FUNCTION method_activations_not_personal() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
DECLARE
  v_owner uuid;
  v_prev text := current_setting('app.current_org', true);
BEGIN
  PERFORM set_config('app.current_org', NEW.org_id::text, true);
  SELECT personal_owner_id INTO v_owner FROM organizations WHERE id = NEW.org_id FOR SHARE;
  PERFORM set_config('app.current_org', coalesce(v_prev, ''), true);
  IF v_owner IS NOT NULL THEN
    RAISE EXCEPTION 'methods.personal_workspace' USING ERRCODE = 'P0001';
  END IF;
  RETURN NEW;
END
$$
"""

PERSONAL_NOT_ACTIVE = """
CREATE FUNCTION organizations_personal_no_methods() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
DECLARE
  v_active boolean;
BEGIN
  PERFORM set_config('app.methods_upkeep', NEW.id::text, true);
  SELECT EXISTS (SELECT 1 FROM method_activations
                  WHERE org_id = NEW.id AND ended_at IS NULL) INTO v_active;
  PERFORM set_config('app.methods_upkeep', '', true);
  IF v_active THEN
    RAISE EXCEPTION 'workspace.personal_methods_active' USING ERRCODE = 'P0001';
  END IF;
  RETURN NEW;
END
$$
"""

CREDENTIAL_GUARD = """
CREATE FUNCTION method_credentials_revoked_once() RETURNS trigger
LANGUAGE plpgsql SET search_path = public, pg_temp AS $$
BEGIN
  IF OLD.revoked_at IS NOT NULL AND NEW.revoked_at IS DISTINCT FROM OLD.revoked_at THEN
    RAISE EXCEPTION 'a credential is revoked once' USING ERRCODE = 'insufficient_privilege';
  END IF;
  RETURN NEW;
END
$$
"""

#: The workspace is the session's, never an argument: the three functions below
#: run as the owner, and are reached by whatever the application calls.
_HERE = "(NULLIF(current_setting('app.current_org', true), ''))::uuid"

#: What every writer of a workspace's releases takes, after the notes it holds.
_SERIAL = "PERFORM pg_advisory_xact_lock(hashtextextended('methods:' || v_org::text, 0));"

#: What a later pass may not shorten: below these a release could go while the
#: person is still deciding on it, or the day after a change they would undo.
_LEAST_UNUSED, _LEAST_ENDED = 7, 30

#: By the note recorded, not by the bytes. Matching the bytes as well was
#: built and dropped: a member who erases a note of theirs with the text of a
#: short, well-known file would withdraw everybody else's active release.
_HOLDING = """
    SELECT DISTINCT f.release_id FROM method_release_files f
     WHERE f.org_id = v_org AND f.note_id = ANY(v_notes)"""

_ORPHANS = """
  DELETE FROM method_blobs b
   WHERE b.org_id = v_org
     AND NOT EXISTS (SELECT 1 FROM method_release_files f
                      WHERE f.org_id = b.org_id AND f.person_id = b.person_id
                        AND f.sha256 = b.sha256);"""

HOLDING = f"""
CREATE FUNCTION method_releases_holding(
  p_notes uuid[], OUT releases integer, OUT active integer, OUT of_others integer
) LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
DECLARE
  v_org uuid := {_HERE};
  v_notes uuid[] := p_notes;
BEGIN
  PERFORM set_config('app.methods_upkeep', coalesce(v_org::text, ''), true);
  SELECT count(*), count(a.id),
         count(*) FILTER (WHERE r.person_id IS DISTINCT FROM
           (NULLIF(current_setting('app.current_user', true), ''))::uuid)
    INTO releases, active, of_others
    FROM method_releases r
    LEFT JOIN method_activations a ON a.release_id = r.id AND a.ended_at IS NULL
   WHERE r.id IN ({_HOLDING});
  PERFORM set_config('app.methods_upkeep', '', true);
END
$$
"""

#: Takes no argument: the notes are the ones this transaction declared for an
#: erasure (``activity_log_open_erasure``) and has deleted since.
WITHDRAW = f"""
CREATE FUNCTION method_releases_withdraw() RETURNS integer
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
DECLARE
  v_org uuid := {_HERE};
  v_notes uuid[];
  v_ids uuid[];
BEGIN
  SELECT array_agg(entity_id) INTO v_notes FROM activity_log_erasure_pending
   WHERE xact = pg_current_xact_id() AND org_id = v_org AND kind = 'note';
  IF v_notes IS NULL
     OR EXISTS (SELECT 1 FROM notes WHERE org_id = v_org AND id = ANY(v_notes))
  THEN
    RAISE EXCEPTION 'a release is withdrawn for notes this transaction declared and deleted'
      USING ERRCODE = 'check_violation';
  END IF;
  {_SERIAL}
  PERFORM set_config('app.methods_upkeep', v_org::text, true);
  SELECT array_agg(h.release_id) INTO v_ids FROM ({_HOLDING}) h;
  UPDATE method_activations SET ended_at = now(), end_reason = 'withdrawn'
   WHERE release_id = ANY(v_ids) AND ended_at IS NULL;
  DELETE FROM method_release_files WHERE release_id = ANY(v_ids);{_ORPHANS}
  UPDATE method_releases SET manifest = NULL, emptied_at = now(), emptied_why = 'withdrawn'
   WHERE id = ANY(v_ids);
  PERFORM set_config('app.methods_upkeep', '', true);
  RETURN coalesce(cardinality(v_ids), 0);
END
$$
"""

#: What was never in force leaves nothing behind. Of a release that was, the
#: row and its activations stay, without a text: what a person's sessions
#: received on a day is told years later (237 bytes and 101 of each measured on
#: 25 December 2026, against 77 MB of texts in 90 days).
EXPIRE = f"""
CREATE FUNCTION method_releases_expire(p_unused_days integer, p_ended_days integer)
RETURNS integer
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
DECLARE
  v_org uuid := {_HERE};
  v_never integer;
  v_ids uuid[];
BEGIN
  IF v_org IS NULL OR p_unused_days < {_LEAST_UNUSED} OR p_ended_days < {_LEAST_ENDED}
     OR p_unused_days IS NULL OR p_ended_days IS NULL
  THEN
    RAISE EXCEPTION 'a release never activated is kept {_LEAST_UNUSED} days at least, '
      'and one that was {_LEAST_ENDED}' USING ERRCODE = 'check_violation';
  END IF;
  {_SERIAL}
  PERFORM set_config('app.methods_upkeep', v_org::text, true);
  DELETE FROM method_releases r
   WHERE r.org_id = v_org AND r.created_at < now() - make_interval(days => p_unused_days)
     AND NOT EXISTS (SELECT 1 FROM method_activations a WHERE a.release_id = r.id);
  GET DIAGNOSTICS v_never = ROW_COUNT;
  -- From the last end: one activated again starts its days over.
  SELECT array_agg(r.id) INTO v_ids FROM method_releases r
   WHERE r.org_id = v_org AND r.emptied_at IS NULL
     AND EXISTS (SELECT 1 FROM method_activations a WHERE a.release_id = r.id)
     AND NOT EXISTS (SELECT 1 FROM method_activations a
                      WHERE a.release_id = r.id
                        AND (a.ended_at IS NULL
                             OR a.ended_at >= now() - make_interval(days => p_ended_days)));
  DELETE FROM method_release_files WHERE release_id = ANY(v_ids);{_ORPHANS}
  UPDATE method_releases SET manifest = NULL, emptied_at = now(), emptied_why = 'expired'
   WHERE id = ANY(v_ids);
  PERFORM set_config('app.methods_upkeep', '', true);
  RETURN v_never + coalesce(cardinality(v_ids), 0);
END
$$
"""

FUNCTIONS = (
    PERSON,
    NEVER_REWRITTEN,
    RELEASE_GUARD,
    ACTIVATION_GUARD,
    ACTIVATION_NOT_PERSONAL,
    PERSONAL_NOT_ACTIVE,
    CREDENTIAL_GUARD,
    HOLDING,
    WITHDRAW,
    EXPIRE,
)

TRIGGERS = (
    "CREATE TRIGGER trg_method_releases_only_withdrawn BEFORE UPDATE ON method_releases "
    "FOR EACH ROW EXECUTE FUNCTION method_releases_only_emptied()",
    "CREATE TRIGGER trg_method_release_files_written_once BEFORE UPDATE ON method_release_files "
    "FOR EACH ROW EXECUTE FUNCTION method_content_is_written_once()",
    "CREATE TRIGGER trg_method_blobs_written_once BEFORE UPDATE ON method_blobs "
    "FOR EACH ROW EXECUTE FUNCTION method_content_is_written_once()",
    "CREATE TRIGGER trg_method_activations_by_the_person BEFORE INSERT OR UPDATE "
    "ON method_activations FOR EACH ROW EXECUTE FUNCTION method_activations_by_the_person()",
    "CREATE TRIGGER trg_method_activations_not_personal BEFORE INSERT ON method_activations "
    "FOR EACH ROW EXECUTE FUNCTION method_activations_not_personal()",
    "CREATE TRIGGER trg_method_credentials_revoked_once BEFORE UPDATE ON method_credentials "
    "FOR EACH ROW EXECUTE FUNCTION method_credentials_revoked_once()",
    "CREATE TRIGGER trg_organizations_personal_no_methods BEFORE UPDATE OF personal_owner_id "
    "ON organizations FOR EACH ROW WHEN (NEW.personal_owner_id IS NOT NULL) "
    "EXECUTE FUNCTION organizations_personal_no_methods()",
)

CALLED = (
    "method_person()",
    "method_releases_holding(uuid[])",
    "method_releases_withdraw()",
    "method_releases_expire(integer, integer)",
)

GRANTS = (
    *(f"GRANT SELECT, INSERT ON TABLE {t} TO mycelium_app" for t in KEPT),
    "GRANT UPDATE (ended_at, end_reason) ON TABLE method_activations TO mycelium_app",
    "GRANT SELECT, INSERT ON TABLE method_credentials TO mycelium_app",
    "GRANT UPDATE (revoked_at, last_asked_at, last_served_sha256) "
    "ON TABLE method_credentials TO mycelium_app",
)


def _uuid(name: str, *rest: sa.schema.SchemaItem, nullable: bool = False) -> sa.Column[object]:
    return sa.Column(name, PG_UUID(as_uuid=True), *rest, nullable=nullable)


def _id() -> sa.Column[object]:
    return sa.Column(
        "id",
        PG_UUID(as_uuid=True),
        server_default=sa.text("gen_random_uuid()"),
        primary_key=True,
    )


def _at(name: str, *, now: bool = False) -> sa.Column[object]:
    return sa.Column(
        name,
        sa.DateTime(timezone=True),
        server_default=sa.text("now()") if now else None,
        nullable=not now,
    )


def _member(table: str) -> sa.ForeignKeyConstraint:
    return sa.ForeignKeyConstraint(
        ["org_id", "person_id"],
        ["memberships.org_id", "memberships.user_id"],
        ondelete="CASCADE",
        name=f"fk_{table}_person_memberships",
    )


def _of_release(table: str) -> sa.ForeignKeyConstraint:
    return sa.ForeignKeyConstraint(
        ["release_id", "org_id", "person_id"],
        ["method_releases.id", "method_releases.org_id", "method_releases.person_id"],
        ondelete="CASCADE",
        name=f"fk_{table}_release_method_releases",
    )


def upgrade() -> None:
    # A foreign key and two triggers on tables every request reads.
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.create_table(
        "method_releases",
        _id(),
        _uuid("org_id"),
        _uuid("person_id"),
        _uuid("project_id"),
        sa.Column("declared_version", sa.String(64), nullable=False),
        sa.Column("declared_commit", sa.String(40), nullable=False),
        sa.Column("manifest", sa.LargeBinary(), nullable=True),
        sa.Column("manifest_sha256", sa.String(64), nullable=False),
        sa.Column("file_count", sa.Integer(), nullable=False),
        sa.Column("byte_count", sa.BigInteger(), nullable=False),
        _at("created_at", now=True),
        _at("emptied_at"),
        sa.Column("emptied_why", sa.String(16), nullable=True),
        sa.CheckConstraint(
            "num_nulls(emptied_at, emptied_why) = CASE WHEN manifest IS NULL THEN 0 ELSE 2 END",
            name="ck_method_releases_emptied",
        ),
        sa.CheckConstraint(
            "emptied_why IN ('withdrawn', 'expired')", name="ck_method_releases_emptied_why"
        ),
        sa.UniqueConstraint("id", "org_id", "person_id", name="uq_method_releases_person"),
        _member("method_releases"),
    )
    # The content of an expired one can be made again, as a release of its own.
    op.create_index(
        "uq_method_releases_manifest",
        "method_releases",
        ["org_id", "person_id", "manifest_sha256"],
        unique=True,
        postgresql_where=sa.text("emptied_why IS DISTINCT FROM 'expired'"),
    )
    op.create_table(
        "method_blobs",
        _uuid("org_id"),
        _uuid("person_id"),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("data", sa.LargeBinary(), nullable=False),
        _at("created_at", now=True),
        sa.PrimaryKeyConstraint("org_id", "person_id", "sha256", name="pk_method_blobs"),
        _member("method_blobs"),
    )
    op.create_table(
        "method_release_files",
        _uuid("release_id"),
        _uuid("org_id"),
        _uuid("person_id"),
        sa.Column("path", sa.Text(), nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("size", sa.Integer(), nullable=False),
        sa.Column("executable", sa.Boolean(), nullable=False),
        # These very bytes under this path hold something that looks like a
        # secret and was declared an invented example.
        sa.Column("secret_example", sa.Boolean(), nullable=False),
        # No foreign key: emptying the bin leaves a release as it was approved,
        # and a key would either stop it or take the release along.
        _uuid("note_id", nullable=True),
        sa.PrimaryKeyConstraint("release_id", "path", name="pk_method_release_files"),
        _of_release("method_release_files"),
        # Deferred: a member who leaves takes releases and blobs along in two
        # cascades, whose order nothing states.
        sa.ForeignKeyConstraint(
            ["org_id", "person_id", "sha256"],
            ["method_blobs.org_id", "method_blobs.person_id", "method_blobs.sha256"],
            deferrable=True,
            initially="DEFERRED",
            name="fk_method_release_files_blob_method_blobs",
        ),
    )
    op.create_index(
        "ix_method_release_files_blob", "method_release_files", ["org_id", "person_id", "sha256"]
    )
    op.create_index(
        "ix_method_release_files_note_id",
        "method_release_files",
        ["note_id"],
        postgresql_where=sa.text("note_id IS NOT NULL"),
    )
    op.create_table(
        "method_activations",
        _id(),
        _uuid("release_id"),
        _uuid("org_id"),
        _uuid("person_id"),
        _at("opened_at", now=True),
        _at("ended_at"),
        sa.Column("end_reason", sa.String(16), nullable=True),
        sa.CheckConstraint(
            "(ended_at IS NULL) = (end_reason IS NULL)", name="ck_method_activations_ended"
        ),
        sa.CheckConstraint(
            "end_reason IN ('replaced', 'stopped', 'withdrawn')",
            name="ck_method_activations_end_reason",
        ),
        _of_release("method_activations"),
    )
    op.create_index("ix_method_activations_release_id", "method_activations", ["release_id"])
    op.create_index(
        "ix_method_activations_person_id", "method_activations", ["person_id", "opened_at"]
    )
    op.create_index(
        "uq_method_activations_open",
        "method_activations",
        ["person_id"],
        unique=True,
        postgresql_where=sa.text("ended_at IS NULL"),
    )
    op.create_table(
        "method_credentials",
        _id(),
        _uuid(
            "person_id",
            sa.ForeignKey(
                "users.id", ondelete="CASCADE", name="fk_method_credentials_person_id_users"
            ),
        ),
        sa.Column("machine", sa.String(120), nullable=False),
        sa.Column("token_sha256", sa.LargeBinary(), nullable=False),
        _at("created_at", now=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        _at("revoked_at"),
        _at("last_asked_at"),
        sa.Column("last_served_sha256", sa.String(64), nullable=True),
        sa.UniqueConstraint("token_sha256", name="uq_method_credentials_token_sha256"),
    )
    op.create_index("ix_method_credentials_person_id", "method_credentials", ["person_id"])

    for sql in (*FUNCTIONS, *TRIGGERS):
        op.execute(sql)
    bind = op.get_bind()
    owner = bind.execute(sa.text("SELECT quote_ident(current_user)")).scalar_one()
    for table in (*KEPT, "method_credentials"):
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        create_owner_session_policy(bind, table)
    for table, name, rest in POLICIES:
        op.execute(f"CREATE POLICY {name} ON {table} {rest}")
    for table in KEPT:
        op.execute(f"CREATE POLICY {table}_upkeep ON {table} TO {owner} USING ({_UPKEEP})")
    for signature in CALLED:
        op.execute(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC")
        op.execute(f"GRANT EXECUTE ON FUNCTION {signature} TO mycelium_app")
    for sql in GRANTS:
        op.execute(sql)


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.execute("DROP TRIGGER trg_organizations_personal_no_methods ON organizations")
    for table, name, _rest in POLICIES:
        op.execute(f"DROP POLICY IF EXISTS {name} ON {table}")
    for table in (
        "method_credentials",
        "method_activations",
        "method_release_files",
        "method_blobs",
        "method_releases",
    ):
        op.drop_table(table)
    for signature in (
        *CALLED,
        "method_content_is_written_once()",
        "method_releases_only_emptied()",
        "method_activations_by_the_person()",
        "method_activations_not_personal()",
        "organizations_personal_no_methods()",
        "method_credentials_revoked_once()",
    ):
        op.execute(f"DROP FUNCTION {signature}")
