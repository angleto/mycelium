"""Access-counter fold (docs/adr/0110, task d997654d).

Searches append the blobs they returned to ``memory_blob_accesses`` and
never write ``memory_blobs``; this sweep moves those rows into the blob
counters, per workspace, in short transactions of
``memory_access_fold_batch`` rows. Registered UNCONDITIONALLY: it calls no
model, and without it the queue grows with every search.

It never waits: a workspace whose fold is already running (another replica,
or a tier recompute folding before it reads) is skipped until the next tick,
which is what makes it a single writer per workspace without a leader.
"""

from __future__ import annotations

import asyncio
import logging
import uuid

from sqlalchemy import select

from mycelium_core.config import get_settings
from mycelium_core.db import admin_session, tenant_session
from mycelium_core.models.membership import Membership, Role
from mycelium_core.models.organization import Organization
from mycelium_core.services import memory_access as access_svc

_log = logging.getLogger("mycelium.worker.memory_access")


# The workspace enumeration every sweep in this package carries, same shape.
async def _all_workspaces() -> list[uuid.UUID]:
    async with admin_session() as s:
        rows = (await s.execute(select(Organization).order_by(Organization.id))).scalars().all()
        return [o.id for o in sorted(rows, key=lambda o: str(o.id))]


async def _owner_of(org_id: uuid.UUID) -> uuid.UUID | None:
    async with admin_session() as s:
        rows = (
            (
                await s.execute(
                    select(Membership)
                    .where(Membership.org_id == org_id, Membership.role == Role.owner)
                    .order_by(Membership.created_at, Membership.user_id)
                )
            )
            .scalars()
            .all()
        )
    return rows[0].user_id if rows else None


async def run_once() -> int:
    """One sweep across all workspaces. Returns the access rows folded."""
    batch = max(1, get_settings().memory_access_fold_batch)
    total = 0
    try:
        org_ids = await _all_workspaces()
    except Exception:
        _log.exception("access fold: failed to list workspaces")
        return 0
    for org_id in org_ids:
        try:
            owner = await _owner_of(org_id)
            if owner is None:
                continue
            folded = dropped = 0
            while True:
                async with tenant_session(str(org_id), str(owner), actor_kind="system") as s:
                    report = await access_svc.fold(s, org_id=org_id, limit=batch, wait=False)
                if report is None:
                    break  # another fold of this workspace is running
                folded += report.claimed
                dropped += report.dropped
                if report.claimed < batch:
                    break
            total += folded
            if folded:
                _log.info("access fold org=%s folded=%d dropped=%d", org_id, folded, dropped)
        except Exception:
            _log.exception("access fold failed for org=%s", org_id)
    return total


async def run_forever() -> None:
    """Periodic fold tick, every ``memory_access_fold_interval_seconds``."""
    interval = max(1, get_settings().memory_access_fold_interval_seconds)
    _log.info("access fold worker started (interval=%ds)", interval)
    while True:
        await run_once()
        await asyncio.sleep(interval)
