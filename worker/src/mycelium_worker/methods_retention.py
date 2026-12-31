"""Deletes the releases of a person's methods past their time (task b2b4f38b).

A release nobody activated and one another took the place of go after the days
``method_release_unused_days`` and ``method_release_retention_days`` say; the
active one never does. The deletion is one function of the database, which has
a floor of its own under both and reaches the releases of every person of the
workspace it runs in (migration 0141). One workspace that fails leaves the
others done.
"""

from __future__ import annotations

import asyncio
import logging

from mycelium_core.db import tenant_session
from mycelium_core.services import methods
from mycelium_worker.task_leases import _all_workspaces, _owner_of

_log = logging.getLogger("mycelium.worker.methods_retention")

_DAY_SECONDS = 86_400


async def run_once() -> int:
    """How many releases went, in every workspace."""
    gone = 0
    for org_id in await _all_workspaces():
        try:
            owner = await _owner_of(org_id)
            if owner is None:
                continue
            async with tenant_session(str(org_id), str(owner), actor_kind="system") as s:
                here = await methods.expire(s)
        except Exception:
            _log.exception("methods retention failed for org=%s", org_id)
            continue
        if here:
            _log.info("methods retention org=%s releases=%d", org_id, here)
        gone += here
    return gone


async def run_forever() -> None:
    while True:
        try:
            await run_once()
        except Exception:
            _log.exception("methods retention: failed to list workspaces")
        await asyncio.sleep(_DAY_SECONDS)
