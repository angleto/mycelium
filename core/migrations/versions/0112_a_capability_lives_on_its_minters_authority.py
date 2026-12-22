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

``authority_since`` on ``users``, ``ai_assistants``, ``memberships`` and ``agent_tokens``
    The instant since which that source of authority has been live without
    a break, NULL while it is not. Kept by a trigger before every insert
    and update, which reads no session setting and overwrites any value a
    statement writes, so it is derived from the row and never set: a user
    or an assistant is live while ``is_active``, a membership while its
    role is above ``guest`` (the floor ``capability_tokens.mint`` asks),
    an agent token while it is not revoked. The instant restarts when the
    source comes back (reactivated, promoted from guest, unrevoked, an
    expiry pushed out after it had passed), when a membership or a token
    is moved to another person or workspace, and when an assistant LOSES a
    scope key: a grant minted under the wider scope does not outlive the
    narrowing. A CHECK ties NULL to the flag, so the two cannot disagree
    (an agent token's expiry is a matter of the clock, so it is read at the
    use and not tied). Every expiry, of a grant and of its minter's token,
    and every restart is read on the wall clock (``clock_timestamp()``), not
    at the start of the transaction (``now()``): a transaction that began
    before an expiry and read after it saw an expired minter or grant as
    live, and one that began before a mint and restarted a source after it
    dated the restart before the grant (found by the capability theory,
    task fe7a2393, on 2026-12-21). Backfilled with ``created_at``, which is
    when every live row became live as far as the database can tell.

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
    spend (``capability_tokens.spend``); so does the mint.

``capability_tokens_born_usable``
    Before every insert into ``capability_tokens``: the row is refused
    (SQLSTATE MW003) unless ``capability_usable`` holds for it, read after
    taking FOR SHARE on the person, the membership, the minter's assistant
    and the minter's token. Without it the mint asked nothing: only the
    bearer's authentication did, in an earlier transaction, so a grant
    could be written while its assistant was off, and since a
    reactivation's instant is the START of its transaction, a grant
    written while that reactivation was still open outlived it (verified
    2026-12-08). With it a grant is never written while its authority is
    off, and a change to that authority in flight is waited for. It also
    writes who minted and when (``minted_by_agent``, its token id,
    ``created_at``) from the session's actor, overwriting the statement:
    the terms of the rule are not the inserting statement's to choose, and
    the application's own lookup, under row-level security, wrote an
    account-wide credential acting outside its home workspace, and one
    deleted after it authenticated, as the person.

``capability_tokens_keep_identity``
    Before every update of ``capability_tokens``: what a grant is never
    changes after the mint and what it undergoes only narrows it (an expiry
    brought forward, a spend, a revocation, none undone); a write to
    anything else is ignored. The minter's id may only be emptied, by the
    SET NULL of its token's deletion.

``capability_tokens.minted_by_agent``
    Whether an agent credential minted the grant. The id beside it is a
    reference and is emptied when the token row goes (SET NULL, kept so
    the grant stays on record); this flag is the fact, so a grant whose
    minter is gone is refused instead of read as a person's. A CHECK says
    an id implies the flag. Backfilled from the id, and for a grant whose
    minter was deleted before this revision from the mint's audit record
    (see ``_MINTED_BY_A_DELETED_AGENT``).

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

Revision ID: 0112
Revises: 0111
Create Date: 2026-12-08
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0112"
down_revision: str | None = "0111"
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
    NEW.authority_since := clock_timestamp();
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
    NEW.authority_since := clock_timestamp();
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
    NEW.authority_since := clock_timestamp();
  ELSE
    NEW.authority_since := OLD.authority_since;
  END IF;
  RETURN NEW;
END
$fn$
"""

_AGENT_TOKENS_SINCE = """
CREATE FUNCTION public.agent_tokens_authority_since() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public', 'pg_temp'
    AS $fn$
