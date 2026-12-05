"""Pull connectors (docs/adr/0097): read each due source into notes.

One tick claims the pull connectors that are due or that a person asked to
sync now, then runs each claimed sync in turn. The claim is a lease on the
connector row, committed before the work, so two worker replicas never run
the same connector, and a run that died is taken over when its lease ends.
A connector that has nothing due costs one indexed query per workspace.
"""

from __future__ import annotations

import asyncio
import logging

from mycelium_core.config import get_settings
from mycelium_core.services import source_sync

_log = logging.getLogger("mycelium.worker.source_sync")


async def run_once() -> int:
    """Claim and run what is due. Returns the number of runs."""
    try:
        claims = await source_sync.claim_due()
    except Exception:  # a transient DB error: skip this tick, keep looping
        _log.exception("source sync: claiming failed")
        return 0
    for claim in claims:
        report = await source_sync.run(claim)
        _log.info(
            "source sync connector=%s outcome=%s counts=%s",
            claim.connector_id,
            report.outcome.value,
            report.counts(),
        )
    return len(claims)


async def run_forever() -> None:
    interval = max(5, get_settings().source_sync_poll_interval_seconds)
    _log.info("source sync loop started (interval=%ds)", interval)
    while True:
        await run_once()
        await asyncio.sleep(interval)
