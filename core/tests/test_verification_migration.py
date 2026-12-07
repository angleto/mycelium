"""Migration 0060: the arcs out of the station, what each closing state asks
for, and the descriptions that say so, written where they are known and
nowhere else.

Run against real rows: the statements the migration executes, on a workspace
whose default workflow is the one in use (todo, in_progress, verify, done,
wontfix, duplicated) and on one where the same names live in a workflow that
is not the default.
"""

from __future__ import annotations

import importlib.util
import uuid
from pathlib import Path
from types import ModuleType

import sqlalchemy as sa
from sqlalchemy import select

from mycelium_core.config import get_settings
from mycelium_core.db import admin_session, tenant_session
from mycelium_core.models.workflow import WorkflowState, WorkflowTransition
from mycelium_core.services import workflow as wf_svc
from mycelium_core.services.auth import signup

_ROOT = Path(__file__).resolve().parents[2]

# The opening of each description as the workspace in use has it today.
_IN_USE = {
    "verify": "Il lavoro e' finito e resta da controllare che la richiesta sia stata "
    "soddisfatta. CONDIZIONE DI INGRESSO: ...",
    "done": "Non c'e' altro da fare. Si entra qui in due modi soltanto: ...",
    "wontfix": "Task non risolto o deliberatamente non eseguito, con il motivo ...",
    "duplicated": "Task che duplica un task gia' esistente, il quale va nominato ...",
}


