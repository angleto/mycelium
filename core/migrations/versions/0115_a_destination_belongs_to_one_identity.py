"""A notification destination belongs to one identity, and is read when sent
(task fcdd05c4, docs/adr/0105).

``push_endpoint_owners``
    Whose a browser push endpoint is, across every workspace: the endpoint is
    the key, so it has one owner. Row-level security shows a person their own
    rows only (keyed on ``app.current_user``, and like ``telegram_links`` not
    FORCEd, so a definer running as the owner sees every row); the
    application inserts, reads and deletes, never updates. Until now an
    endpoint registered in a workspace was reassigned to whoever registered
    it last, and nothing related the rows of two workspaces.

``push_subscriptions``
    ``endpoint_key``, new: the endpoint in its one spelling
    (``push_endpoints.canonical_endpoint``, held to it by
    ``ck_push_subscriptions_endpoint_key_canonical``). It is whose device a
    row is: the workspace's unique key and a foreign key from
    (endpoint_key, user) to the endpoint's owner, so a second person's
    subscription to the same device, in any spelling, is refused in any
    workspace, by the database, whatever the session can see. ``endpoint``
    stays the URL the browser handed out, byte for byte, and is what is
    sent: a push service may compare its own URLs exactly, so the spelling
    that identifies a device is never the one that reaches it. ``endpoint``
    must be https. The application may update only the keys (``p256dh``,
    ``auth``, ``updated_at``), never whose the row is or where it points.
    A trigger deletes the endpoint's owner row with its last subscription,
    whoever deletes it (the worker pruning a dead endpoint included).

    The rows already stored are brought to the rules before the constraints
    are added, in this order; ``endpoint`` is never rewritten:

    1. Every row gets its key. A row whose endpoint has none is deleted: not
       https (the verification of 2026-12-06 stored
       ``http://169.254.169.254/...``), credentials, a port other than 443,
       a fragment with content, a dot or empty path segment, a host of no
       known push service, a path or query other than the shape its push
       service hands out. None of these could be delivered: the send refuses
       them. This is a loss for a person whose browser uses a push service
       this code does not know: their device stops being notified until the
       service's shape is added. The migration reports how many rows it
       deleted (an INFO line in the deploy's output); count them by host before
       deploying.
    2. Where two rows of one workspace have one key (two spellings of one
       device), the earliest registered row is kept, by ``created_at`` then
       ``id``, and the later ones are deleted, whoever they belong to. The
       person whose row goes is not notified; their browser registers again
       on the next visit to the web app, and gets 409 if the device is
       someone else's.
    3. Each key's owner is its earliest registrant across every workspace,
       and the rows of everyone else with that key are deleted.

``notification_prefs``
    ``target`` is dropped. It was a copy of the destination taken when the
    preference was written, and it outlived the identity it was copied from:
    after an unlink or a relink the copy kept the old chat in every workspace
    whose preference nobody rewrote. The destination is now read at send
    time (``services.notifications.proved_destination``). The application may
    update only ``enabled``, ``version`` and ``updated_at``: a preference
    never changes person, workspace or channel. ``provision_organization``
    seeds the owner's e-mail preference without it.

``telegram_chat_of_member(user)``
    The chat a person linked, for a member of the session's workspace, NULL
    otherwise. The link row is visible to its own person only, and the
    sender is the worker; SECURITY DEFINER reads it on the worker's behalf,
    still bound to the workspace's memberships (FORCE RLS binds the owner in a
    definer called by the application).

Downgrade restores the column, filled from the same proved sources (what
0040 left there), the old function and grants, and drops the owner table.

Revision ID: 0115
Revises: 0114
Create Date: 2026-12-07
"""

from __future__ import annotations

import logging
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID as PG_UUID

from mycelium_core.migration_rls import create_owner_session_policy
from mycelium_core.push_endpoints import (
    CANONICAL_ENDPOINT_CHECK,
    EndpointRefused,
    canonical_endpoint,
)

