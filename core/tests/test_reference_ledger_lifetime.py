"""The ledger of the ``@`` migration of references lives no longer than the
body it copies (migration 0123, docs/adr/0106).

A row copies a body whole, before and after the rewrite. It named the body
by an id the database did not follow, so a body that went left its text in
the ledger. Now the body is a foreign key that deletes the row with it.

Observed failing on 575de057 (branch gdpr-derivatives-r3), the ledger keeping
the task's description in ``before`` and ``after``.
"""

from __future__ import annotations

import uuid

import sqlalchemy as sa
from sqlalchemy import func, select
from test_note_erasure_derivatives import (  # type: ignore[import-not-found]
    _marker,
    _note,
    _org,
    _providers,  # noqa: F401  (autouse fixture)
    _where,
    owner,  # noqa: F401  (fixture)
)

from mycelium_core import migrate_references as mr
from mycelium_core.db import tenant_session
from mycelium_core.models.reference_migration_ledger import ReferenceMigrationLedger
from mycelium_core.services import tasks as tasks_svc
from mycelium_core.services import trash


async def _ledger_rows(org: uuid.UUID, user: uuid.UUID) -> int:
    async with tenant_session(str(org), str(user)) as s:
        return int(
            (
                await s.execute(
                    select(func.count())
                    .select_from(ReferenceMigrationLedger)
                    .where(ReferenceMigrationLedger.org_id == org)
                )
            ).scalar_one()
        )


async def test_a_ledger_row_goes_with_a_task_deleted_for_good(
    owner: sa.Engine,  # noqa: F811
) -> None:
    """No erasure: a person empties the bin. The row of a body that no
    longer exists could not be undone, and kept the description."""
    org, user = await _org()
    m = _marker()
    async with tenant_session(str(org), str(user)) as s:
        other = await tasks_svc.create_task(s, org_id=org, actor_id=user, title="other")
        task = await tasks_svc.create_task(
            s,
            org_id=org,
            actor_id=user,
            title="call",
            description=f"ask {m}, see `{str(other.id)[:8]}`.",
        )
        await _note(s, org, user, "unrelated", "stays")
    out = await mr.write_doc(org, user, "task", task.id)
    assert out.status == "written", out
    assert await _ledger_rows(org, user) == 1

    async with tenant_session(str(org), str(user)) as s:
        await trash.purge_rows(s, task_ids=[task.id], note_ids=[])

    assert await _ledger_rows(org, user) == 0
    assert "reference_migration_ledger.before" not in _where(owner, m)
