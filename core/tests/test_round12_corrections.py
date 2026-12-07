"""The twelfth correction of task f17b0650, measured: a row of evidence is
born open and dated by the database, whoever writes it.

The application's role inserts only the columns the code names (measured,
``INSERT_COLUMNS_WRITTEN`` in migration 0063), and a trigger before each
insert dates the row by the database and empties what only a later act
writes: an escalation's resolution, a check's reopen, a decision's
revocation, a lease's renewal and costs, and fixes a lease's round and
station flag from the task and the state (docs/adr/0104).
"""

from __future__ import annotations

import importlib.util
import os
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy import text
from test_round10_corrections import (  # type: ignore[import-not-found]
    PERMISSION_DENIED,
    _refused,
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

__all__ = ["_embedder"]

WHO = pytest.mark.parametrize("who", [PERSON, AGENT], ids=["person", "model"])


def _migration() -> Any:
    path = (
        Path(__file__).resolve().parents[1]
        / "migrations"
        / "versions"
        / "0063_moves_recorded_by_the_database.py"
    )
    spec = importlib.util.spec_from_file_location("m0063", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def owner() -> Iterator[sa.Engine]:
    engine = sa.create_engine(os.environ["MYCELIUM_DATABASE_URL_SYNC"], future=True)
    try:
        yield engine
    finally:
        engine.dispose()


def _one(engine: sa.Engine, sql: str, params: dict[str, Any]) -> Any:
    with engine.connect() as c:
        return c.execute(text(sql), params).one()


# ----- what the application may name in an insert ------------------------------


async def test_the_application_inserts_only_what_the_code_writes(owner: sa.Engine) -> None:
    written = _migration().INSERT_COLUMNS_WRITTEN
    with owner.connect() as c:
        for table, columns in written.items():
            granted = set(
                c.execute(
                    text(
                        "SELECT a.attname FROM pg_attribute a WHERE a.attrelid = to_regclass(:t)"
                        " AND a.attnum > 0 AND NOT a.attisdropped"
                        " AND has_column_privilege('mycelium_app', to_regclass(:t), a.attname,"
                        " 'INSERT')"
                    ),
                    {"t": table},
                ).scalars()
            )
            assert granted == set(columns), table


@WHO
@pytest.mark.parametrize(
    "sql",
    [
        "INSERT INTO task_escalations (id, org_id, task_id, reason, detail, work_round,"
        " resolved_at, resolution) VALUES (gen_random_uuid(), :o, :t, 'spec', '{}', 0,"
        " '2100-01-01', 'ok')",
        "INSERT INTO task_escalations (id, org_id, task_id, reason, detail, work_round,"
        " raised_at) VALUES (gen_random_uuid(), :o, :t, 'spec', '{}', 0, '2100-01-01')",
        "INSERT INTO person_decisions (id, org_id, kind, reason, created_at)"
        " VALUES (gen_random_uuid(), :o, 'wontfix', 'x', '2100-01-01')",
        "INSERT INTO task_verifications (id, org_id, task_id, work_round, outcome,"
        " checker_class, recorded_at) VALUES (gen_random_uuid(), :o, :t, 0, 'todo', 'model',"
        " '2100-01-01')",
    ],
    ids=["resolved", "raised-at", "decided-at", "recorded-at"],
)
async def test_a_date_or_a_closure_is_not_the_caller_s_to_name(
    _embedder: None, who: dict[str, str], sql: str
) -> None:
    o = await _org()
    task_id = await o.task()
    assert await _refused(o, who, sql, {"o": o.org, "t": task_id}) == PERMISSION_DENIED


# ----- what a row is when it is born, whatever the insert names ---------------


async def _verification_born(o: _Org, task_id: uuid.UUID) -> tuple[Any, ...]:
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        await s.execute(
            text(
                "INSERT INTO task_verifications (id, org_id, task_id, work_round, outcome,"
                " checker_class, reopened_at, reopen_cause) VALUES (gen_random_uuid(), :o, :t,"
                " 0, 'todo', 'model', '2100-01-01', 'reopen')"
            ),
            {"o": o.org, "t": task_id},
        )
        return tuple(
            (
                await s.execute(
                    text(
                        "SELECT reopened_at IS NULL, reopen_cause IS NULL,"
                        " recorded_at <= now() FROM task_verifications WHERE task_id = :t"
                    ),
                    {"t": task_id},
                )
            ).one()
        )


async def test_a_check_is_born_not_reopened(_embedder: None) -> None:
    o = await _org()
    assert await _verification_born(o, await o.task()) == (True, True, True)


async def test_a_lease_is_born_now_in_the_task_s_round_and_its_state_s_flag(
    _embedder: None,
) -> None:
    """The application names the round and the station flag of a lease (the
    code reads them in the insert); the database reads them itself."""
    o = await _org()
    task_id = await o.task()
    await o.move(PERSON, task_id, "working")
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        await s.execute(
            text(
                "INSERT INTO task_leases (id, org_id, task_id, holder_user_id, state_id,"
                " acquired_at, expires_at, renewed_at, work_round, in_station, cost_tokens)"
                " VALUES (gen_random_uuid(), :o, :t, :u, :s, now() - interval '1 day',"
                " now() + interval '1 hour', now(), 9, true, 5)"
            ),
            {"o": o.org, "t": task_id, "u": o.user, "s": o.states["working"]},
        )
        row = (
            await s.execute(
                text(
                    "SELECT acquired_at = now(), renewed_at IS NULL, work_round, in_station,"
                    " cost_tokens IS NULL FROM task_leases WHERE task_id = :t"
                ),
                {"t": task_id},
            )
        ).one()
    assert tuple(row) == (True, True, 0, False, True)


async def test_a_move_is_dated_by_the_database(_embedder: None) -> None:
    o = await _org()
    task_id = await o.task()
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        await s.execute(
            text(
                "INSERT INTO task_moves (id, org_id, task_id, work_round, from_station,"
                " mover_class, principal_named, moved_at, kind) VALUES (gen_random_uuid(), :o,"
                " :t, 0, false, 'person', true, '2100-01-01', 'move')"
            ),
            {"o": o.org, "t": task_id},
        )
        future = (
            await s.execute(
                text("SELECT bool_or(moved_at > now()) FROM task_moves WHERE task_id = :t"),
                {"t": task_id},
            )
        ).scalar_one()
    assert future is False


@pytest.mark.parametrize(
    "table", ["task_escalations", "person_decisions", "task_verifications", "task_moves"]
)
async def test_the_owner_s_insert_is_born_open_too(
    _embedder: None, owner: sa.Engine, table: str
) -> None:
    """The trigger binds every session: an escalation inserted resolved, a
    decision inserted revoked, a check inserted reopened and a move dated
    ahead, by the owner, are open and dated now."""
    o = await _org()
    task_id = await o.task()
    sql = {
        "task_escalations": (
            "INSERT INTO task_escalations (id, org_id, task_id, reason, detail, work_round,"
            " raised_at, resolved_at, resolution) VALUES (gen_random_uuid(), :o, :t, 'spec',"
            " '{}', 0, '2100-01-01', '2100-01-01', 'ok')"
            " RETURNING raised_at <= now(), resolved_at IS NULL AND resolution IS NULL"
        ),
        "person_decisions": (
            "INSERT INTO person_decisions (id, org_id, decided_by_identity_id, kind, reason,"
            " created_at, revoked_at) SELECT gen_random_uuid(), :o, i.id, 'wontfix', 'x',"
            " '2100-01-01', '2100-01-01' FROM identities i WHERE i.org_id = :o"
            " AND i.user_id = :u AND i.kind = 'user'"
            " RETURNING created_at <= now(), revoked_at IS NULL"
        ),
        "task_verifications": (
            "INSERT INTO task_verifications (id, org_id, task_id, work_round, outcome,"
            " checker_class, recorded_at, reopened_at, reopen_cause) VALUES (gen_random_uuid(),"
            " :o, :t, 0, 'todo', 'model', '2100-01-01', '2100-01-01', 'reopen')"
            " RETURNING recorded_at <= now(), reopened_at IS NULL AND reopen_cause IS NULL"
        ),
        "task_moves": (
            "INSERT INTO task_moves (id, org_id, task_id, work_round, from_station, mover_class,"
            " principal_named, moved_at, kind) VALUES (gen_random_uuid(), :o, :t, 0, false,"
            " 'person', true, '2100-01-01', 'move') RETURNING moved_at <= now(), true"
        ),
    }[table]
    with owner.begin() as c:
        # The owner, armed as the person, as the trigger on a decider asks.
        c.execute(
            text(
                "SELECT set_config('app.current_actor_kind', 'human_api', true),"
                " set_config('app.current_actor_subject', '', true),"
                " set_config('app.current_user', :u, true),"
                " set_config('app.current_org', :o, true)"
            ),
            {"u": str(o.user), "o": str(o.org)},
        )
        got = tuple(c.execute(text(sql), {"o": o.org, "t": task_id, "u": o.user}).one())
    assert got == (True, True)


async def test_a_check_the_code_writes_is_born_as_the_code_writes_it(_embedder: None) -> None:
    """Control: a check recorded through the close is unchanged by its birth."""
    o = await _org()
    task_id = await o.task()
    checker = await _in_station_checked_by(o, task_id)
    await _close(o, task_id, "closed", checker)
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        rows = (
            await s.execute(
                text(
                    "SELECT outcome, reopened_at IS NULL FROM task_verifications WHERE task_id = :t"
                ),
                {"t": task_id},
            )
        ).all()
    assert [tuple(r) for r in rows] == [("done", True)]
