"""A workspace can be personal: its owner is its only member, and no
account-wide credential reaches it.

A person may keep personal and health data in a workspace of their own,
and the workspace is already the boundary every table's row-level security
draws.
What was missing is that "personal" was a habit rather than a property:
nothing stopped a second member from being added to the workspace that
held a person's health notes, and an ``account``-bound credential (the
browser panel, a device login) reached it like any other workspace of its
holder. See docs/adr/0101.

``organizations.personal_owner_id``
    NULL for an ordinary workspace; the owner's user id for a personal
    one. ``ON DELETE NO ACTION``, deliberately neither of the convenient
    choices: ``SET NULL`` would quietly turn a personal workspace into an
    ordinary one the moment its person went away, which is exactly the
    state in which nobody is left to notice; ``CASCADE`` would erase a
    workspace as a side effect of removing a user row. Erasure is the
    owner's act (deleting the workspace), so the user row cannot go first.
    NO ACTION rather than RESTRICT so that a future account erasure can
    remove both in one statement: the check runs at the end of it.

``trg_memberships_personal`` / ``trg_organizations_personal``
    The rule lives in the database, because members are added by a
    SECURITY DEFINER function and by provisioning, and a future path that
    forgets the service-level check must still be refused. A membership
    for anyone but the personal owner is refused, guests included;
    marking a workspace personal is refused while anyone else is a member,
    or when the person named is not an owner of it. Both functions take a
    row lock that conflicts with the other side (``FOR SHARE`` on the
    workspace row against the ``UPDATE`` that marks it), so a member added
    concurrently with the marking cannot slip between the two checks.

``credential_reaches_workspace(org, subject)``
    False exactly when the session is opened for an ``account``-bound
    agent token (or for a capability token one of those minted) and the
    workspace is personal. ``tenant_session`` asks it whenever a request
    publishes the credential it carries, which is the one point every
    REST and MCP door passes through. SECURITY DEFINER because an account
    token's row lives in the workspace it was minted in, which is not
    necessarily the one being entered.

``set_organization_personal(org, user, personal)``
    Owner-only, mirroring ``set_organization_status``. The triggers above
    do the refusing; this function only checks the caller.

``list_user_organizations`` gains ``personal``: the switcher shows it, and
``GET /agent/workspaces`` leaves a personal workspace out of what an
account-wide credential is told it may act on. DROP + CREATE because the
OUT columns are the return type; the ACL is re-issued with it.

Revision ID: 0059
Revises: 0058
Create Date: 2026-12-06
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID as PG_UUID

revision: str = "0059"
down_revision: str | None = "0058"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


_MEMBERSHIP_GUARD = """
CREATE FUNCTION public.memberships_personal_guard() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public', 'pg_temp'
    AS $fn$
DECLARE
  v_owner uuid;
  v_prev_org text := current_setting('app.current_org', true);
BEGIN
  -- organizations is under FORCE row-level security and this body runs as
  -- its owner on behalf of the app's session: point the tenant at the
  -- membership's workspace, or the read below sees no row and lets every
  -- insert through. Fail-open is the one outcome this guard cannot have.
  PERFORM set_config('app.current_org', NEW.org_id::text, true);
  -- FOR SHARE conflicts with the UPDATE that marks a workspace personal,
  -- so the two checks cannot both pass on a stale reading of each other.
  SELECT personal_owner_id INTO v_owner
    FROM organizations WHERE id = NEW.org_id FOR SHARE;
  PERFORM set_config('app.current_org', coalesce(v_prev_org, ''), true);
  IF v_owner IS NOT NULL AND NEW.user_id <> v_owner THEN
    RAISE EXCEPTION 'workspace.personal_members_refused' USING ERRCODE = 'P0001';
  END IF;
  RETURN NEW;
END
$fn$
"""

_ORGANIZATION_GUARD = """
CREATE FUNCTION public.organizations_personal_guard() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public', 'pg_temp'
    AS $fn$
DECLARE
  v_prev_org text := current_setting('app.current_org', true);
  v_others boolean;
  v_is_owner boolean;
