"""A capability is honoured only while the authority that minted it has
been live without a break since the mint (docs/adr/0108, task 70138d5e).

A capability is a delegation: a person, or an agent credential acting for
one, hands on one action on one resource. Until now its validity was read
from the capability row alone (consumed, revoked, expired), and the
authority behind it from three places that disagreed. The app-level gate
asked ``agent_tokens.minter_authority``, which ignored
``ai_assistants.is_active`` and ``users.is_active``; nothing asked whether
the person was still a member of the workspace; and deleting an assistant
cascaded to its agent tokens and SET NULL on ``minted_by_agent_token_id``,
so a grant whose minter was gone read as one a person had made and passed
every gate. Measured on 2026-12-06: an assistant deactivated, its bearer
refused with 401, the capabilities it had minted still writing.

What this migration makes true, in the database and nowhere else:

``authority_since`` on ``users``, ``ai_assistants`` and ``memberships``
    The instant since which that source of authority has been live without
    a break, NULL while it is not. Kept by a trigger before every insert
    and update, which reads no session setting and overwrites any value a
    statement writes, so it is derived from the row and never set: a user
    or an assistant is live while ``is_active``, a membership while its
    role is above ``guest`` (the floor ``capability_tokens.mint`` asks).
    The instant restarts when the source comes back (reactivated,
    promoted from guest), when a membership is moved to another person or
    workspace, and when an assistant LOSES a scope key: a grant minted
    under the wider scope does not outlive the narrowing. A CHECK ties
    NULL to the flag, so the two cannot disagree. Backfilled with
    ``created_at``, which is when every live row became live as far as the
    database can tell.

``agent_token_authority_since(token)``
    The one place that decides whether an agent credential authorises
    anything: not revoked, not expired, its person active, its assistant
    (if bound) active. Returns the instant since which all of that has
    held, NULL when it does not. ``authenticate_agent_token`` asks it for
    the bearer, ``capability_usable`` for a minter: before, the bearer's
    check was inline in one and a narrower copy in Python
    (``minter_authority``), which is how the two came to disagree.

``member_authority_since(org, user)``
    The same for the person a capability is attributed to: active, and a
    member of the capability's workspace above ``guest``.

``capability_usable(capability_tokens)``
    A capability is usable iff it is unconsumed, unrevoked and unexpired,
    and both its person and (when an agent credential minted it) its
    minter have been live since at or before the instant of the mint.
    Takes the ROW, not an id, so a conditional UPDATE re-checking a row a
    concurrent transaction changed evaluates the new version of it.
    ``authenticate_capability_token`` calls it; so does the redemption's
    spend (``capability_tokens.spend``).

``capability_tokens.minted_by_agent``
    Whether an agent credential minted the grant. The id beside it is a
    reference and is emptied when the token row goes (SET NULL, kept so
    the grant stays on record); this flag is the fact, so a grant whose
    minter is gone is refused instead of read as a person's. A CHECK says
    an id implies the flag.

``authenticate_capability_token``
    Returns, besides the principal, whether an agent minted the grant and
    that minter's assistant scope (NULL for a bare token), so the app-level
    gate confines the route without a second lookup. The signature changes,
    so the function is dropped and created again and its grant restated.

Reactivation does not bring old grants back: the assistant's
``authority_since`` is the instant of the reactivation, later than the
mint of every grant made before the deactivation. A grant lives at most an
hour; the person reactivating an assistant has no way to know which of its
grants leaked while it was off, and minting a new one costs a tool call.

Revision ID: 0067
Revises: 0063
Create Date: 2026-12-08
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0067"
down_revision: str | None = "0063"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


_USERS_SINCE = """
CREATE FUNCTION public.users_authority_since() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public', 'pg_temp'
    AS $fn$
BEGIN
  IF NOT NEW.is_active THEN
    NEW.authority_since := NULL;
  ELSIF TG_OP = 'INSERT' OR NOT OLD.is_active THEN
    NEW.authority_since := now();
  ELSE
    NEW.authority_since := OLD.authority_since;
  END IF;
  RETURN NEW;
