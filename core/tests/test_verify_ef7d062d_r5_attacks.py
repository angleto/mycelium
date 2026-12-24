"""Fifth check of task ef7d062d: ``reference_migration_ledger`` keeps, for
every body the ``@`` migration of references rewrote, the whole text before
and after the rewrite. The row goes with the body (docs/adr/0106).

Each case plants a marker, has the migration rewrite the part through its
own entry point (``write_doc``), checks the ledger holds the marker, has the
person erase the source, and scans every text-like column of every table.

Observed failing on 575de057 (branch gdpr-derivatives-r3), the ledger keeping
``before`` and ``after``."""

from __future__ import annotations

import pytest
import sqlalchemy as sa
from sqlalchemy import select
from test_note_erasure_derivatives import (  # type: ignore[import-not-found]
    _approved_distillation,
    _marker,
    _note,
    _org,
    _providers,  # noqa: F401  (autouse fixture)
    _where,
    owner,  # noqa: F401  (fixture)
)
from test_verify_ef7d062d_r3_attacks import (  # type: ignore[import-not-found]
    _erase,
)

from mycelium_core import migrate_references as mr
from mycelium_core.db import tenant_session
from mycelium_core.models.note_part import NotePart
from mycelium_core.services import tasks as tasks_svc


@pytest.mark.parametrize("where", ["the source", "a distillation"])
async def test_the_reference_migration_ledger_keeps_no_words_of_an_erased_note(
    owner: sa.Engine,  # noqa: F811
    where: str,
) -> None:
    org, user = await _org()
    m = _marker()
    async with tenant_session(str(org), str(user)) as s:
        target = await tasks_svc.create_task(s, org_id=org, actor_id=user, title="call")
        t8 = str(target.id)[:8]
        src = (await _note(s, org, user, "visit", f"Paolo said {m}, see `{t8}`.\n")).id
        rewritten = (
            src
            if where == "the source"
            else await _approved_distillation(s, org, user, src, f"distilled {m}, see `{t8}`.\n")
        )
        part_id = (
            await s.execute(select(NotePart.id).where(NotePart.note_id == rewritten))
        ).scalar_one()
    out = await mr.write_doc(org, user, "note_part", part_id)
    assert out.status == "written", out
    assert "reference_migration_ledger.before" in _where(owner, m)

    await _erase(org, user, src)

    assert _where(owner, m) == []
