"""The eleventh correction of tasks b871a510 and f17b0650, measured.

What a round's authors and a task's spend are read from holds against every
session, whatever settings it armed (docs/adr/0102, docs/adr/0104):

- ``tasks.work_round`` moves by one, and only in the write that reopens the
  task as ``services.tasks.reopens`` defines it, and every reopen moves it
  (``tasks_round_only_on_reopen``);
- a lease does not go with the delete of a user or of a state: those keys are
  SET NULL, and ``task_leases_only_forward`` lets a key change only to
  nothing;
- ``task_verifications`` is inserted and read, never deleted; the
  application updates only the columns of a reopen, which is written once
  and dated by the database (``task_verifications_reopened_once``).
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from test_round10_corrections import (  # type: ignore[import-not-found]
    PERMISSION_DENIED,
    _held,
    _refused,
    _sqlstate,
)
from test_task_close_check import (  # type: ignore[import-not-found]
    AGENT,
    PERSON,
    _close,
    _embedder,
    _in_station_checked_by,
    _Org,
    _org,
)

from mycelium_core.models.task import Task
from mycelium_core.models.verification import Verification
from mycelium_core.services import escalations as escalations_svc

__all__ = ["_embedder"]

WHO = pytest.mark.parametrize("who", [PERSON, AGENT], ids=["person", "model"])


@pytest.fixture
def owner() -> Iterator[sa.Engine]:
    engine = sa.create_engine(os.environ["MYCELIUM_DATABASE_URL_SYNC"], future=True)
    try:
        yield engine
    finally:
        engine.dispose()


async def _round(o: _Org, task_id: uuid.UUID) -> int:
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        return int(
            (await s.execute(select(Task.work_round).where(Task.id == task_id))).scalar_one()
        )


# ----- a round moves only with a reopen ---------------------------------------


@WHO
@pytest.mark.parametrize(
    ("move", "write"),
    [
        (None, "work_round = work_round + 1"),
        (None, "work_round = work_round - 1"),
        (None, "work_round = work_round + 2"),
        ("checking", "state_id = :into, work_round = work_round + 1"),
        ("closed", "state_id = :into"),
        ("closed", "state_id = :into, work_round = work_round + 2"),
    ],
    ids=["ahead", "back", "two", "with-a-move", "reopen-without", "reopen-by-two"],
)
async def test_a_round_moves_by_one_with_a_reopen_and_only_then(
    _embedder: None, who: dict[str, str], move: str | None, write: str
) -> None:
    """``into`` is ``working``, and ``move`` the state the task is in first:
    from ``checking``, entering ``working`` is no reopen; from ``closed``, it
    is one, and moves the round by exactly one."""
    o = await _org()
    task_id = await o.task()
    await o.move(PERSON, task_id, "working")
    if move is not None:
        await o.move(PERSON, task_id, move)
    sql = f"UPDATE tasks SET {write} WHERE id = :t"  # noqa: S608 - the list above
    params = {"t": task_id, "into": o.states["working"]}
    assert await _refused(o, who, sql, params) == PERMISSION_DENIED


async def test_a_reopen_by_sql_moves_the_round_by_one(_embedder: None) -> None:
    """The write a reopen is, whatever door it comes through, is admitted
    with its round moved by one; the service's reopen is that write."""
    o = await _org()
    task_id = await o.task()
    await o.move(PERSON, task_id, "working")
    await o.move(PERSON, task_id, "closed")
    before = await _round(o, task_id)
    sql = "UPDATE tasks SET state_id = :into, work_round = work_round + 1 WHERE id = :t"
    assert await _refused(o, PERSON, sql, {"t": task_id, "into": o.states["working"]}) is None
    assert await _round(o, task_id) == before + 1
    await o.move(PERSON, task_id, "closed")
    await o.move(PERSON, task_id, "working")
    assert await _round(o, task_id) == before + 2


