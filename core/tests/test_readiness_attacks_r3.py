"""Third verification of task afe570cd: the readiness predicate of Ready.sym
on the one state the sequence tests never build.

Ready.sym's "held back" for SS reads ``~st p /\\ iq p /\\ ~tm p``: a
predecessor still in its initial state but already started (time tracked on
it, ``time_tracking._touch_actual_start``) holds nothing back. The tests that
name the theorems of Ready.sym build their graphs with ``set_state`` only, so
no predecessor ever has an ``actual_start`` while in its initial state, and
the conjunct ``~st p`` is never exercised by them: with
``predecessor.actual_start.is_(None)`` removed from ``readiness.holds_back``
they stay green (theory/verify-afe570cd-r3/mutants_r3.sh, R3-SS-START).

This test is green on the code and red under that mutant. It compares
``blocked_task_ids`` with the theorem's predicate, as the NO_DEADLOCK test
does, on a graph that contains the missing state.
"""

from __future__ import annotations

import datetime as dt

from sqlalchemy import update
from test_readiness import (  # type: ignore[import-not-found]  # noqa: F401 -- fixture reused
    _embedder,
    _pair,
    _workspace,
)

from mycelium_core.db import tenant_session
from mycelium_core.models.dependency import DependencyType
from mycelium_core.models.task import Task
from mycelium_core.services import dependencies as dep_svc


async def test_an_ss_predecessor_started_in_its_initial_state_holds_nothing_back() -> None:
    org, user = await _workspace()
    async with tenant_session(str(org), str(user)) as s:
        started, after_started = await _pair(s, org, user, DependencyType.SS)
        _idle, after_idle = await _pair(s, org, user, DependencyType.SS)
        await s.execute(
            update(Task)
            .where(Task.id == started)
            .values(actual_start=dt.datetime(2026, 1, 12, 9, 0, tzinfo=dt.UTC))
        )
        blocked = await dep_svc.blocked_task_ids(
            s, org_id=org, node_ids={after_started, after_idle}
        )
        # The theorem's predicate: the started predecessor holds nothing back,
        # the idle one (initial, not started, not finished) does.
        assert blocked == {after_idle}