BEGIN
  IF NEW.personal_owner_id IS NULL THEN
    RETURN NEW;
  END IF;
  PERFORM set_config('app.current_org', NEW.id::text, true);
  SELECT EXISTS (
           SELECT 1 FROM memberships
            WHERE org_id = NEW.id AND user_id <> NEW.personal_owner_id),
         EXISTS (
           SELECT 1 FROM memberships
            WHERE org_id = NEW.id AND user_id = NEW.personal_owner_id
              AND role = 'owner')
    INTO v_others, v_is_owner;
  PERFORM set_config('app.current_org', coalesce(v_prev_org, ''), true);
  IF v_others THEN
    RAISE EXCEPTION 'workspace.personal_not_sole' USING ERRCODE = 'P0001';
  END IF;
  -- On INSERT the workspace has no members yet: provisioning adds the
  -- owner right after, and the membership guard admits only them.
  IF TG_OP = 'UPDATE' AND NOT v_is_owner THEN
    RAISE EXCEPTION 'workspace.not_owner' USING ERRCODE = 'P0001';
  END IF;
  RETURN NEW;
END
$fn$
"""

_REACHES = """
CREATE FUNCTION public.credential_reaches_workspace(p_org uuid, p_subject uuid)
    RETURNS boolean
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public', 'pg_temp'
    AS $fn$
DECLARE
  v_binding text;
  v_personal uuid;
  v_prev_org text := current_setting('app.current_org', true);
BEGIN
  -- agent_tokens and capability_tokens are under row-level security
  -- without FORCE, so their owner reads them across workspaces: an
  -- account token's row lives where it was minted, not where it is used.
  SELECT t.workspace_binding::text INTO v_binding
    FROM agent_tokens t WHERE t.id = p_subject;
  IF v_binding IS NULL THEN
    -- A capability token carries the authority of the agent token that
    -- minted it, its reach included.
    SELECT t.workspace_binding::text INTO v_binding
      FROM capability_tokens c
      JOIN agent_tokens t ON t.id = c.minted_by_agent_token_id
     WHERE c.id = p_subject;
  END IF;
  IF v_binding IS DISTINCT FROM 'account' THEN
    RETURN true;
  END IF;
  PERFORM set_config('app.current_org', p_org::text, true);
  SELECT personal_owner_id INTO v_personal FROM organizations WHERE id = p_org;
  PERFORM set_config('app.current_org', coalesce(v_prev_org, ''), true);
  RETURN v_personal IS NULL;
END
$fn$
"""

_SET_PERSONAL = """
CREATE FUNCTION public.set_organization_personal(p_org uuid, p_user uuid, p_personal boolean)
    RETURNS void
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public', 'pg_temp'
    AS $fn$
DECLARE
  v_prev_org text := current_setting('app.current_org', true);
  v_prev_user text := current_setting('app.current_user', true);
BEGIN
  PERFORM set_config('app.current_org', p_org::text, true);
  PERFORM set_config('app.current_user', p_user::text, true);
  IF NOT EXISTS (
    SELECT 1 FROM memberships
    WHERE org_id = p_org AND user_id = p_user AND role = 'owner'
  ) THEN
    PERFORM set_config('app.current_org', coalesce(v_prev_org, ''), true);
    PERFORM set_config('app.current_user', coalesce(v_prev_user, ''), true);
    RAISE EXCEPTION 'workspace.not_owner' USING ERRCODE = 'P0001';
  END IF;
  UPDATE organizations
     SET personal_owner_id = CASE WHEN p_personal THEN p_user ELSE NULL END,
         version = version + 1
   WHERE id = p_org;
  PERFORM set_config('app.current_org', coalesce(v_prev_org, ''), true);
  PERFORM set_config('app.current_user', coalesce(v_prev_user, ''), true);
END
$fn$
"""

# The listing as the baseline defines it, plus the one column. Reproduced
# whole: a plpgsql body is not composable.
_LIST_WITH_PERSONAL = """
CREATE FUNCTION public.list_user_organizations(p_user_id uuid)
    RETURNS TABLE(org_id uuid, name text, role text, status text, personal boolean)
    LANGUAGE plpgsql STABLE SECURITY DEFINER
    SET search_path TO 'public', 'pg_temp'
    AS $fn$
DECLARE
  v_prev_user text := current_setting('app.current_user', true);
