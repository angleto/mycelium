"""The erasure of a note, and of everything written from it (docs/adr/0106).

``gdpr_erase_note`` is the one implementation behind every surface (REST
``POST /notes/{id}/erase``, MCP ``gdpr_erase_note``). It is a person's act:
an agent's credential, a person's words turned into calls by a model, the
CLI's token and the server acting on its own are refused
(``agent.person_only``). It erases the note and its *closure*: what the
note's content went into, followed until nothing new is found.

- A note a model wrote from a note of the closure (``note_derivation``,
  recorded by the generator in the transaction that created it, and refused
  at commit when it is missing).
- The parts merged out of a note of the closure into another note
  (``merged_from_note_id``, kept by the merge and by the part bin). The note
  that holds them (the *host*) stays, without them.
- Everything generated from a host: the notes a model wrote from it and the
  facts extracted from it. Nothing records whether a generation over the
  host came before or after the merge, so all of it goes; it is generated
  again from what is left.

For every note of the closure: its parts and their search blobs, every blob
that cites it or one of its parts (whatever else the blob cites), its facts
in the knowledge graph, its attachments' bytes, its turns, its revisions
(trigger ``trg_note_revision_cascade``) and every satellite row its foreign
keys cascade. For every host: the revisions that photographed a part of the
closure, and the parts themselves, live or in the part bin.

Around the closure: the row of the reference a connector delivered the note
from becomes a tombstone (no content, ``erased``), so a re-delivery writes
nothing; and the rows of the activity log about an erased note or part get a
marker in place of their ``diff`` (``activity_log_redact_erasure``, the one
UPDATE the append-only log allows).

What it does not reach is written in the ADR: text a person copied by hand
and the task a person promoted from the note, which are the person's own
acts; the upstream a connector or a mailbox took the note from.

Concurrency. The source and every note found are locked FOR UPDATE before
what was written from them is read. A generation holds its sources with
KEY SHARE before reading them (``note_derivation.hold_sources``) and the
derivation row's foreign key takes the same lock, so either the erasure
waits for the generation and finds its note, or the generation waits for
the erasure and fails on the source that is gone (or reads a host without
the parts that went).
"""

from __future__ import annotations

import enum
import uuid
from collections.abc import Iterable
from dataclasses import dataclass

from sqlalchemy import delete, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core.db import index_maintenance_scope
from mycelium_core.errors import ForbiddenError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.attachment import Attachment
from mycelium_core.models.ingest_connector import IngestItem, IngestOutcome
from mycelium_core.models.kg import KgEdge
from mycelium_core.models.membership import Role
from mycelium_core.models.note import Note
from mycelium_core.models.note_part import NotePart, NotePartTrash
from mycelium_core.services import audit, note_derivation, trash
from mycelium_core.services import caller as caller_svc
from mycelium_core.services import kg as kg_svc
from mycelium_core.services import notes as notes_svc
from mycelium_core.services.memory import erase_blobs_citing
from mycelium_core.services.rbac import require_role


class Reach(enum.Enum):
    """What the erasure of a note does with a row that references it."""

    # The foreign key deletes the row with the note; what it holds is the
    # note's (its parts, tags, links, pins, checks, attachments...).
    CASCADE = "cascade"
    # The foreign key empties the reference, so the erasure deals with the
    # row itself before the note goes: deletes a blob citing a part or a fact,
    # turns a connector's reference into a tombstone.
    ERASED = "erased"
    # The record of a generation, read to find the closure.
    DERIVATION = "derivation"
    # The foreign key empties the reference and the row holds none of the
    # note's content: an upstream the note was taken from, a time entry, the
    # proposal a revision replaced (its sources are in ``note_derivation``).
    REFERENCE = "reference"