revision: str = "0115"
down_revision: str | None = "0114"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_O = "push_endpoint_owners"
_USER_PRED = "user_id = (NULLIF(current_setting('app.current_user', true), ''))::uuid"


_log = logging.getLogger("alembic.runtime.migration")


def key_endpoints(conn: sa.Connection) -> None:
    """Steps 1 and 2 of the docstring: every row's key, the earliest row
    kept where two rows of a workspace share one. Exported, like the
    statements below, so a test runs it on planted rows. The table is small
    (one row per browser per workspace), read once."""
    rows = conn.execute(
        sa.text("SELECT id, org_id, endpoint FROM push_subscriptions ORDER BY created_at, id")
    ).all()
    kept: set[tuple[object, str]] = set()
    doomed: list[object] = []
    keyless = 0
    keys: list[dict[str, object]] = []
    for row_id, org_id, endpoint in rows:
        try:
            canonical = canonical_endpoint(endpoint)
        except EndpointRefused:
            doomed.append(row_id)
            keyless += 1
            continue
        if (org_id, canonical) in kept:
            doomed.append(row_id)
            continue
        kept.add((org_id, canonical))
        keys.append({"id": row_id, "key": canonical})
    if doomed:
        conn.execute(
            sa.text("DELETE FROM push_subscriptions WHERE id = ANY(:ids)"), {"ids": doomed}
        )
    # Counted in the deploy's output, since a deleted row is a device that
    # stops being notified (the docstring's step 1 says which). On the alembic
    # logger, which alembic.ini prints at INFO: a RAISE NOTICE was tried and
    # reaches psycopg's logger, which nothing prints, nor the server log
    # (log_min_messages defaults to WARNING).
    _log.info(
        "0115: deleted %d push subscription(s) with no key (no known push service,"
        " or not its shape) and %d second spelling(s) of a device",
        keyless,
        len(doomed) - keyless,
    )
    if keys:
        conn.execute(
            sa.text("UPDATE push_subscriptions SET endpoint_key = :key WHERE id = :id"), keys
        )


# Exported so a test runs the exact statements on planted rows, after
# :func:`key_endpoints`. The owner table's ``endpoint`` column holds the key.
BACKFILL_OWNERS = f"""
INSERT INTO {_O} (endpoint, user_id, created_at)
SELECT DISTINCT ON (endpoint_key) endpoint_key, user_id, created_at
  FROM push_subscriptions
 ORDER BY endpoint_key, created_at, id
ON CONFLICT (endpoint) DO NOTHING
"""
DELETE_SHARED = f"""
DELETE FROM push_subscriptions AS s
 WHERE NOT EXISTS (
   SELECT 1 FROM {_O} AS o WHERE o.endpoint = s.endpoint_key AND o.user_id = s.user_id
 )
"""
STATEMENTS = (BACKFILL_OWNERS, DELETE_SHARED)

_TELEGRAM_CHAT_OF_MEMBER = """
CREATE FUNCTION public.telegram_chat_of_member(p_user uuid) RETURNS bigint
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path TO 'public', 'pg_temp'
    AS $$
      SELECT l.chat_id
        FROM telegram_links AS l
       WHERE l.user_id = p_user
         AND EXISTS (
           SELECT 1 FROM memberships AS m
            WHERE m.user_id = p_user
              AND m.org_id = (NULLIF(current_setting('app.current_org', true), ''))::uuid
         )
    $$;
"""

# The owner row goes with the endpoint's last subscription, in the statement
# that deletes it, whoever deletes it: the person unsubscribing, the worker
# pruning a dead endpoint, a workspace or a person deleted. The owner table is
# not FORCEd, so this definer, running as the owner, sees the row whoever the
# session is (the application role stays bound by the policy, as every role
# that does not own the table is). The foreign key refuses the DELETE while
# another workspace still holds a subscription to the endpoint; then the row
# stays, it is still that person's device.
_RELEASE_OWNER = f"""
CREATE FUNCTION public.push_subscriptions_release_owner() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public', 'pg_temp'
    AS $$
    BEGIN
      BEGIN
        DELETE FROM {_O} WHERE endpoint = OLD.endpoint_key AND user_id = OLD.user_id;
      EXCEPTION WHEN foreign_key_violation THEN
        NULL;
      END;
      RETURN OLD;
    END
    $$;
"""