@pytest.mark.parametrize("ending", ["dropped", "accepted"], ids=["terminal", "closes-work"])
async def test_a_reopen_is_out_of_either_kind_of_end(_embedder: None, ending: str) -> None:
    """``reopens`` reads both ends of the work: a terminal state that closes
    nothing (``dropped``) and a state that closes the work without being
    terminal (``accepted``, added here). Out of either, into ``working``, the
    round moves by one; without the move of the round, the write is refused."""
    from mycelium_core.models.workflow import WorkflowState

    o = await _org()
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        wf = (
            await s.execute(
                select(WorkflowState.workflow_id).where(WorkflowState.id == o.states["working"])
            )
        ).scalar_one()
        accepted = WorkflowState(
            org_id=o.org, workflow_id=wf, name="accepted", ord=9, closes_work=True
        )
        s.add(accepted)
        await s.flush()
        o.states["accepted"] = accepted.id
    task_id = await o.task()
    await o.move(PERSON, task_id, "working")
    into = {"t": task_id, "into": o.states[ending]}
    assert (
        await _refused(o, PERSON, "UPDATE tasks SET state_id = :into WHERE id = :t", into) is None
    )
    before = await _round(o, task_id)
    back = {"t": task_id, "into": o.states["working"]}
    reopen = "UPDATE tasks SET state_id = :into{bump} WHERE id = :t"
    assert await _refused(o, PERSON, reopen.format(bump=""), back) == PERMISSION_DENIED
    assert (
        await _refused(o, PERSON, reopen.format(bump=", work_round = work_round + 1"), back) is None
    )
    assert await _round(o, task_id) == before + 1


async def test_from_one_end_to_another_is_no_reopen(_embedder: None) -> None:
    """Out of a state that ends the work into another that ends it is no
    reopen: the round stays."""
    o = await _org()
    task_id = await o.task()
    await o.move(PERSON, task_id, "working")
    await o.move(PERSON, task_id, "closed")
    before = await _round(o, task_id)
    sql = "UPDATE tasks SET state_id = :into WHERE id = :t"
    assert await _refused(o, PERSON, sql, {"t": task_id, "into": o.states["dropped"]}) is None
    assert await _round(o, task_id) == before


async def test_the_round_holds_for_the_owner_too(_embedder: None, owner: sa.Engine) -> None:
    o = await _org()
    task_id = await o.task()
    with pytest.raises(DBAPIError) as refused, owner.begin() as c:
        c.execute(text("UPDATE tasks SET work_round = 7 WHERE id = :t"), {"t": task_id})
    assert _sqlstate(refused.value) == PERMISSION_DENIED


# ----- a lease outlives its user and its state ----------------------------------


async def test_the_keys_of_a_lease_are_emptied_not_followed(owner: sa.Engine) -> None:
    with owner.connect() as c:
        rules = dict(
            c.execute(
                text(
                    "SELECT a.attname, c.confdeltype FROM pg_constraint c"
                    " JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = c.conkey[1]"
                    " WHERE c.conrelid = 'task_leases'::regclass AND c.contype = 'f'"
                )
            ).all()
        )
    # n: SET NULL; c: CASCADE, kept for the task and the workspace only.
    assert rules == {
        "org_id": "c",
        "task_id": "c",
        "holder_user_id": "n",
        "holder_identity_id": "n",
        "holder_worker_id": "n",
        "state_id": "n",
    }


@pytest.mark.parametrize(
    ("column", "value"),
    [("state_id", "NULL"), ("holder_user_id", "NULL")],
    ids=["state", "user"],
)
async def test_a_lease_whose_state_or_user_is_gone_is_still_spend(
    _embedder: None, owner: sa.Engine, column: str, value: str
) -> None:
    """The foreign key's action, as the delete of a state or of a user writes
    it: the lease stays, and the task's spend with it."""
    o = await _org()
    task_id, lease_id = await _held(o)
    with owner.begin() as c:
        c.execute(text("UPDATE task_leases SET cost_tokens = 70 WHERE id = :l"), {"l": lease_id})
        c.execute(
            text(f"UPDATE task_leases SET {column} = {value} WHERE id = :l"),  # noqa: S608
            {"l": lease_id},
        )
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        assert (await escalations_svc.spent(s, task_id=task_id)).tokens == 70


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE task_leases SET state_id = :state WHERE id = :l",
        "UPDATE task_leases SET holder_user_id = :user WHERE id = :l",
        "UPDATE task_leases SET holder_identity_id = gen_random_uuid() WHERE id = :l",
        "UPDATE task_leases SET work_round = work_round + 1 WHERE id = :l",
        "UPDATE task_leases SET in_station = NOT in_station WHERE id = :l",
    ],
    ids=["state", "user", "principal", "round", "station"],
)
async def test_a_lease_s_keys_change_only_to_nothing(
    _embedder: None, owner: sa.Engine, sql: str
) -> None:
    o = await _org()
    _, lease_id = await _held(o)
    params: dict[str, Any] = {"l": lease_id, "state": o.states["queued"], "user": uuid.uuid4()}
    with owner.connect() as c:
        params["user"] = c.execute(
            text("SELECT id FROM users WHERE id <> :u LIMIT 1"), {"u": o.user}
        ).scalar_one()
    with pytest.raises(DBAPIError) as refused, owner.begin() as c:
        c.execute(text(sql), params)
    assert _sqlstate(refused.value) == PERMISSION_DENIED