END
$fn$
"""

_ASSISTANTS_SINCE = """
CREATE FUNCTION public.ai_assistants_authority_since() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public', 'pg_temp'
    AS $fn$
BEGIN
  IF NOT NEW.is_active THEN
    NEW.authority_since := NULL;
  ELSIF TG_OP = 'INSERT'
        OR NOT OLD.is_active
        OR NEW.org_id IS DISTINCT FROM OLD.org_id
        OR NEW.user_id IS DISTINCT FROM OLD.user_id
        -- A key taken away: what was minted under the wider scope goes.
        -- A key added takes nothing away, so the instant is kept.
        OR NOT (NEW.scope @> OLD.scope) THEN
    NEW.authority_since := now();
  ELSE
    NEW.authority_since := OLD.authority_since;
  END IF;
  RETURN NEW;
END
$fn$
"""

_MEMBERSHIPS_SINCE = """
CREATE FUNCTION public.memberships_authority_since() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public', 'pg_temp'
    AS $fn$
BEGIN
  IF NEW.role = 'guest' THEN
    NEW.authority_since := NULL;
  ELSIF TG_OP = 'INSERT'
        OR OLD.role = 'guest'
        OR NEW.org_id IS DISTINCT FROM OLD.org_id
        OR NEW.user_id IS DISTINCT FROM OLD.user_id THEN
    NEW.authority_since := now();
  ELSE
    NEW.authority_since := OLD.authority_since;
  END IF;
  RETURN NEW;
END
$fn$
"""

_CREDENTIAL_SINCE = """
CREATE FUNCTION public.agent_token_authority_since(p_token uuid) RETURNS timestamptz
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public', 'pg_temp'
    AS $fn$
DECLARE
  v_found boolean := false;
  v_created timestamptz;
  v_revoked timestamptz;
  v_expires timestamptz;
  v_bound boolean;
  v_user_since timestamptz;
  v_assistant_since timestamptz;
BEGIN
  -- agent_tokens and ai_assistants are under row-level security without
  -- FORCE, and users under none, so their owner reads them whatever
  -- workspace the caller's session is in.
  SELECT true, t.created_at, t.revoked_at, t.expires_at, t.assistant_id IS NOT NULL,
         u.authority_since, a.authority_since
    INTO v_found, v_created, v_revoked, v_expires, v_bound, v_user_since, v_assistant_since
    FROM agent_tokens t
    JOIN users u ON u.id = t.user_id
    LEFT JOIN ai_assistants a ON a.id = t.assistant_id
   WHERE t.id = p_token;
  IF v_found IS NOT TRUE
     OR v_revoked IS NOT NULL
     OR (v_expires IS NOT NULL AND v_expires <= now())
     OR v_user_since IS NULL
     OR (v_bound AND v_assistant_since IS NULL) THEN
    RETURN NULL;
  END IF;
  -- greatest() skips NULLs, which is why every NULL that means "not live"
  -- was refused above and only an unbound token's assistant reaches here.
  RETURN greatest(v_created, v_user_since, v_assistant_since);
END
$fn$
"""

_MEMBER_SINCE = """
CREATE FUNCTION public.member_authority_since(p_org uuid, p_user uuid) RETURNS timestamptz
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public', 'pg_temp'
    AS $fn$
DECLARE
  v_user_since timestamptz;
  v_member_since timestamptz;
  v_prev_org text := current_setting('app.current_org', true);
BEGIN
  SELECT u.authority_since INTO v_user_since FROM users u WHERE u.id = p_user;
  -- memberships is under FORCED row-level security: read it as the
  -- workspace it belongs to, then put the caller's setting back.
  PERFORM set_config('app.current_org', p_org::text, true);
  SELECT m.authority_since INTO v_member_since
    FROM memberships m WHERE m.org_id = p_org AND m.user_id = p_user;
  PERFORM set_config('app.current_org', coalesce(v_prev_org, ''), true);
  IF v_user_since IS NULL OR v_member_since IS NULL THEN
    RETURN NULL;
  END IF;
  RETURN greatest(v_user_since, v_member_since);