BEGIN
  PERFORM set_config('app.current_user', p_user_id::text, true);
  RETURN QUERY
    SELECT o.id, o.name::text, m.role::text, o.status::text,
           o.personal_owner_id IS NOT NULL
    FROM memberships m
    JOIN organizations o ON o.id = m.org_id
    WHERE m.user_id = p_user_id;
  PERFORM set_config('app.current_user', coalesce(v_prev_user, ''), true);
END
$fn$
"""

_LIST_BASELINE = """
CREATE FUNCTION public.list_user_organizations(p_user_id uuid)
    RETURNS TABLE(org_id uuid, name text, role text, status text)
    LANGUAGE plpgsql STABLE SECURITY DEFINER
    SET search_path TO 'public', 'pg_temp'
    AS $fn$
DECLARE
  v_prev_user text := current_setting('app.current_user', true);
BEGIN
  PERFORM set_config('app.current_user', p_user_id::text, true);
  RETURN QUERY
    SELECT o.id, o.name::text, m.role::text, o.status::text
    FROM memberships m
    JOIN organizations o ON o.id = m.org_id
    WHERE m.user_id = p_user_id;
  PERFORM set_config('app.current_user', coalesce(v_prev_user, ''), true);
END
$fn$
"""

_LIST_SIG = "public.list_user_organizations(uuid)"
_CALLABLE = (
    "public.credential_reaches_workspace(uuid, uuid)",
    "public.set_organization_personal(uuid, uuid, boolean)",
)
_TRIGGER_FNS = (
    "public.memberships_personal_guard()",
    "public.organizations_personal_guard()",
)


def _grant(signature: str) -> None:
    op.execute(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC")
    op.execute(f"GRANT EXECUTE ON FUNCTION {signature} TO mycelium_app")


def upgrade() -> None:
    # The foreign key takes a SHARE ROW EXCLUSIVE lock on users and the
    # column an ACCESS EXCLUSIVE on organizations, which every request
    # reads. Behind an open transaction the migration would queue every
    # one of them behind it: ten seconds, then fail and be retried.
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.add_column(
        "organizations",
        sa.Column("personal_owner_id", PG_UUID(as_uuid=True), nullable=True),
    )
    op.create_foreign_key(
        "fk_organizations_personal_owner_id_users",
        "organizations",
        "users",
        ["personal_owner_id"],
        ["id"],
        ondelete="NO ACTION",
    )
    op.execute(_MEMBERSHIP_GUARD)
    op.execute(_ORGANIZATION_GUARD)
    for fn in _TRIGGER_FNS:
        op.execute(f"REVOKE ALL ON FUNCTION {fn} FROM PUBLIC")
    op.execute(
        "CREATE TRIGGER trg_memberships_personal BEFORE INSERT OR UPDATE OF org_id, user_id "
        "ON public.memberships FOR EACH ROW EXECUTE FUNCTION public.memberships_personal_guard()"
    )
    op.execute(
        "CREATE TRIGGER trg_organizations_personal "
        "BEFORE INSERT OR UPDATE OF personal_owner_id ON public.organizations "
        "FOR EACH ROW EXECUTE FUNCTION public.organizations_personal_guard()"
    )
    op.execute(_REACHES)
    op.execute(_SET_PERSONAL)
    for fn in _CALLABLE:
        _grant(fn)
    op.execute(f"DROP FUNCTION {_LIST_SIG}")
    op.execute(_LIST_WITH_PERSONAL)
    _grant(_LIST_SIG)


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.execute(f"DROP FUNCTION {_LIST_SIG}")
    op.execute(_LIST_BASELINE)
    # The baseline grants ALL; EXECUTE is the only privilege a function has.
    _grant(_LIST_SIG)
    op.execute("DROP FUNCTION public.set_organization_personal(uuid, uuid, boolean)")
    op.execute("DROP FUNCTION public.credential_reaches_workspace(uuid, uuid)")
    op.execute("DROP TRIGGER trg_organizations_personal ON public.organizations")
    op.execute("DROP TRIGGER trg_memberships_personal ON public.memberships")
    op.execute("DROP FUNCTION public.organizations_personal_guard()")
    op.execute("DROP FUNCTION public.memberships_personal_guard()")
    op.drop_constraint(
        "fk_organizations_personal_owner_id_users", "organizations", type_="foreignkey"
    )
    op.drop_column("organizations", "personal_owner_id")
