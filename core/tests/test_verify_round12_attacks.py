"""Twelfth adversarial verification of tasks b871a510, f17b0650 and 17559804.

Written by a verifier that is not an author of the change and ran none of the
eleven earlier verifications. A test that passes is an attack that found
nothing.

The boundary (docs/adr/0102, docs/adr/0104): a model acts only through the
server's surfaces; whoever runs SQL as the application's role may arm any
setting. So an SQL attack counts only against what is claimed to hold
"against every session": the privileges and the invariants that read no
setting, and the ADR's own words.
"""

from __future__ import annotations

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from test_task_close_check import (  # type: ignore[import-not-found]
    AGENT,
    PERSON,
    SENT_BACK,
    _embedder,
    _in_station_checked_by,
    _org,
)

from mycelium_core.errors import ConflictError, DomainError
from mycelium_core.services import escalations as escalations_svc

__all__ = ["_embedder"]

WHO = pytest.mark.parametrize("who", [PERSON, AGENT], ids=["person", "model"])


async def _send_back(o: object, task_id: object) -> None:
    checker = await _in_station_checked_by(o, task_id)  # type: ignore[arg-type]
    await o.move(AGENT, task_id, "working", checker, report=SENT_BACK)  # type: ignore[attr-defined]


# ----- 1. a resolution is dated by the database, for every session ----------


@WHO
async def test_a_resolution_is_dated_by_the_database_however_it_is_written(
    _embedder: None, who: dict[str, str]
) -> None:
    """ADR-0104, the boundary: "``task_escalations`` is inserted and read by
    the application [...]; a trigger refuses to undo, repeat, redate or
    reattribute a resolution and dates it by the database", listed among
    what "the wait must withstand from every session".

    ``trg_task_escalations_resolved_once`` is BEFORE UPDATE only, and the
    application is granted INSERT of every column: one INSERT writes a
    resolution already made, dated by the caller. The send-backs are
    counted since the latest ``coalesce(resolved_at, raised_at)``
    (``escalations.failures_since_last``), so a resolution dated in 2100
    keeps the count at zero, and the workflow's threshold never fires
    (``AGENT_LOOP_BOUNDED``)."""
    o = await _org()
    task_id = await o.task()
    try:
        async with o.session(who) as s:  # type: ignore[attr-defined]
            await s.execute(
                text(
                    "INSERT INTO task_escalations (id, org_id, task_id, reason, detail, "
                    "work_round, raised_at, resolved_at, resolution) VALUES "
                    "(gen_random_uuid(), :o, :t, 'rounds', '{}'::jsonb, 0, "
                    "'2100-01-01', '2100-01-01', 'ok')"
                ),
                {"o": o.org, "t": task_id},
            )
    except DBAPIError:
        return  # refused: nothing to measure
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        dated = (
            await s.execute(
                text(
                    "SELECT resolved_at > now() + interval '1 day' FROM task_escalations "
                    "WHERE task_id = :t"
                ),
                {"t": task_id},
            )
        ).scalar_one()
    # The loop: an author hands in, a checker sends back, four times over a
    # threshold of three.
    escalated = False
    for _ in range(4):
        try:
            await _send_back(o, task_id)
        except (ConflictError, DomainError):
            escalated = True
            break
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        failures = await escalations_svc.failures_since_last(s, task_id=task_id)
    assert not dated and (escalated or failures >= 3), (
        f"resolution dated by the caller: {dated}; send-backs counted: {failures}; "
        f"escalated: {escalated}"
    )


async def test_control_the_loop_escalates_without_the_insert(_embedder: None) -> None:
    """Control for the attack above: the same loop, with no row planted,
    reaches the threshold."""
    o = await _org()
    task_id = await o.task()
    escalated = False
    for _ in range(4):
        try:
            await _send_back(o, task_id)
        except (ConflictError, DomainError):
            escalated = True
            break
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        failures = await escalations_svc.failures_since_last(s, task_id=task_id)
    assert escalated or failures >= 3, failures