# Every foreign key into ``notes`` and ``note_part``, with what the erasure
# does about it. ``core/tests/test_note_erasure_derivatives.py`` compares it
# with the catalogue, so a new reference fails there until somebody says here
# what an erasure does with it. A polymorphic reference (``blob_sources``'
# ``source_id``, ``entity_revision``, ``precomputed_suggestions``) has no
# foreign key and is not in the catalogue to compare: those are written in
# :func:`gdpr_erase_note` and in docs/adr/0106.
REFERENCES_TO_A_NOTE: tuple[tuple[str, str, Reach], ...] = (
    ("attachments", "note_id", Reach.CASCADE),
    ("blob_sources", "part_id", Reach.ERASED),
    ("body_reference_source", "note_part_id", Reach.CASCADE),
    ("comments", "note_part_id", Reach.CASCADE),
    ("email_messages", "linked_note_id", Reach.REFERENCE),
    ("ingest_items", "note_id", Reach.ERASED),
    ("kg_edge", "source_note_id", Reach.ERASED),
    ("kg_entity_source", "source_note_id", Reach.CASCADE),
    ("kg_note_extraction", "note_id", Reach.CASCADE),
    ("link_proposal", "source_note_id", Reach.CASCADE),
    ("link_proposal", "target_note_id", Reach.CASCADE),
    ("link_rejection", "note_a_id", Reach.CASCADE),
    ("link_rejection", "note_b_id", Reach.CASCADE),
    ("note_coactivity", "note_a_id", Reach.CASCADE),
    ("note_coactivity", "note_b_id", Reach.CASCADE),
    ("note_derivation", "derived_note_id", Reach.DERIVATION),
    ("note_derivation", "source_note_id", Reach.DERIVATION),
    ("note_edge_usage", "note_a_id", Reach.CASCADE),
    ("note_edge_usage", "note_b_id", Reach.CASCADE),
    ("note_note_link", "child_note_id", Reach.CASCADE),
    ("note_note_link", "parent_note_id", Reach.CASCADE),
    ("note_part", "note_id", Reach.CASCADE),
    ("note_part_index_pointer", "note_id", Reach.CASCADE),
    ("note_part_index_pointer", "part_id", Reach.CASCADE),
    ("note_part_trash", "note_id", Reach.CASCADE),
    ("note_part_ui_state", "part_id", Reach.CASCADE),
    ("note_pins", "note_id", Reach.CASCADE),
    ("note_tags", "note_id", Reach.CASCADE),
    ("note_task_link", "note_id", Reach.CASCADE),
    ("note_turns", "note_id", Reach.CASCADE),
    ("notes", "revises_note_id", Reach.REFERENCE),
    ("proposal_check", "note_id", Reach.CASCADE),
    ("task_checklist_items", "note_id", Reach.CASCADE),
    ("time_entries", "note_id", Reach.REFERENCE),
)


@dataclass(frozen=True)
class NoteErasure:
    """What the erasure removed, by id and by kind."""

    audio_ref: str | None
    # The note, then the notes written from it, directly or not.
    note_ids: tuple[uuid.UUID, ...]
    # Every part that went: the erased notes' own, and those merged out of
    # them into a note that stays.
    part_ids: tuple[uuid.UUID, ...]
    memory_blob_ids: tuple[uuid.UUID, ...]
    attachment_ids: tuple[uuid.UUID, ...]
    kg_fact_ids: tuple[uuid.UUID, ...]
    # The notes that stay and lost the parts merged into them, and every fact
    # and generated note taken from them.
    host_note_ids: tuple[uuid.UUID, ...]
    # The connectors' references the note came from, now tombstones.
    ingest_item_ids: tuple[uuid.UUID, ...]
    # Rows of the activity log whose ``diff`` became the marker.
    activity_rows_redacted: int

    @property
    def memory_blobs_deleted(self) -> int:
        return len(self.memory_blob_ids)

    @property
    def derived_note_ids(self) -> tuple[uuid.UUID, ...]:
        return self.note_ids[1:]


@dataclass(frozen=True)
class _Closure:
    notes: frozenset[uuid.UUID]
    hosts: frozenset[uuid.UUID]
    merged_parts: frozenset[uuid.UUID]
    merged_trashed_parts: frozenset[uuid.UUID]


async def _lock(session: AsyncSession, note_ids: Iterable[uuid.UUID]) -> list[Note]:
    ids = sorted(set(note_ids), key=str)
    if not ids:
        return []
    return list(
        (
            await session.execute(
                select(Note).where(Note.id.in_(ids)).order_by(Note.id).with_for_update()
            )
        )
        .scalars()
        .all()
    )


