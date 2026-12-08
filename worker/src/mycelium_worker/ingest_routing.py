"""Routing of inbound connectors (docs/adr/0107): decide the queued notes.

One pass decides at most ``ingest_routing_batch`` notes that connectors with
routing on queued, each in a transaction of its own that locks it, so two
worker replicas never decide the same note. Nothing to do costs one indexed
query per workspace.
"""

from __future__ import annotations

import asyncio
import logging

from mycelium_core.config import get_settings
from mycelium_core.services import ingest_routing

_log = logging.getLogger("mycelium.worker.ingest_routing")


async def run_once() -> int:
    """Decide what is due. Returns the number of notes decided."""
    try:
        return await ingest_routing.run_due(get_settings().ingest_routing_batch)
    except Exception:  # a transient DB error: skip this pass, keep looping
        _log.exception("ingest routing: pass failed")
        return 0


async def run_forever() -> None:
    interval = max(5, get_settings().ingest_routing_poll_interval_seconds)
    _log.info("ingest routing loop started (interval=%ds)", interval)
    while True:
        decided = await run_once()
        if decided:
            _log.info("ingest routing decided=%d", decided)
        await asyncio.sleep(interval)