END
$fn$
"""

_USABLE = """
CREATE FUNCTION public.capability_usable(c public.capability_tokens) RETURNS boolean
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public', 'pg_temp'
    AS $fn$
DECLARE
  v_since timestamptz;
BEGIN
  IF c.id IS NULL
     OR c.consumed_at IS NOT NULL
     OR c.revoked_at IS NOT NULL
     OR c.expires_at <= now() THEN
    RETURN false;
  END IF;
  -- Live NOW is not enough: live since the mint, so an authority that
  -- lapsed and came back does not bring back what was minted before.
  v_since := member_authority_since(c.org_id, c.user_id);
  IF v_since IS NULL OR v_since > c.created_at THEN
    RETURN false;
  END IF;
  IF c.minted_by_agent THEN
    -- A NULL id here is a minter that was deleted: refused, never read
    -- as a grant a person made.
    v_since := agent_token_authority_since(c.minted_by_agent_token_id);
    IF v_since IS NULL OR v_since > c.created_at THEN
      RETURN false;
    END IF;
  END IF;
  RETURN true;
END
$fn$
"""

_AUTH_CAP = """
CREATE FUNCTION public.authenticate_capability_token(
  p_hash bytea,
  OUT out_token_id uuid,
  OUT out_user_id uuid,
  OUT out_org_id uuid,
  OUT out_action text,
  OUT out_resource_kind text,
  OUT out_resource_id uuid,
  OUT out_minted_by_agent boolean,
  OUT out_minter_assistant_scope jsonb
) RETURNS SETOF record
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public', 'pg_temp'
    AS $fn$
    DECLARE
      v capability_tokens%ROWTYPE;
      v_bound boolean;
      v_scope jsonb;
      v_prev_org text := current_setting('app.current_org', true);
      v_prev_user text := current_setting('app.current_user', true);
    BEGIN
      PERFORM set_config('app.current_org', '', true);
      PERFORM set_config('app.current_user', '', true);
      SELECT * INTO v FROM capability_tokens t WHERE t.token_hash = p_hash;
      PERFORM set_config('app.current_org', coalesce(v_prev_org, ''), true);
      PERFORM set_config('app.current_user', coalesce(v_prev_user, ''), true);

      IF v.id IS NULL OR NOT capability_usable(v) THEN
        RETURN;
      END IF;

      IF v.minted_by_agent THEN
        SELECT t.assistant_id IS NOT NULL, a.scope INTO v_bound, v_scope
          FROM agent_tokens t
          LEFT JOIN ai_assistants a ON a.id = t.assistant_id
         WHERE t.id = v.minted_by_agent_token_id;
      END IF;

      out_token_id := v.id;
      out_user_id := v.user_id;
      out_org_id := v.org_id;
      out_action := v.action;
      out_resource_kind := v.resource_kind;
      out_resource_id := v.resource_id;
      out_minted_by_agent := v.minted_by_agent;
      -- NULL only for a grant no assistant stands behind (a person's, or a
      -- bare token's); a bound assistant's scope is never NULL, so it can
      -- never read as "no restriction".
      out_minter_assistant_scope := CASE WHEN v_bound THEN coalesce(v_scope, '[]'::jsonb) END;
      RETURN NEXT;
    END
    $fn$
"""

# 0015's body, for the downgrade: the signature it had before this one.
_AUTH_CAP_0015 = """
CREATE FUNCTION public.authenticate_capability_token(
  p_hash bytea,
  OUT out_token_id uuid,
  OUT out_user_id uuid,
  OUT out_org_id uuid,
  OUT out_action text,
  OUT out_resource_kind text,
  OUT out_resource_id uuid
) RETURNS SETOF record
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public', 'pg_temp'
    AS $$
    DECLARE
      v_id uuid;
      v_user uuid;
      v_org uuid;
      v_action text;
      v_kind text;
      v_resource uuid;
      v_expires timestamptz;
      v_consumed timestamptz;
      v_revoked timestamptz;
      v_prev_org text := current_setting('app.current_org', true);
      v_prev_user text := current_setting('app.current_user', true);
    BEGIN
      PERFORM set_config('app.current_org', '', true);
      PERFORM set_config('app.current_user', '', true);

      SELECT t.id, t.user_id, t.org_id, t.action, t.resource_kind,
             t.resource_id, t.expires_at, t.consumed_at, t.revoked_at
        INTO v_id, v_user, v_org, v_action, v_kind,
             v_resource, v_expires, v_consumed, v_revoked
        FROM capability_tokens t
        WHERE t.token_hash = p_hash;

      PERFORM set_config('app.current_org', coalesce(v_prev_org, ''), true);
      PERFORM set_config('app.current_user', coalesce(v_prev_user, ''), true);

      IF v_id IS NULL
         OR v_consumed IS NOT NULL
         OR v_revoked IS NOT NULL
         OR v_expires <= now() THEN
        RETURN;
      END IF;

      out_token_id := v_id;
      out_user_id := v_user;
      out_org_id := v_org;
      out_action := v_action;
      out_resource_kind := v_kind;
      out_resource_id := v_resource;
      RETURN NEXT;
    END
    $$;
"""

_AUTH_CAP_SIG = "public.authenticate_capability_token(bytea)"

# 0041's body with its inline liveness test replaced by the one function
# that decides it. Signature unchanged, so the function keeps its ACL.
_AUTH_AGENT = """
CREATE OR REPLACE FUNCTION public.authenticate_agent_token(
    p_hash bytea,
    OUT out_token_id uuid,
    OUT out_user_id uuid,
    OUT out_org_id uuid,
    OUT out_scope text,
    OUT out_assistant_id uuid,
    OUT out_assistant_scope jsonb,
    OUT out_assistant_active boolean,
    OUT out_workspace_binding text
) RETURNS SETOF record
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public', 'pg_temp'
    AS $fn$
    DECLARE
      v_id uuid;
      v_user uuid;
      v_org uuid;
      v_scope text;
      v_assistant_id uuid;
      v_assistant_scope jsonb;
      v_assistant_active boolean;
      v_binding text;
      v_prev_org text := current_setting('app.current_org', true);
      v_prev_user text := current_setting('app.current_user', true);
    BEGIN
      PERFORM set_config('app.current_org', '', true);
      PERFORM set_config('app.current_user', '', true);

      SELECT t.id, t.user_id, t.org_id, t.scope,
             t.assistant_id, a.scope, a.is_active,
             t.workspace_binding::text
        INTO v_id, v_user, v_org, v_scope,
             v_assistant_id, v_assistant_scope, v_assistant_active,
             v_binding
        FROM agent_tokens t
        LEFT JOIN ai_assistants a ON a.id = t.assistant_id
        WHERE t.token_hash = p_hash;

      IF v_id IS NULL OR agent_token_authority_since(v_id) IS NULL THEN
        PERFORM set_config('app.current_org', coalesce(v_prev_org, ''), true);
        PERFORM set_config('app.current_user', coalesce(v_prev_user, ''), true);
        RETURN;
      END IF;

      PERFORM set_config('app.current_org', v_org::text, true);
      PERFORM set_config('app.current_user', v_user::text, true);
      UPDATE agent_tokens SET last_used_at = now(), updated_at = now()
        WHERE id = v_id
          AND (last_used_at IS NULL OR last_used_at < now() - interval '1 minute');
      PERFORM set_config('app.current_org', coalesce(v_prev_org, ''), true);
      PERFORM set_config('app.current_user', coalesce(v_prev_user, ''), true);

      out_token_id := v_id;
      out_user_id := v_user;
      out_org_id := v_org;
      out_scope := v_scope;
      out_assistant_id := v_assistant_id;
      out_assistant_scope := v_assistant_scope;
      out_assistant_active := v_assistant_active;
      -- Never NULL: the column is NOT NULL with a default, and a
      -- credential whose tenancy could not be read must not authenticate
      -- as though it were unconfined.
      out_workspace_binding := coalesce(v_binding, 'workspace');
      RETURN NEXT;
    END
    $fn$;
"""

# 0041's body, byte for byte, for the downgrade.
_AUTH_AGENT_0041 = """
CREATE OR REPLACE FUNCTION public.authenticate_agent_token(
    p_hash bytea,
    OUT out_token_id uuid,
    OUT out_user_id uuid,
    OUT out_org_id uuid,
    OUT out_scope text,
    OUT out_assistant_id uuid,
    OUT out_assistant_scope jsonb,
    OUT out_assistant_active boolean,
    OUT out_workspace_binding text
) RETURNS SETOF record
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public', 'pg_temp'
    AS $fn$
    DECLARE
      v_id uuid;
      v_user uuid;
      v_org uuid;
      v_scope text;
      v_expires timestamptz;
      v_revoked timestamptz;
      v_assistant_id uuid;
      v_assistant_scope jsonb;
      v_assistant_active boolean;
      v_user_active boolean;
      v_binding text;
      v_prev_org text := current_setting('app.current_org', true);
      v_prev_user text := current_setting('app.current_user', true);
    BEGIN
      PERFORM set_config('app.current_org', '', true);
      PERFORM set_config('app.current_user', '', true);

      SELECT t.id, t.user_id, t.org_id, t.scope, t.expires_at, t.revoked_at,
             t.assistant_id, a.scope, a.is_active, u.is_active,
             t.workspace_binding::text
        INTO v_id, v_user, v_org, v_scope, v_expires, v_revoked,
             v_assistant_id, v_assistant_scope, v_assistant_active, v_user_active,
             v_binding
        FROM agent_tokens t
        LEFT JOIN ai_assistants a ON a.id = t.assistant_id
        LEFT JOIN users u ON u.id = t.user_id
        WHERE t.token_hash = p_hash;

      IF v_id IS NULL
         OR v_revoked IS NOT NULL
         OR (v_expires IS NOT NULL AND v_expires <= now())
         OR v_user_active IS DISTINCT FROM true
         OR (v_assistant_id IS NOT NULL AND v_assistant_active IS DISTINCT FROM true) THEN
        PERFORM set_config('app.current_org', coalesce(v_prev_org, ''), true);
        PERFORM set_config('app.current_user', coalesce(v_prev_user, ''), true);
        RETURN;
      END IF;

      PERFORM set_config('app.current_org', v_org::text, true);
      PERFORM set_config('app.current_user', v_user::text, true);
      UPDATE agent_tokens SET last_used_at = now(), updated_at = now()
        WHERE id = v_id
          AND (last_used_at IS NULL OR last_used_at < now() - interval '1 minute');
      PERFORM set_config('app.current_org', coalesce(v_prev_org, ''), true);
      PERFORM set_config('app.current_user', coalesce(v_prev_user, ''), true);

      out_token_id := v_id;
      out_user_id := v_user;
      out_org_id := v_org;
      out_scope := v_scope;
      out_assistant_id := v_assistant_id;
      out_assistant_scope := v_assistant_scope;
      out_assistant_active := v_assistant_active;
      -- Never NULL: the column is NOT NULL with a default, and a
      -- credential whose tenancy could not be read must not authenticate
      -- as though it were unconfined.
      out_workspace_binding := coalesce(v_binding, 'workspace');
      RETURN NEXT;
    END
    $fn$;
"""

# (table, the column the trigger function reads to decide liveness,
#  the CHECK that ties authority_since to it, trigger function, its body)
_SOURCES: tuple[tuple[str, str, str, str], ...] = (
    ("users", "is_active", "users_authority_since", _USERS_SINCE),
    ("ai_assistants", "is_active", "ai_assistants_authority_since", _ASSISTANTS_SINCE),
    ("memberships", "role <> 'guest'", "memberships_authority_since", _MEMBERSHIPS_SINCE),
)


def upgrade() -> None:
    # Adding nullable columns and CHECKs queues behind any open reader of
    # these tables: the same budget as 0060 to 0063.
    op.execute("SET LOCAL lock_timeout = '10s'")
    for table, live, fn, body in _SOURCES:
        op.add_column(table, sa.Column("authority_since", sa.DateTime(timezone=True)))
        op.execute(f"UPDATE {table} SET authority_since = created_at WHERE {live}")
        op.create_check_constraint(
            op.f(f"ck_{table}_authority_since_iff_live"),
            table,
            f"({live}) = (authority_since IS NOT NULL)",
        )
        op.execute(body)
        op.execute(
            f"CREATE TRIGGER trg_{fn} BEFORE INSERT OR UPDATE ON {table} "
            f"FOR EACH ROW EXECUTE FUNCTION {fn}()"
        )

    op.add_column(
        "capability_tokens",
        sa.Column("minted_by_agent", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.execute(
        "UPDATE capability_tokens SET minted_by_agent = true "
        "WHERE minted_by_agent_token_id IS NOT NULL"
    )
    op.create_check_constraint(
        op.f("ck_capability_tokens_minter_id_implies_agent"),
        "capability_tokens",
        "minted_by_agent OR minted_by_agent_token_id IS NULL",
    )

    op.execute(_CREDENTIAL_SINCE)
    op.execute(_MEMBER_SINCE)
    op.execute(_USABLE)
    op.execute(_AUTH_AGENT)
    op.execute(f"DROP FUNCTION {_AUTH_CAP_SIG}")
    op.execute(_AUTH_CAP)
    for sig in (
        _AUTH_CAP_SIG,
        "public.capability_usable(public.capability_tokens)",
        "public.agent_token_authority_since(uuid)",
        "public.member_authority_since(uuid, uuid)",
    ):
        op.execute(f"REVOKE ALL ON FUNCTION {sig} FROM PUBLIC")
    # The app calls these two directly: the authenticator, and the predicate
    # in the spend's conditional UPDATE. The other two are reached only
    # through them, as their owner.
    op.execute(f"GRANT EXECUTE ON FUNCTION {_AUTH_CAP_SIG} TO mycelium_app")
    op.execute(
        "GRANT EXECUTE ON FUNCTION public.capability_usable(public.capability_tokens) "
        "TO mycelium_app"
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.execute(f"DROP FUNCTION {_AUTH_CAP_SIG}")
    op.execute(_AUTH_CAP_0015)
    op.execute(f"REVOKE ALL ON FUNCTION {_AUTH_CAP_SIG} FROM PUBLIC")
    op.execute(f"GRANT EXECUTE ON FUNCTION {_AUTH_CAP_SIG} TO mycelium_app")
    op.execute(_AUTH_AGENT_0041)
    op.execute("DROP FUNCTION public.capability_usable(public.capability_tokens)")
    op.execute("DROP FUNCTION public.member_authority_since(uuid, uuid)")
    op.execute("DROP FUNCTION public.agent_token_authority_since(uuid)")
    op.drop_constraint(
        op.f("ck_capability_tokens_minter_id_implies_agent"), "capability_tokens", type_="check"
    )
    op.drop_column("capability_tokens", "minted_by_agent")
    for table, _live, fn, _body in reversed(_SOURCES):
        op.execute(f"DROP TRIGGER trg_{fn} ON {table}")
        op.execute(f"DROP FUNCTION public.{fn}()")
        op.drop_constraint(op.f(f"ck_{table}_authority_since_iff_live"), table, type_="check")
        op.drop_column(table, "authority_since")
