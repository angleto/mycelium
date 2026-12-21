"""Tell people about the decisions waiting for them past a deadline, and the
sessions waiting for them (task 1aa26d26, ``services.decision_deadlines``).

Per workspace and exception-isolated, the shape of the other sweeps here:
enumerate the workspaces under ``admin_session``, then run the pass inside a
``tenant_session`` so RLS scopes what it reads. A failure in one workspace
never stops the others, and never resolves anything anywhere: the pass only
queues notifications, each once per decision and threshold.
"""

from __future__ import annotations

import asyncio
import logging

from mycelium_core.config import get_settings
from mycelium_core.db import tenant_session
from mycelium_core.services import decision_deadlines
from mycelium_worker.task_leases import _all_workspaces, _owner_of

_log = logging.getLogger("mycelium.worker.decision_deadlines")


async def run_once() -> int:
    """One pass across all workspaces; returns how many messages it queued."""
    try:
        org_ids = await _all_workspaces()
    except Exception:
        _log.exception("decision deadlines: failed to list workspaces")
        return 0
    total = 0
    for org_id in org_ids:
        try:
            owner = await _owner_of(org_id)
            if owner is None:
                continue
            async with tenant_session(str(org_id), str(owner), actor_kind="system") as s:
                told = await decision_deadlines.run(s, org_id=org_id)
            queued = told.escalations + told.confirmations + told.sessions
            if queued:
                _log.info(
                    "decision deadlines org=%s escalations=%d confirmations=%d sessions=%d",
                    org_id,
                    told.escalations,
                    told.confirmations,
                    told.sessions,
                )
            total += queued
        except Exception:
            _log.exception("decision deadlines failed for org=%s", org_id)
    return total


async def run_forever() -> None:
    interval = max(5, get_settings().decision_deadline_sweep_interval_seconds)
    _log.info("decision-deadline sweep worker started (interval=%ds)", interval)
    while True:
        await asyncio.sleep(interval)
        await run_once()
