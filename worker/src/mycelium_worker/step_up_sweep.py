"""Delete the acts held for a person's passkey once they are a day past
their expiry (docs/adr/0112).

A held act keeps what the approval page shows of it: the route, the
workspace, the body with its credentials taken out. That is the person's
and it outlives its purpose the moment the act expires or is done; the day
after the expiry is kept so the page can still say what became of it. The
table holds rows of every person, not of a workspace, so one pass in the
system session, as the OAuth sweep does.
"""

from __future__ import annotations

import asyncio
import logging

from mycelium_core.db import admin_session
from mycelium_core.services import step_up

_log = logging.getLogger("mycelium.worker.step_up_sweep")

# Hourly: the window it enforces is a day, as the OAuth sweep's.
INTERVAL_SECONDS = 3600


async def run_once() -> int:
    """One pass. Returns how many rows it deleted."""
    try:
        async with admin_session() as s:
            deleted = await step_up.sweep(s)
    except Exception:
        _log.exception("step-up sweep failed")
        return 0
    if deleted:
        _log.info("step-up sweep deleted=%d", deleted)
    return deleted


async def run_forever() -> None:
    _log.info("step-up sweep worker started (interval=%ds)", INTERVAL_SECONDS)
    while True:
        await run_once()
        await asyncio.sleep(INTERVAL_SECONDS)


__all__ = ["INTERVAL_SECONDS", "run_forever", "run_once"]