_PROVISION = """
CREATE OR REPLACE FUNCTION public.provision_organization(p_name text, p_user_id uuid) RETURNS uuid
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public', 'pg_temp'
    AS $$
DECLARE
  v_org uuid := gen_random_uuid();
  v_prev_org text := current_setting('app.current_org', true);
  v_prev_user text := current_setting('app.current_user', true);
BEGIN
  PERFORM set_config('app.current_org', v_org::text, true);
  PERFORM set_config('app.current_user', p_user_id::text, true);
  INSERT INTO organizations (id, name) VALUES (v_org, p_name);
  INSERT INTO memberships (org_id, user_id, role)
    VALUES (v_org, p_user_id, 'owner');
  PERFORM create_default_workflow(v_org);
  PERFORM create_default_calendar(v_org);
  -- Seed an enabled email channel so reminders and notifications reach the
  -- owner out of the box; its destination is the account address, read when
  -- a notification is sent. Idempotent; never clobbers an existing pref.
  INSERT INTO notification_prefs (org_id, user_id, channel, enabled)
  SELECT v_org, p_user_id, 'email', true
    FROM users u
   WHERE u.id = p_user_id AND u.email <> ''
  ON CONFLICT (org_id, user_id, channel) DO NOTHING;
  -- Restore caller's GUCs so a nested call (e.g. signup inside an
  -- outer tenant_session) does not leave app.current_org/_user
  -- pointing at the new org for the rest of the caller's transaction.
  PERFORM set_config('app.current_org', coalesce(v_prev_org, ''), true);
  PERFORM set_config('app.current_user', coalesce(v_prev_user, ''), true);
  RETURN v_org;
END
$$;
"""

