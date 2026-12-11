"""The record of a move names the worker of the call that made it, read from
the one setting every write of that call is stamped with (task 06283377,
docs/adr/0115).

``tasks_record_move()``
    Read its worker from ``app.move_worker``, a second setting the service
    filled by hand on each path that moves a task (``task_leases.arm_move``).
    Every write of the same call is stamped from ``app.current_worker``
    (migration 0079), which ``agent_workers.declare`` sets once per
    transaction and refuses to change. Two sources for one fact disagreed:
    ``tasks.realign_state``, which a change of project runs, armed the move
    with no worker while the revisions of the same PATCH named the
    extension's worker (second verification of task 06283377). The trigger
    now reads ``app.current_worker``, so no path can arm a worker the call
    did not declare, nor forget the one it did.

    Unchanged: the worker, the principal and the handoff are read only for
    the write ``arm_move`` armed (``app.move_task``), which spends the
    arming. A write the service did not arm is still recorded with no worker
    and a principal nobody named, which leaves its round to a person: that a
    session declared a worker does not say the service knew who was moving
    this task. ``app.move_worker`` is no longer read nor written.

Downgrade: the body of migration 0074, which reads ``app.move_worker``; the
service no longer sets it, so after a downgrade every move is recorded with
no worker until the service is downgraded too.

Revision ID: 0084
Revises: 0083
Create Date: 2026-12-11
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0084"
down_revision: str | None = "0083"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_RECORD_MOVE_TEMPLATE = """
CREATE OR REPLACE FUNCTION tasks_record_move() RETURNS trigger
LANGUAGE plpgsql SET search_path = public, pg_temp AS $fn$
DECLARE
    armed boolean := coalesce(current_setting('app.move_task', true), '') = NEW.id::text;
    w text := '';
    p text := '';
    h boolean := false;
    cls text;
BEGIN
    IF armed THEN
        w := coalesce(current_setting('{worker_setting}', true), '');
        p := coalesce(current_setting('app.move_principal', true), '');
        h := coalesce(current_setting('app.move_handed_over', true), '') = 'true' AND w <> '';
        PERFORM set_config('app.move_task', '', true),{clear_worker}
                set_config('app.move_principal', '', true),
                set_config('app.move_handed_over', '', true);
    END IF;
    cls := coalesce(caller_class(), 'system');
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


def upgrade() -> None:
    # The call's worker is not spent with the move: it stamps every other
    # write of the transaction, so only the move's own settings are cleared.
    op.execute(_RECORD_MOVE_TEMPLATE.format(worker_setting="app.current_worker", clear_worker=""))


def downgrade() -> None:
    op.execute(
        _RECORD_MOVE_TEMPLATE.format(
            worker_setting="app.move_worker",
            clear_worker="\n                set_config('app.move_worker', '', true),",
        )
    )