BEGIN
  IF NEW.revoked_at IS NOT NULL THEN
    NEW.authority_since := NULL;
  -- An expiry pushed out after it had passed: the credential was dead in
  -- between, so what it minted before stays dead. Pushing out an expiry
  -- that has not passed yet is no lapse and keeps the instant. Read on the
  -- wall clock, not now(): now() is the START of this transaction, and an
  -- expiry that passes while the extending transaction is open is a lapse
  -- all the same (every use in between was refused). The new instant is
  -- that clock reading, so it follows the lapse it restarts from.
  ELSIF TG_OP = 'UPDATE'
        AND OLD.revoked_at IS NULL
        AND OLD.expires_at IS NOT NULL AND OLD.expires_at <= clock_timestamp()
        AND NEW.expires_at IS DISTINCT FROM OLD.expires_at THEN
    NEW.authority_since := clock_timestamp();
  ELSIF TG_OP = 'INSERT'
        OR OLD.revoked_at IS NOT NULL
        -- A different person, workspace, assistant, scope or tenancy is a
        -- different authority, whatever the row's id.
        OR NEW.user_id IS DISTINCT FROM OLD.user_id
        OR NEW.org_id IS DISTINCT FROM OLD.org_id
        OR NEW.assistant_id IS DISTINCT FROM OLD.assistant_id
        OR NEW.scope IS DISTINCT FROM OLD.scope
        OR NEW.workspace_binding IS DISTINCT FROM OLD.workspace_binding THEN
    NEW.authority_since := clock_timestamp();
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
  v_token_since timestamptz;
  v_revoked timestamptz;
  v_expires timestamptz;
  v_bound boolean;
  v_user_since timestamptz;
  v_assistant_since timestamptz;
BEGIN
  -- agent_tokens and ai_assistants are under row-level security without
  -- FORCE, and users under none, so their owner reads them whatever
  -- workspace the caller's session is in.
  SELECT true, t.authority_since, t.revoked_at, t.expires_at, t.assistant_id IS NOT NULL,
         u.authority_since, a.authority_since
    INTO v_found, v_token_since, v_revoked, v_expires, v_bound, v_user_since, v_assistant_since
    FROM agent_tokens t
    JOIN users u ON u.id = t.user_id
    LEFT JOIN ai_assistants a ON a.id = t.assistant_id
   WHERE t.id = p_token;
  IF v_found IS NOT TRUE
     OR v_revoked IS NOT NULL
     OR v_token_since IS NULL
     OR (v_expires IS NOT NULL AND v_expires <= clock_timestamp())
     OR v_user_since IS NULL
     OR (v_bound AND v_assistant_since IS NULL) THEN
    RETURN NULL;
  END IF;
  -- greatest() skips NULLs, which is why every NULL that means "not live"
  -- was refused above and only an unbound token's assistant reaches here.
  RETURN greatest(v_token_since, v_user_since, v_assistant_since);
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
     OR c.expires_at <= clock_timestamp() THEN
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

