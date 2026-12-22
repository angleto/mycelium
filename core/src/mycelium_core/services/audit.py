"""Append-only activity log helper (docs/adr/0002).

Insert-only; never update/delete (DB trigger enforces it). The one
exception is the erasure of a note, which replaces the ``diff`` of the
rows about it with a marker through ``activity_log_redact_erasure``
(migration 0122, docs/adr/0106). Reads
``actor_kind`` and ``actor_subject_id`` from the session GUCs set by
``db.tenant_session`` / ``db.admin_session`` / ``db.with_actor`` and
persists them on each row. The 121 call sites do not need to know
the caller type: it travels with the session.

The worker the caller named is not read here: the database stamps it on
the row from ``app.current_worker`` (migration 0079, docs/adr/0115), so no
writer of the log can pass or forget it.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core.models.activity_log import ActivityLog


async def log(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID | None,
    entity: str,
    entity_id: uuid.UUID | None,
    action: str,
    diff: Mapping[str, Any] | None = None,
) -> uuid.UUID:
    """Append a row and return its id."""
    row = (
        await session.execute(
            text(
                "SELECT current_setting('app.current_actor_kind', true),"
                "       current_setting('app.current_actor_subject', true)"
            )
        )
    ).one()
    actor_kind = row[0] or "human_direct"
    actor_subject_raw = row[1] or ""
    actor_subject_id: uuid.UUID | None
    try:
        actor_subject_id = uuid.UUID(actor_subject_raw) if actor_subject_raw else None
    except ValueError:
        actor_subject_id = None
    row_id = uuid.uuid4()
    session.add(
        ActivityLog(
            id=row_id,
            org_id=org_id,
            actor_id=actor_id,
            actor_kind=actor_kind,
            actor_subject_id=actor_subject_id,
            entity=entity,
            entity_id=entity_id,
            action=action,
            diff=dict(diff) if diff is not None else None,
        )
    )
    await session.flush()
    return row_id