async def _merged_out_of(
    session: AsyncSession, note_ids: Iterable[uuid.UUID]
) -> tuple[set[uuid.UUID], set[uuid.UUID], set[uuid.UUID]]:
    """(live part ids, binned part ids, the notes holding them) for the parts
    merged out of these notes."""
    ids = list(set(note_ids))
    live = (
        await session.execute(
            select(NotePart.id, NotePart.note_id).where(NotePart.merged_from_note_id.in_(ids))
        )
    ).all()
    binned = (
        await session.execute(
            select(NotePartTrash.id, NotePartTrash.note_id).where(
                NotePartTrash.merged_from_note_id.in_(ids)
            )
        )
    ).all()
    return (
        {r[0] for r in live},
        {r[0] for r in binned},
        {r[1] for r in live} | {r[1] for r in binned},
    )


async def _closure(session: AsyncSession, source_id: uuid.UUID) -> _Closure:
    notes: set[uuid.UUID] = {source_id}
    hosts: set[uuid.UUID] = set()
    parts: set[uuid.UUID] = set()
    binned: set[uuid.UUID] = set()
    frontier: set[uuid.UUID] = {source_id}
    while frontier:
        live_parts, binned_parts, holders = await _merged_out_of(session, frontier)
        parts |= live_parts
        binned |= binned_parts
        new_hosts = holders - notes - hosts
        await _lock(session, new_hosts)
        hosts |= new_hosts
        found = await note_derivation.derived_from(session, source_note_ids=frontier | new_hosts)
        frontier = found - notes
        await _lock(session, frontier)
        notes |= frontier
    # A host that is itself erased is not a host: its parts go with it.
    hosts -= notes
    return _Closure(
        notes=frozenset(notes),
        hosts=frozenset(hosts),
        merged_parts=frozenset(parts),
        merged_trashed_parts=frozenset(binned),
    )


