"""Fifth check of task ef7d062d: places that keep a note's text and that the
matrix of docs/adr/0106 (point 12) does not list.

``reference_migration_ledger`` (task 17013870) keeps, for every body the
``@`` migration of references rewrote, the whole text before and after the
rewrite, keyed by a polymorphic ``doc_id`` with no foreign key. A note part
is one of those bodies. The erasure does not read the ledger, so the words of
an erased note stay there, and the scan of every column finds them.

Each case plants a marker, has the migration rewrite the part through its
own entry point (``write_doc``), checks the ledger holds the marker, has the
person erase the source, and scans every text-like column of every table.

``link_proposal.evidence`` keeps, for an unlinked mention the garden worker
proposes (``link_proposers.run_unlinked_mention``, on by default), up to 80
characters of the citing note's text on each side of the target's title.
When the citing text is a part merged from the source into a host, the
proposal is between the host and the target, both of which stay, so no
foreign key takes it, and the erasure does not read the evidence.

Observed failing on 575de057 (branch gdpr-derivatives-r3): 3 of 3, the ledger
keeping ``before`` and ``after``, the proposal keeping ``evidence``.
"""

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
    _merge,
)

from mycelium_core import migrate_references as mr
from mycelium_core.db import tenant_session
from mycelium_core.models.note_part import NotePart
from mycelium_core.services import link_proposals, link_proposers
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


async def test_a_mention_proposal_quoting_a_merged_part_keeps_no_words_of_it(
    owner: sa.Engine,  # noqa: F811
) -> None:
    org, user = await _org()
    m = _marker()
    async with tenant_session(str(org), str(user)) as s:
        await _note(s, org, user, "Mycorrhizal networks", "what the fungus trades")
        src = (
            await _note(s, org, user, "visit", f"Paolo said {m} about mycorrhizal networks today.")
        ).id
        host = (await _note(s, org, user, "forest", "the host's own words")).id
    await _merge(org, user, src, host)
    async with tenant_session(str(org), str(user), actor_kind="system") as s:
        report = await link_proposers.run_unlinked_mention(s, org_id=org)
    assert report.submitted == 1, report
    # Precondition changed by the round that fixed it (gdpr-derivatives-r3):
    # the proposal no longer stores the quote, it keeps the part and the
    # queue reads the passage from it, so the plant is checked where a member
    # reads it. On 575de057 this line passes as well, the quote being stored.
    async with tenant_session(str(org), str(user)) as s:
        (shown,) = await link_proposals.queue(s, org_id=org)
    assert m in str(shown.evidence), shown.evidence

    await _erase(org, user, src)

    assert _where(owner, m) == []
    async with tenant_session(str(org), str(user)) as s:
        assert m not in str([p.evidence for p in await link_proposals.queue(s, org_id=org)])