def _migration() -> ModuleType:
    path = next((_ROOT / "core" / "migrations" / "versions").glob("0060_*.py"))
    spec = importlib.util.spec_from_file_location("m0060", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


async def _org() -> tuple[uuid.UUID, uuid.UUID]:
    async with admin_session() as s:
        r = await signup(
            s,
            email=f"{uuid.uuid4().hex[:10]}@example.test",
            password="pw-strong-123",
            org_name="V0060",
        )
    return r.org_id, r.user_id


def _states(described: bool) -> list[wf_svc.StateSpec]:
    def d(name: str) -> str | None:
        return _IN_USE[name] if described else "our own words"

    return [
        wf_svc.StateSpec(name="todo", ord=0, is_initial=True),
        wf_svc.StateSpec(name="in_progress", ord=1),
        wf_svc.StateSpec(name="verify", ord=2, checks_work=True, description=d("verify")),
        wf_svc.StateSpec(name="done", ord=3, is_terminal=True, description=d("done")),
        wf_svc.StateSpec(name="wontfix", ord=4, is_terminal=True, description=d("wontfix")),
        wf_svc.StateSpec(name="duplicated", ord=5, is_terminal=True, description=d("duplicated")),
    ]


_ARCS = [
    ("todo", "in_progress"),
    ("in_progress", "verify"),
    ("verify", "done"),
    ("verify", "todo"),
    ("todo", "wontfix"),
    ("todo", "duplicated"),
]


async def _workflow(
    org: uuid.UUID, user: uuid.UUID, *, default: bool, described: bool
) -> uuid.UUID:
    async with tenant_session(str(org), str(user)) as s:
        w = await wf_svc.create_workflow(
            s,
            org_id=org,
            actor_id=user,
            name=f"w-{uuid.uuid4().hex[:6]}",
            states=_states(described),
            transitions=_ARCS,
        )
        if default:
            await wf_svc.set_default_workflow(s, org_id=org, actor_id=user, workflow_id=w.id)
        return w.id


async def _read(
    org: uuid.UUID, user: uuid.UUID, workflow_id: uuid.UUID
) -> tuple[dict[str, WorkflowState], set[tuple[str, str]]]:
    async with tenant_session(str(org), str(user)) as s:
        states = {
            st.name: st
            for st in (
                await s.execute(
                    select(WorkflowState).where(WorkflowState.workflow_id == workflow_id)
                )
            ).scalars()
        }
        by_id = {st.id: name for name, st in states.items()}
        arcs = {
            (by_id[t.from_state_id], by_id[t.to_state_id])
            for t in (
                await s.execute(
                    select(WorkflowTransition).where(WorkflowTransition.workflow_id == workflow_id)
                )
            ).scalars()
        }
        return states, arcs


def _run(mig: ModuleType) -> None:
    engine = sa.create_engine(get_settings().database_url_sync)
    try:
        for _ in range(2):  # idempotent
            with engine.begin() as conn:
                conn.execute(sa.text(mig.ADD_ARCS))
                for stmt in mig.SET_EVIDENCE:
                    conn.execute(sa.text(stmt))
                for params in mig.describe_params():
                    conn.execute(sa.text(mig.DESCRIBE), params)
    finally:
        engine.dispose()


async def test_the_default_workflow_in_use_gains_the_arcs_the_evidence_and_the_text() -> None:
    org, user = await _org()
    in_use = await _workflow(org, user, default=True, described=True)
    elsewhere = await _workflow(org, user, default=False, described=True)
    other_org, other_user = await _org()
    own_words = await _workflow(other_org, other_user, default=True, described=False)
    mig = _migration()
    _run(mig)

    states, arcs = await _read(org, user, in_use)
    assert {("verify", "wontfix"), ("verify", "duplicated")} <= arcs
    assert states["duplicated"].close_evidence == "duplicate_of"
    assert states["wontfix"].close_evidence == "person_decision"
    assert states["done"].close_evidence == "check"
    expected = {p["name"]: p["text"] for p in mig.describe_params()}
    for name in ("verify", "done", "wontfix", "duplicated"):
        assert states[name].description == expected[name]

    # Not the default: nothing is known about it, nothing is changed.
    states, arcs = await _read(org, user, elsewhere)
    assert ("verify", "wontfix") not in arcs
    assert states["wontfix"].close_evidence == "check"
    assert states["verify"].description == _IN_USE["verify"]

    # The default, in the workspace's own words: the arcs and the evidence
    # follow the rule, the text the person wrote stays theirs.
    states, arcs = await _read(other_org, other_user, own_words)
    assert {("verify", "wontfix"), ("verify", "duplicated")} <= arcs
    assert states["wontfix"].close_evidence == "person_decision"
    assert all(states[n].description == "our own words" for n in expected)


async def test_leases_on_record_are_stamped_from_the_station_flags() -> None:
    """A lease taken before 0060 has no stamp. Read as "outside a station",
    every checker that ever held a task in ``verify`` would be its author; the
    backfill reads the flag of the lease's state instead."""
    from mycelium_core.models.task_lease import TaskLease
    from mycelium_core.services import tasks as tasks_svc

    org, user = await _org()
    wf = await _workflow(org, user, default=True, described=True)
    states, _ = await _read(org, user, wf)
    async with tenant_session(str(org), str(user)) as s:
        task = await tasks_svc.create_task(s, org_id=org, actor_id=user, title="t")
    # Released leases on record, planted as the owner with the triggers off:
    # the application's role inserts a lease only live (migration 0063).
    rows = {name: uuid.uuid4() for name in ("verify", "in_progress")}
    mig = _migration()
    engine = sa.create_engine(get_settings().database_url_sync)
    try:
        with engine.begin() as conn:
            conn.execute(sa.text("SET LOCAL session_replication_role = replica"))
            for name, lid in rows.items():
                conn.execute(
                    TaskLease.__table__.insert().values(
                        id=lid,
                        org_id=org,
                        task_id=task.id,
                        holder_user_id=user,
                        state_id=states[name].id,
                        expires_at=sa.func.now(),
                        released_at=sa.func.now(),
                        release_reason="explicit",
                        in_station=False,
                    )
                )
        with engine.begin() as conn:
            # As at revision 0060, before a lease's station flag was fixed by
            # ``task_leases_only_forward`` (migration 0063).
            conn.execute(sa.text("SET LOCAL session_replication_role = replica"))
            conn.execute(sa.text(mig.BACKFILL_IN_STATION))
    finally:
        engine.dispose()
    async with tenant_session(str(org), str(user)) as s:
        got = {}
        for name, lid in rows.items():
            row = await s.get(TaskLease, lid, populate_existing=True)
            assert row is not None
            got[name] = row.in_station
    assert got == {"verify": True, "in_progress": False}