# What ``db._refusal_from_trigger`` turns into the refusal of the minting
# credential (auth.token_invalid, 401).
_BORN_USABLE = """
CREATE FUNCTION public.capability_tokens_born_usable() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public', 'pg_temp'
    AS $fn$
DECLARE
  v_kind text := current_setting('app.current_actor_kind', true);
  v_subject text := current_setting('app.current_actor_subject', true);
  v_token uuid;
  v_assistant uuid;
  v_prev_org text := current_setting('app.current_org', true);
BEGIN
  -- WHO minted, and WHEN, are decided here and never taken from the
  -- statement. Both are the terms capability_usable compares, so a value
  -- the inserting statement chose would let it pick the answer: a mint
  -- dated in the future outlives a reactivation, a grant written as a
  -- person's outlives its assistant. The minter used to be resolved by the
  -- application, with a SELECT on agent_tokens under its row-level
  -- security, and that SELECT could not see an account-wide credential
  -- acting outside its home workspace, nor one deleted after its bearer
  -- authenticated: both grants were written as the person's (verified
  -- 2026-12-08). This function is the table's owner and reads every
  -- workspace. What the statement says about the minter is kept only where
  -- it narrows the grant: naming an agent credential adds that
  -- credential's liveness to the rule; it can never take the session's
  -- credential away.
  NEW.created_at := now();
  -- Any session whose actor subject is an agent token minted through that
  -- token, whatever its actor kind. The two doors a credential mints
  -- through publish the presenting credential as the subject:
  -- ``human_api`` on REST (an agent token, or nothing for a person's own
  -- session) and ``mcp_token`` on MCP (the agent token). On those two a
  -- subject that is no agent token is either a credential deleted since
  -- it authenticated, which is a dead minter and not a person, or a
  -- capability being redeemed, which delegates one action and never the
  -- power to delegate: both are refused. Other kinds carry other subjects
  -- (a dispatched run, a connector, an issuer key), which mint as the
  -- person they act for.
  IF v_subject ~* '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$' THEN
    SELECT t.id, t.assistant_id INTO v_token, v_assistant
      FROM agent_tokens t WHERE t.id = v_subject::uuid;
  END IF;
  IF v_token IS NULL AND v_kind IN ('human_api', 'mcp_token')
     AND coalesce(v_subject, '') <> '' THEN
    RAISE EXCEPTION 'capability_minted_without_live_authority' USING ERRCODE = 'MW003';
  END IF;
  IF v_token IS NULL AND NEW.minted_by_agent_token_id IS NOT NULL THEN
    SELECT t.id, t.assistant_id INTO v_token, v_assistant
      FROM agent_tokens t WHERE t.id = NEW.minted_by_agent_token_id;
  END IF;
  NEW.minted_by_agent := NEW.minted_by_agent OR v_token IS NOT NULL
                         OR NEW.minted_by_agent_token_id IS NOT NULL;
  NEW.minted_by_agent_token_id := coalesce(v_token, NEW.minted_by_agent_token_id);
  -- Every row capability_usable reads about the authority is held FOR SHARE
  -- until the mint commits, so a change to it that is in flight (a
  -- reactivation, a deactivation, a revocation, a demotion, a deletion) is
  -- serialised with the mint: the mint waits for it and then judges the
  -- version it committed, instead of the one before it. One order for
  -- every mint: person, membership, assistant, credential. A credential
  -- deleted while the mint waited is found by no lock and refused below.
  PERFORM 1 FROM users u WHERE u.id = NEW.user_id FOR SHARE;
  -- memberships is under FORCED row-level security: read it as the
  -- workspace it belongs to, then put the caller's setting back.
  PERFORM set_config('app.current_org', NEW.org_id::text, true);
  PERFORM 1 FROM memberships m
    WHERE m.org_id = NEW.org_id AND m.user_id = NEW.user_id FOR SHARE;
  PERFORM set_config('app.current_org', coalesce(v_prev_org, ''), true);
  IF v_token IS NOT NULL THEN
    IF v_assistant IS NOT NULL THEN
      PERFORM 1 FROM ai_assistants a WHERE a.id = v_assistant FOR SHARE;
    END IF;
    PERFORM 1 FROM agent_tokens t WHERE t.id = v_token FOR SHARE;
  END IF;
  -- The same rule as at every use, read after the locks: a grant the
  -- authority could not honour now is never written, so no grant exists
  -- that was minted while its minter was off.
  IF NOT capability_usable(NEW) THEN
    RAISE EXCEPTION 'capability_minted_without_live_authority' USING ERRCODE = 'MW003';
  END IF;
  RETURN NEW;
END
$fn$
"""