_PROVISION_WITH_TARGET = _PROVISION.replace(
    "INSERT INTO notification_prefs (org_id, user_id, channel, enabled)\n"
    "  SELECT v_org, p_user_id, 'email', true\n",
    "INSERT INTO notification_prefs (org_id, user_id, channel, enabled, target)\n"
    "  SELECT v_org, p_user_id, 'email', true, u.email\n",
)


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.create_table(
        _O,
        sa.Column("endpoint", sa.String(2048), nullable=False),
        sa.Column("user_id", PG_UUID(as_uuid=True), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.PrimaryKeyConstraint("endpoint", name=op.f(f"pk_{_O}")),
        sa.UniqueConstraint("endpoint", "user_id", name=f"uq_{_O}_endpoint_user_id"),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name=op.f(f"fk_{_O}_user_id_users"), ondelete="CASCADE"
        ),
    )
    op.create_index(op.f(f"ix_{_O}_user_id"), _O, ["user_id"])
    # Not FORCE: the owner reads it only in the release trigger below, and
    # the application role is bound by the policy regardless.
    op.execute(f"ALTER TABLE {_O} ENABLE ROW LEVEL SECURITY")
    op.execute(f"CREATE POLICY p_{_O}_self ON {_O} USING ({_USER_PRED}) WITH CHECK ({_USER_PRED})")
    create_owner_session_policy(op.get_bind(), _O)
    op.execute(f"GRANT SELECT, INSERT, DELETE ON TABLE {_O} TO mycelium_app")

    op.add_column("push_subscriptions", sa.Column("endpoint_key", sa.String(2048)))
    key_endpoints(op.get_bind())
    for statement in STATEMENTS:
        op.execute(statement)
    op.alter_column("push_subscriptions", "endpoint_key", nullable=False)
    op.drop_constraint("uq_push_subscriptions_org_endpoint", "push_subscriptions", type_="unique")
    op.create_unique_constraint(
        "uq_push_subscriptions_org_endpoint_key", "push_subscriptions", ["org_id", "endpoint_key"]
    )
    op.create_foreign_key(
        "fk_push_subscriptions_endpoint_owner",
        "push_subscriptions",
        _O,
        ["endpoint_key", "user_id"],
        ["endpoint", "user_id"],
    )
    op.create_check_constraint(
        op.f("ck_push_subscriptions_endpoint_key_canonical"),
        "push_subscriptions",
        CANONICAL_ENDPOINT_CHECK,
    )
    op.create_check_constraint(
        op.f("ck_push_subscriptions_endpoint_https"),
        "push_subscriptions",
        "endpoint ~* '^https://'",
    )
    op.execute("REVOKE UPDATE ON TABLE push_subscriptions FROM mycelium_app")
    op.execute(
        "GRANT UPDATE (p256dh, auth, updated_at) ON TABLE push_subscriptions TO mycelium_app"
    )

    op.execute(_PROVISION)
    op.drop_column("notification_prefs", "target")
    op.execute("REVOKE UPDATE ON TABLE notification_prefs FROM mycelium_app")
    op.execute(
        "GRANT UPDATE (enabled, version, updated_at) ON TABLE notification_prefs TO mycelium_app"
    )

    op.execute(_RELEASE_OWNER)
    op.execute("REVOKE ALL ON FUNCTION public.push_subscriptions_release_owner() FROM PUBLIC")
    op.execute(
        "CREATE TRIGGER trg_push_subscriptions_release_owner AFTER DELETE ON push_subscriptions "
        "FOR EACH ROW EXECUTE FUNCTION push_subscriptions_release_owner()"
    )

    op.execute(_TELEGRAM_CHAT_OF_MEMBER)
    op.execute("REVOKE ALL ON FUNCTION public.telegram_chat_of_member(uuid) FROM PUBLIC")
    op.execute("GRANT EXECUTE ON FUNCTION public.telegram_chat_of_member(uuid) TO mycelium_app")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.execute("DROP FUNCTION public.telegram_chat_of_member(uuid)")
    op.execute("DROP TRIGGER trg_push_subscriptions_release_owner ON push_subscriptions")
    op.execute("DROP FUNCTION public.push_subscriptions_release_owner()")
    op.execute("GRANT UPDATE ON TABLE notification_prefs TO mycelium_app")
    op.add_column(
        "notification_prefs",
        sa.Column("target", sa.String(320), nullable=False, server_default=""),
    )
    op.execute(
        "UPDATE notification_prefs AS p SET target = u.email FROM users AS u "
        "WHERE u.id = p.user_id AND p.channel = 'email'"
    )
    op.execute(
        "UPDATE notification_prefs AS p SET target = l.chat_id::text FROM telegram_links AS l "
        "WHERE l.user_id = p.user_id AND p.channel = 'telegram'"
    )
    op.execute(_PROVISION_WITH_TARGET)
    op.execute("GRANT UPDATE ON TABLE push_subscriptions TO mycelium_app")
    op.drop_constraint(
        op.f("ck_push_subscriptions_endpoint_https"), "push_subscriptions", type_="check"
    )
    op.drop_constraint(
        op.f("ck_push_subscriptions_endpoint_key_canonical"), "push_subscriptions", type_="check"
    )
    op.drop_constraint(
        "fk_push_subscriptions_endpoint_owner", "push_subscriptions", type_="foreignkey"
    )
    op.drop_constraint(
        "uq_push_subscriptions_org_endpoint_key", "push_subscriptions", type_="unique"
    )
    # One key per workspace implies one URL per workspace: the key is a
    # function of the URL.
    op.create_unique_constraint(
        "uq_push_subscriptions_org_endpoint", "push_subscriptions", ["org_id", "endpoint"]
    )
    op.drop_column("push_subscriptions", "endpoint_key")
    op.drop_table(_O)