# ----- the record of the checks -------------------------------------------------


@pytest.mark.parametrize(
    ("table", "written"),
    [
        (
            "task_verifications",
            {"reopened_at", "reopened_by_identity_id", "reopen_cause"},
        ),
        (
            "task_leases",
            {
                "expires_at",
                "renewed_at",
                "released_at",
                "release_reason",
                "cost_tokens",
                "cost_credits",
                "version",
                "updated_at",
                # Migration 0098: a renewal rewrites the grant it was given
                # (``_extend``), and the holder's write stamps ``touched_at``
                # (``task_write_lease_lost``, as the caller).
                "ttl_seconds",
                "budget_spent_before",
                "touched_at",
            },
        ),
    ],
)
async def test_the_application_updates_only_what_the_code_writes(
    owner: sa.Engine, table: str, written: set[str]
) -> None:
    """The privileges, read from the catalogue: no DELETE, and UPDATE of the
    columns the code writes (measured in migration 0063) and of no other."""
    with owner.connect() as c:
        granted = set(
            c.execute(
                text(
                    "SELECT a.attname FROM pg_attribute a WHERE a.attrelid = to_regclass(:t)"
                    " AND a.attnum > 0 AND NOT a.attisdropped"
                    " AND has_column_privilege('mycelium_app', to_regclass(:t), a.attname,"
                    " 'UPDATE')"
                ),
                {"t": table},
            ).scalars()
        )
        deletes = c.execute(
            text("SELECT has_table_privilege('mycelium_app', to_regclass(:t), 'DELETE')"),
            {"t": table},
        ).scalar_one()
    assert (granted, deletes) == (written, False)


async def _checked_and_reopened(o: _Org) -> tuple[uuid.UUID, uuid.UUID]:
    """A task a checker closed and a person reopened: the check's record, with
    its reopen."""
    task_id = await o.task()
    checker = await _in_station_checked_by(o, task_id)
    await _close(o, task_id, "closed", checker)
    await o.move(PERSON, task_id, "working")
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        vid = (
            await s.execute(
                select(Verification.id).where(
                    Verification.task_id == task_id, Verification.reopened_at.is_not(None)
                )
            )
        ).scalar_one()
    return task_id, vid


@WHO
@pytest.mark.parametrize(
    "sql",
    [
        "DELETE FROM task_verifications WHERE id = :v",
        "UPDATE task_verifications SET outcome = 'todo' WHERE id = :v",
        "UPDATE task_verifications SET work_round = work_round + 1 WHERE id = :v",
        "UPDATE task_verifications SET reopened_at = NULL, reopen_cause = NULL,"
        " reopened_by_identity_id = NULL WHERE id = :v",
        "UPDATE task_verifications SET reopened_at = reopened_at - interval '1 day' WHERE id = :v",
        "UPDATE task_verifications SET reopen_cause = 'reconfiguration' WHERE id = :v",
    ],
    ids=["delete", "outcome", "round", "undo", "redate", "recause"],
)
async def test_a_check_is_recorded_as_it_was(
    _embedder: None, who: dict[str, str], sql: str
) -> None:
    o = await _org()
    _, vid = await _checked_and_reopened(o)
    assert await _refused(o, who, sql, {"v": vid}) == PERMISSION_DENIED


async def test_a_reopen_is_dated_by_the_database(_embedder: None) -> None:
    o = await _org()
    task_id = await o.task()
    checker = await _in_station_checked_by(o, task_id)
    await _close(o, task_id, "closed", checker)
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        await s.execute(
            text(
                "UPDATE task_verifications SET reopened_at = '2000-01-01', reopen_cause = 'reopen'"
                " WHERE task_id = :t"
            ),
            {"t": task_id},
        )
        recent = (
            await s.execute(
                text(
                    "SELECT reopened_at > now() - interval '1 hour' FROM task_verifications"
                    " WHERE task_id = :t"
                ),
                {"t": task_id},
            )
        ).scalar_one()
    assert recent is True


async def test_the_check_holds_for_the_owner_too(_embedder: None, owner: sa.Engine) -> None:
    o = await _org()
    _, vid = await _checked_and_reopened(o)
    with pytest.raises(DBAPIError) as refused, owner.begin() as c:
        c.execute(text("UPDATE task_verifications SET outcome = 'todo' WHERE id = :v"), {"v": vid})
    assert _sqlstate(refused.value) == PERMISSION_DENIED