# Before every update of ``capability_tokens``. What a grant IS (its person,
# workspace, action, resource, hash, mint instant, minter and the worker it
# writes as) never changes after the mint, and what it may still undergo
# only narrows it: an expiry
# brought forward, a spend, a revocation, none of them undone. A statement
# that writes anything else has that part ignored, as ``authority_since``
# ignores a direct write: the instant a grant was minted is the other side
# of the comparison that instant is in, and protecting one side only left
# the application's role able to date a grant after a lapse, or to clear
# the flag that says an agent minted it (verified 2026-12-08). The one
# change to the minter allowed is the reference emptied by ON DELETE SET
# NULL when its token goes; the flag beside it stays, and refuses the grant.
_KEEP_IDENTITY = """
CREATE FUNCTION public.capability_tokens_keep_identity() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public', 'pg_temp'
    AS $fn$
BEGIN
  NEW.id := OLD.id;
  NEW.org_id := OLD.org_id;
  NEW.user_id := OLD.user_id;
  NEW.token_hash := OLD.token_hash;
  NEW.prefix := OLD.prefix;
  NEW.action := OLD.action;
  NEW.resource_kind := OLD.resource_kind;
  NEW.resource_id := OLD.resource_id;
  NEW.created_at := OLD.created_at;
  NEW.minted_by_agent := OLD.minted_by_agent;
  NEW.worker_id := OLD.worker_id;
  IF NEW.minted_by_agent_token_id IS NOT NULL THEN
    NEW.minted_by_agent_token_id := OLD.minted_by_agent_token_id;
  END IF;
  NEW.expires_at := least(OLD.expires_at, NEW.expires_at);
  NEW.consumed_at := coalesce(OLD.consumed_at, NEW.consumed_at);
  NEW.revoked_at := coalesce(OLD.revoked_at, NEW.revoked_at);
  RETURN NEW;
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

# Grants an agent credential minted before this revision, whose credential
# was deleted before it too (an assistant deleted cascades to its tokens):
# the reference was emptied by SET NULL and nothing on the row says an
# agent made them, so the flag above would read them as a person's. The
# mint's audit record still says who: ``capability_tokens.mint`` writes one
# in the minting session, whose actor subject is the agent token on both
# doors an agent mints through (``human_api`` on REST, ``mcp_token`` on
# MCP) and NULL for a person's own session. A subject that is no agent
# token any more is the deleted minter. Excluded: a subject that is a
# capability (the redemption door publishes the capability's id as
# ``mcp_token``; no redemption mints, the exclusion keeps it that way).
# What it does not catch: a grant with no mint record (the record is
# append-only, so only one written before the mint was audited), which
# stays a person's grant and lives at most an hour after the deploy.
_MINTED_BY_A_DELETED_AGENT = """
UPDATE capability_tokens c SET minted_by_agent = true
 WHERE c.minted_by_agent_token_id IS NULL
   AND NOT c.minted_by_agent
   AND EXISTS (
     SELECT 1 FROM activity_log l
      WHERE l.org_id = c.org_id
        AND l.entity = 'capability_token'
        AND l.entity_id = c.id
        AND l.action = 'mint'
        AND l.actor_kind IN ('human_api', 'mcp_token')
        AND l.actor_subject_id IS NOT NULL
        AND NOT EXISTS (SELECT 1 FROM agent_tokens t WHERE t.id = l.actor_subject_id)
        AND NOT EXISTS (SELECT 1 FROM capability_tokens k WHERE k.id = l.actor_subject_id))
"""

# (table, the column the trigger function reads to decide liveness,
#  the CHECK that ties authority_since to it, trigger function, its body)
_SOURCES: tuple[tuple[str, str, str, str], ...] = (
    ("users", "is_active", "users_authority_since", _USERS_SINCE),
    ("ai_assistants", "is_active", "ai_assistants_authority_since", _ASSISTANTS_SINCE),
    ("memberships", "role <> 'guest'", "memberships_authority_since", _MEMBERSHIPS_SINCE),
    ("agent_tokens", "revoked_at IS NULL", "agent_tokens_authority_since", _AGENT_TOKENS_SINCE),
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
    op.execute(_MINTED_BY_A_DELETED_AGENT)
    op.create_check_constraint(
        op.f("ck_capability_tokens_minter_id_implies_agent"),
        "capability_tokens",
        "minted_by_agent OR minted_by_agent_token_id IS NULL",
    )

    op.execute(_CREDENTIAL_SINCE)
    op.execute(_MEMBER_SINCE)
    op.execute(_USABLE)
    op.execute(_BORN_USABLE)
    op.execute(
        "CREATE TRIGGER trg_capability_tokens_born_usable BEFORE INSERT ON capability_tokens "
        "FOR EACH ROW EXECUTE FUNCTION capability_tokens_born_usable()"
    )
    op.execute(_KEEP_IDENTITY)
    op.execute(
        "CREATE TRIGGER trg_capability_tokens_keep_identity BEFORE UPDATE ON capability_tokens "
        "FOR EACH ROW EXECUTE FUNCTION capability_tokens_keep_identity()"
    )
    op.execute(_AUTH_AGENT)
    op.execute(f"DROP FUNCTION {_AUTH_CAP_SIG}")
    op.execute(_AUTH_CAP)
    for sig in (
        _AUTH_CAP_SIG,
        "public.capability_usable(public.capability_tokens)",
        "public.agent_token_authority_since(uuid)",
        "public.member_authority_since(uuid, uuid)",
        "public.capability_tokens_born_usable()",
        "public.capability_tokens_keep_identity()",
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
    op.execute("DROP TRIGGER trg_capability_tokens_keep_identity ON capability_tokens")
    op.execute("DROP FUNCTION public.capability_tokens_keep_identity()")
    op.execute("DROP TRIGGER trg_capability_tokens_born_usable ON capability_tokens")
    op.execute("DROP FUNCTION public.capability_tokens_born_usable()")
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