async def gdpr_erase_note(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    note_id: uuid.UUID,
) -> NoteErasure:
    """Erase a note and its closure (module docstring). The S3 ``audio_ref``
    of the note is returned for the caller to delete.

    A note in the bin and a proposal at the review gate are erased like any
    other: the erasure that could not find them left them whole.

    A person's act. The closure reaches notes the caller never named, and
    the erasure is the one write nothing undoes, so a model does not make it
    for the person, not even on a note it may otherwise write."""
    await require_role(session, org_id, actor_id, Role.member)
    if not (await caller_svc.current(session)).is_person:
        raise ForbiddenError(MessageCode.AGENT_PERSON_ONLY)
    source = await notes_svc.get_note(
        session, org_id=org_id, note_id=note_id, include_deleted=True, include_gated=True
    )
    await _lock(session, [source.id])
    closure = await _closure(session, source.id)
    touched = await _lock(session, closure.notes | closure.hosts)
    audio_ref = source.audio_ref
    erased_ids = [source.id, *sorted(closure.notes - {source.id}, key=str)]
    host_ids = sorted(closure.hosts, key=str)
    own_parts = set(
        (await session.execute(select(NotePart.id).where(NotePart.note_id.in_(erased_ids))))
        .scalars()
        .all()
    ) | set(
        (
            await session.execute(
                select(NotePartTrash.id).where(NotePartTrash.note_id.in_(erased_ids))
            )
        )
        .scalars()
        .all()
    )
    foreign_parts = (closure.merged_parts | closure.merged_trashed_parts) - own_parts
    citations = [("note", str(n)) for n in erased_ids] + [
        ("note_part", str(p)) for p in sorted(own_parts | foreign_parts, key=str)
    ]
    # Outside the request's project perimeter: a blob takes the project of
    # the note it was written from, and under the request's perimeter the
    # provenance would go and the blob, with the text, would stay.
    async with index_maintenance_scope(session):
        blob_ids = await erase_blobs_citing(session, sources=citations)
    # Facts before the rows: ``kg_edge.source_note_id`` is SET NULL, and a
    # fact whose source is emptied can no longer be found by it.
    fact_ids = (
        (
            await session.execute(
                select(KgEdge.id).where(
                    KgEdge.org_id == org_id, KgEdge.source_note_id.in_([*erased_ids, *host_ids])
                )
            )
        )
        .scalars()
        .all()
    )
    for nid in [*erased_ids, *host_ids]:
        await kg_svc.erase_by_source(session, org_id=org_id, actor_id=actor_id, source_note_id=nid)
    if foreign_parts:
        part_ids = sorted(foreign_parts, key=str)
        await session.execute(
            text(
                """
                DELETE FROM entity_revision r
                WHERE r.entity_kind = 'note'
                  AND r.entity_id = ANY(CAST(:hosts AS uuid[]))
                  AND jsonb_typeof(r.snapshot -> 'parts') = 'array'
                  AND EXISTS (
                    SELECT 1 FROM jsonb_array_elements(r.snapshot -> 'parts') p
                    WHERE p ->> 'id' = ANY(CAST(:parts AS text[]))
                  )
                """
            ),
            {"hosts": [str(h) for h in host_ids], "parts": [str(p) for p in part_ids]},
        )
        await session.execute(delete(NotePart).where(NotePart.id.in_(part_ids)))
        await session.execute(delete(NotePartTrash).where(NotePartTrash.id.in_(part_ids)))
    # What the classifier cached about a note is read from its text, and a
    # pending job would only fail on the note that is gone.
    await session.execute(
        text(
            "DELETE FROM precomputed_suggestions "
            "WHERE node_kind = 'note' AND node_id = ANY(CAST(:ids AS uuid[]))"
        ),
        {"ids": [str(n) for n in erased_ids]},
    )
    await session.execute(
        text(
            "DELETE FROM classification_jobs "
            "WHERE node_kind = 'note' AND node_id = ANY(CAST(:ids AS uuid[]))"
        ),
        {"ids": [str(n) for n in erased_ids]},
    )
    # A connector's reference stays, as a tombstone: with no row, the next
    # delivery of the same reference would create the note again; with the
    # row as it was, it would keep the fingerprints of what was delivered.
    item_ids = (
        (
            await session.execute(
                update(IngestItem)
                .where(IngestItem.note_id.in_(erased_ids))
                .values(
                    note_id=None,
                    last_outcome=IngestOutcome.erased.value,
                    payload_sha256=b"",
                    target_version=None,
                    response_snapshot={},
                    pull_state=None,
                    recheck_until=None,
                    version=IngestItem.version + 1,
                )
                .returning(IngestItem.id)
                .execution_options(synchronize_session=False)
            )
        )
        .scalars()
        .all()
    )
    attachment_ids = (
        (await session.execute(select(Attachment.id).where(Attachment.note_id.in_(erased_ids))))
        .scalars()
        .all()
    )
    # The ORM holds instances of the rows the Core DELETE below removes.
    for note in touched:
        if note.id in closure.notes:
            session.expunge(note)
    # The bytes of the attachments, then the rows, whose foreign keys and
    # revision trigger take the satellites: the same delete the bin uses.
    # Every blob citing them went above, so this finds none left.
    await trash.purge_rows(session, task_ids=[], note_ids=erased_ids)
    await session.flush()
    part_ids = sorted(own_parts | foreign_parts, key=str)
    erasure_row = await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="note",
        entity_id=note_id,
        action="gdpr_erase",
        diff={
            "notes": [str(n) for n in erased_ids],
            "parts": [str(p) for p in part_ids],
            "hosts": [str(h) for h in host_ids],
            "memory_blobs": len(blob_ids),
            "attachments": len(attachment_ids),
            "kg_facts": len(fact_ids),
            "ingest_items": len(item_ids),
        },
    )
    # The rows about what went: ids are read from the row just written, by
    # the database, which refuses when any of them still exists.
    redacted = (
        await session.execute(
            text("SELECT activity_log_redact_erasure(:row)"), {"row": erasure_row}
        )
    ).scalar_one()
    return NoteErasure(
        audio_ref=audio_ref,
        note_ids=tuple(erased_ids),
        part_ids=tuple(part_ids),
        memory_blob_ids=tuple(blob_ids),
        attachment_ids=tuple(sorted(attachment_ids, key=str)),
        kg_fact_ids=tuple(sorted(fact_ids, key=str)),
        host_note_ids=tuple(host_ids),
        ingest_item_ids=tuple(sorted(item_ids, key=str)),
        activity_rows_redacted=int(redacted),
    )
