"""Which of two notes a link is stored under, for whoever writes the link
and for whoever says beforehand what it will be.

A module of its own, below both: the writers (``note_links``,
``link_proposals``) import the task services, which import the decision
requests, which draw the sentence a person confirms. Read from the writers
it closed that circle, and importing ``decision_requests`` first failed.
"""

from __future__ import annotations

import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core.models.link_proposal import LinkProposal
from mycelium_core.models.note_link import NOTE_NOTE_LINK_UNDIRECTED_KINDS


def stored(kind: str, parent: uuid.UUID, child: uuid.UUID) -> tuple[uuid.UUID, uuid.UUID]:
    """The ends a link of ``kind`` is written with, parent first. Undirected
    kinds (``related``) have unordered endpoints: canonicalise to parent <
    child by id string so (a, b) and (b, a) collapse to one edge under the
    UNIQUE constraint."""
    if kind in NOTE_NOTE_LINK_UNDIRECTED_KINDS and str(parent) > str(child):
        return child, parent
    return parent, child


def of_proposal(p: LinkProposal, *, kind: str, swap: bool) -> tuple[uuid.UUID, uuid.UUID]:
    """The parent and the child of the link accepting ``p`` creates."""
    first, second = (
        (p.target_note_id, p.source_note_id) if swap else (p.source_note_id, p.target_note_id)
    )
    return stored(kind, first, second)


async def if_accepted(
    session: AsyncSession, *, proposal_id: uuid.UUID, kind: str, swap: bool = False
) -> tuple[uuid.UUID, uuid.UUID] | None:
    """What accepting the proposal would store, for the person who is asked
    to accept: the sentence they read is made from the ends that are written
    (a hypha read backwards, task 5f5e8241). None when the proposal is gone
    or not visible."""
    p = await session.get(LinkProposal, proposal_id)
    return None if p is None else of_proposal(p, kind=kind, swap=swap)
