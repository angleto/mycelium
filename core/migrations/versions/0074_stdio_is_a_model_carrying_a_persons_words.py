"""The stdio MCP transport is a person's words carried out by a model, and
the database computes a caller's class in one place (task 6568cd4d,
docs/adr/0066, amendment of 2026-12-08).

``human_stdio``
    The actor kind the stdio transport arms. It opened its sessions as
    ``human_api`` with no subject, which is a person, although every call
    made through it is chosen by the model client that holds the person's
    session token. The kind is added to the two CHECK constraints that keep
    the set closed (``activity_log``, ``entity_revision``).

``caller_class()``
    The class of the caller this session armed, as
    ``services.caller.classify`` computes it: ``person``, ``mediated``,
    ``system``, ``agent``; NULL for a session that armed no kind, which is
    not a request (a migration, a maintenance connection). Three bodies
    computed it on their own, ``caller_is_model()`` and the two recorders of
    ``task_moves`` (migrations 0062 and 0063); each now asks it, so a kind
    added later is classified in one place in SQL, and a test compares that
    place with ``classify`` on every kind the CHECK admits. A recorder files
    a session with no kind as the system, as before.

Downgrade: once a stdio session has written, narrowing the actor kinds
fails on the CHECK, which is the honest outcome; history is not rewritten
to make it fit (as migration 0045).
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0074"
down_revision: str | None = "0068"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_ACTOR_KINDS_BEFORE = (
    "human_direct",
    "human_api",
    "human_telegram",
    "agent_run",
    "mcp_token",
    "system",
    "issuer_api_key",
    "payment_connector",
    "ingest_connector",
)
_ACTOR_KINDS_AFTER = (*_ACTOR_KINDS_BEFORE, "human_stdio")


def _kinds_sql(kinds: Sequence[str]) -> str:
    return ", ".join(f"'{k}'" for k in kinds)


def _set_actor_kinds(kinds: Sequence[str]) -> None:
    op.execute("ALTER TABLE activity_log DROP CONSTRAINT ck_activity_log_actor_kind")
    op.execute(
        "ALTER TABLE activity_log ADD CONSTRAINT ck_activity_log_actor_kind "
        f"CHECK (actor_kind IN ({_kinds_sql(kinds)}))"
    )
    op.execute(
        "ALTER TABLE entity_revision "
        "DROP CONSTRAINT ck_entity_revision_ck_entity_revision_actor_kind"
    )
    op.execute(
        "ALTER TABLE entity_revision ADD CONSTRAINT "
        "ck_entity_revision_ck_entity_revision_actor_kind "
        f"CHECK ((actor_kind)::text IN ({_kinds_sql(kinds)}))"
    )


_CALLER_CLASS = """
CREATE FUNCTION caller_class() RETURNS text
LANGUAGE sql STABLE SET search_path = public, pg_temp AS $fn$
    SELECT CASE
        WHEN k = '' THEN NULL
        WHEN k = 'human_api' AND s = '' THEN 'person'
        WHEN k IN ('human_telegram', 'human_stdio') THEN 'mediated'
        WHEN k IN ('system', 'human_direct') AND s = '' THEN 'system'
        ELSE 'agent'
    END
      FROM (SELECT coalesce(current_setting('app.current_actor_kind', true), '') AS k,
                   coalesce(current_setting('app.current_actor_subject', true), '') AS s) AS c
$fn$
"""

_CALLER_IS_MODEL = """
CREATE OR REPLACE FUNCTION caller_is_model() RETURNS boolean
LANGUAGE sql STABLE SET search_path = public, pg_temp AS $fn$
    SELECT coalesce(caller_class() IN ('agent', 'mediated'), false)
$fn$
"""

_CALLER_IS_MODEL_BEFORE = """
CREATE OR REPLACE FUNCTION caller_is_model() RETURNS boolean
LANGUAGE sql STABLE SET search_path = public, pg_temp AS $fn$
    SELECT k <> ''
       AND NOT (s = '' AND k IN ('human_api', 'system', 'human_direct'))
      FROM (SELECT coalesce(current_setting('app.current_actor_kind', true), '') AS k,
                   coalesce(current_setting('app.current_actor_subject', true), '') AS s) AS c
$fn$
"""

# The bodies of migration 0063, with the class read from ``caller_class()``.
_RECORD_MOVE_TEMPLATE = """
CREATE OR REPLACE FUNCTION tasks_record_move() RETURNS trigger
LANGUAGE plpgsql SET search_path = public, pg_temp AS $fn$
DECLARE
    {declare}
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
    cls := {cls};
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

_RECORD_TAKE_TEMPLATE = """
CREATE OR REPLACE FUNCTION task_leases_record_take() RETURNS trigger
LANGUAGE plpgsql SET search_path = public, pg_temp AS $fn$
{declare_block}
BEGIN
    INSERT INTO task_moves (id, org_id, task_id, work_round, from_state_id, into_state_id,
                            from_station, mover_class, worker_id, principal_identity_id,
                            principal_named, moved_at, kind)
    VALUES (gen_random_uuid(), NEW.org_id, NEW.task_id, NEW.work_round, NEW.state_id,
            NEW.state_id, NEW.in_station,
            {cls},
            NEW.holder_worker_id,
            CASE WHEN NEW.holder_token_id IS NOT NULL THEN NEW.holder_identity_id END,
            true, now(), 'take');
    RETURN NULL;
END
$fn$
"""

_CLS_NOW = "coalesce(caller_class(), 'system')"

_KS_DECLARE = (
    "k text := coalesce(current_setting('app.current_actor_kind', true), '');\n"
    "    s text := coalesce(current_setting('app.current_actor_subject', true), '');"
)
_CLS_BEFORE = """CASE
        WHEN k = '' THEN 'system'
        WHEN k = 'human_api' AND s = '' THEN 'person'
        WHEN k = 'human_telegram' THEN 'mediated'
        WHEN k IN ('system', 'human_direct') AND s = '' THEN 'system'
        ELSE 'agent'
    END"""


def upgrade() -> None:
    _set_actor_kinds(_ACTOR_KINDS_AFTER)
    op.execute(_CALLER_CLASS)
    # Called from trigger bodies, which run as the session's role: the
    # production posture revokes the default PUBLIC execute
    # (deploy/local/harden_function_acls.sql), so the grant is explicit.
    op.execute("GRANT EXECUTE ON FUNCTION caller_class() TO mycelium_app")
    op.execute(_CALLER_IS_MODEL)
    op.execute(_RECORD_MOVE_TEMPLATE.format(declare="", cls=_CLS_NOW))
    op.execute(_RECORD_TAKE_TEMPLATE.format(declare_block="", cls=_CLS_NOW))


def downgrade() -> None:
    op.execute(
        _RECORD_TAKE_TEMPLATE.format(
            declare_block="DECLARE\n    " + _KS_DECLARE, cls=_CLS_BEFORE.replace("\n", "\n        ")
        )
    )
    op.execute(_RECORD_MOVE_TEMPLATE.format(declare=_KS_DECLARE, cls=_CLS_BEFORE))
    op.execute(_CALLER_IS_MODEL_BEFORE)
    op.execute("DROP FUNCTION caller_class()")
    _set_actor_kinds(_ACTOR_KINDS_BEFORE)
