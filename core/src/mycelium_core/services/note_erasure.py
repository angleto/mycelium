"""The erasure of a note under the GDPR (docs/adr/0106).

``gdpr_erase_note`` is the one implementation (REST ``POST /notes/{id}/erase``
and the web app; over MCP it is proposed, and runs when the person confirms
it, task 6568cd4d). It is a person's act: an agent's credential, a person's
words turned into calls by a model, the CLI's token and the server acting on
its own are refused (``agent.person_only``).

It deletes the note with what is the note's own (parts, live and in the part
bin, revisions, attachments and their bytes, facts, search blobs, what the
classifier cached), the notes a model wrote only from notes that go
(:func:`_only_from`), and the memories left with no other source. Everything
else stays as it is, and what is recorded as written from the note is named
in ``NoteErasure.kept``. Words of the note can survive there: that is the
decision, not an oversight. The wide erasure that followed every word emptied
tasks and deleted people's replies.

So that nothing brings the note back or keeps it by the side: the reference a
connector delivered it from and the email message it was made from become
tombstones, the answers kept for an idempotency key that name it are
forgotten with the key spent (``idempotency.erase_answers``), pending and sent
webhook snapshots of it go, and its rows of the activity log get a marker in
place of their ``diff``.

Concurrency. The note is locked FOR UPDATE, then the notes written from it, in
the order every writer holds them (``note_lineage.in_lock_order``). A
generation holds its sources FOR KEY SHARE when it writes and checks that they
still read as what it read (``note_derivation.hold_sources``): either the
erasure waits for it and finds what it wrote, or it finds the source gone and
writes nothing.
"""

from __future__ import annotations

import enum
import uuid
from collections.abc import Iterable
from dataclasses import dataclass

from sqlalchemy import func, or_, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core.db import index_maintenance_scope
from mycelium_core.errors import ForbiddenError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.activity_log import ActivityLog
from mycelium_core.models.annotation import Annotation
from mycelium_core.models.attachment import Attachment
from mycelium_core.models.email import EmailMessage, EmailResponderJob
from mycelium_core.models.ingest_connector import IngestItem, IngestOutcome
from mycelium_core.models.kg import KgEdge
from mycelium_core.models.membership import Role
from mycelium_core.models.note import Note
from mycelium_core.models.note_derivation import GenerationSource, NoteDerivation
from mycelium_core.models.note_part import NotePart, NotePartTrash
from mycelium_core.services import (
    audit,
    comment_search,
    idempotency,
    note_derivation,
    note_lineage,
    trash,
)
from mycelium_core.services import caller as caller_svc
from mycelium_core.services import kg as kg_svc
from mycelium_core.services import notes as notes_svc
from mycelium_core.services.memory import erase_citations
from mycelium_core.services.note_part_rows import HANDOFF_ACTION
from mycelium_core.services.rbac import require_role


class Reach(enum.Enum):
    """What the erasure of a note does with a row that references it."""

    # The foreign key deletes the row with the note; what it holds is the
    # note's (its parts, tags, links, pins, checks, attachments...).
    CASCADE = "cascade"
    # The foreign key empties the reference, so the erasure deals with the
    # row itself before the note goes: a citation, a fact, a connector's
    # reference, an email message.
    ERASED = "erased"
    # The record of a generation, read to find what was written from the note.
    DERIVATION = "derivation"
    # The foreign key empties the reference and the row holds none of the
    # note's content: a time entry, the proposal a revision replaced.
    REFERENCE = "reference"


# Every foreign key into ``notes`` and ``note_part``, with what the erasure
# does about it. ``core/tests/test_note_erasure_derivatives.py`` compares it
# with the catalogue, so a new reference fails there until somebody says here
# what an erasure does with it, and none is left dangling.
REFERENCES_TO_A_NOTE: tuple[tuple[str, str, Reach], ...] = (
    ("attachments", "note_id", Reach.CASCADE),
    ("blob_sources", "part_id", Reach.ERASED),
    ("body_reference_source", "note_part_id", Reach.CASCADE),
    ("comment_index_pointer", "note_id", Reach.CASCADE),
    ("comment_index_pointer", "part_id", Reach.CASCADE),
    ("comments", "note_part_id", Reach.CASCADE),
    ("email_messages", "linked_note_id", Reach.ERASED),
    ("generation_source", "derived_note_id", Reach.DERIVATION),
    ("generation_source", "host_note_id", Reach.DERIVATION),
    ("generation_source", "source_note_id", Reach.DERIVATION),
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
    ("reference_migration_ledger", "note_part_id", Reach.CASCADE),
    ("task_checklist_items", "note_id", Reach.CASCADE),
    ("time_entries", "note_id", Reach.REFERENCE),
    ("work_handoff_bases", "part_id", Reach.CASCADE),
)


class KeptKind(enum.StrEnum):
    """What the erasure leaves although it was written from the note."""

    note = "note"
    task = "task"
    comment = "comment"
    assistant_reply = "assistant_reply"
    email_draft = "email_draft"
    memory = "memory"
    kg_fact = "kg_fact"


@dataclass(frozen=True)
class NoteErasure:
    """What the erasure removed, by id and by kind, and what it left."""

    audio_ref: str | None
    # The note, then the notes a model wrote only from it.
    note_ids: tuple[uuid.UUID, ...]
    part_ids: tuple[uuid.UUID, ...]
    memory_blob_ids: tuple[uuid.UUID, ...]
    attachment_ids: tuple[uuid.UUID, ...]
    kg_fact_ids: tuple[uuid.UUID, ...]
    # The connectors' references the note came from, now tombstones.
    ingest_item_ids: tuple[uuid.UUID, ...]
    # The email messages an erased note was made from, now tombstones.
    email_message_ids: tuple[uuid.UUID, ...]
    # Rows of the activity log whose ``diff`` became the marker.
    activity_rows_redacted: int
    # What is recorded as written from what went, and stays: words of the note
    # may be in it, and the person decides what to do with each.
    kept: tuple[tuple[KeptKind, uuid.UUID], ...]

    @property
    def memory_blobs_deleted(self) -> int:
        return len(self.memory_blob_ids)

    @property
    def derived_note_ids(self) -> tuple[uuid.UUID, ...]:
        return self.note_ids[1:]


async def _lock(session: AsyncSession, note_ids: Iterable[uuid.UUID]) -> None:
    for note_id in await note_lineage.in_lock_order(session, note_ids):
        await session.execute(select(Note.id).where(Note.id == note_id).with_for_update())


async def _messages_of(session: AsyncSession, note_ids: Iterable[uuid.UUID]) -> set[uuid.UUID]:
    """The email messages these notes were made from."""
    return set(
        (
            await session.execute(
                select(EmailMessage.id).where(EmailMessage.linked_note_id.in_(list(note_ids)))
            )
        ).scalars()
    )


#: The acts on a note that change what it says. The others a person does on a
#: note a model wrote (approving it, tagging, archiving, binning) leave the
#: model's text as it was. Any act on a part changes the text.
_EDITS = ("update", "append", "append_message", "restore_revision", "parts_reorder", "merge_in")


async def _holds_others_work(session: AsyncSession, note_id: uuid.UUID) -> bool:
    """Whether a person edited this note, or it holds a comment or a handoff.

    Read from the activity log, which is never thinned: the revisions are
    (``entity_revisions.coarsen`` keeps one a day, then one a week, whoever
    wrote it), and the person's could be the one that went. Generated notes
    are created with their ``origin_model_id``, so every edit is after the
    model. A comment and a handoff another session wrote into a work note are
    not a person's edits, but they go with the note, and both are left where
    they are."""
    parts = [
        *(await session.execute(select(NotePart.id).where(NotePart.note_id == note_id))).scalars(),
        *(
            await session.execute(select(NotePartTrash.id).where(NotePartTrash.note_id == note_id))
        ).scalars(),
    ]
    commented = await session.execute(
        select(Annotation.id).where(Annotation.note_part_id.in_(parts)).limit(1)
    )
    if commented.first() is not None:
        return True
    acts = await session.execute(
        select(ActivityLog.action, ActivityLog.actor_kind, ActivityLog.actor_subject_id)
        .where(
            or_(
                (ActivityLog.entity == "note")
                & (ActivityLog.entity_id == note_id)
                & ActivityLog.action.in_(_EDITS),
                (ActivityLog.entity == "note_part")
                & (
                    ActivityLog.entity_id.in_(parts)
                    | (ActivityLog.diff["note_id"].astext == str(note_id))
                ),
            )
        )
        .distinct()
    )
    return any(
        action == HANDOFF_ACTION or caller_svc.classify(kind, subject).is_person
        for action, kind, subject in acts
    )


async def _only_from(
    session: AsyncSession, note_id: uuid.UUID, going: set[uuid.UUID], messages: set[uuid.UUID]
) -> bool:
    """Whether a model wrote this note, from notes that go and nothing else,
    and no person has worked on it since. What it received later (a merge, a
    handoff written into it) counts as a source too."""
    model_id = (
        await session.execute(select(Note.origin_model_id).where(Note.id == note_id))
    ).scalar_one_or_none()
    if model_id is None:
        return False
    sources = set(
        (
            await session.execute(
                select(NoteDerivation.source_note_id).where(
                    NoteDerivation.derived_note_id == note_id
                )
            )
        ).scalars()
    )
    for source_id, message_id in await session.execute(
        select(GenerationSource.source_note_id, GenerationSource.source_email_message_id).where(
            or_(
                GenerationSource.derived_note_id == note_id,
                GenerationSource.host_note_id == note_id,
            )
        )
    ):
        if message_id is not None and message_id not in messages:
            return False
        if source_id is not None:
            sources.add(source_id)
    return sources <= going and not await _holds_others_work(session, note_id)


async def _going(session: AsyncSession, source_id: uuid.UUID) -> list[uuid.UUID]:
    """The note, and the notes a model wrote only from notes that go, at any
    depth; each locked before it is judged."""
    await _lock(session, [source_id])
    reached = {source_id}
    frontier = reached
    while frontier := (
        await note_derivation.derived_from(session, source_note_ids=frontier) - reached
    ):
        await _lock(session, frontier)
        reached |= frontier
    going = {source_id}
    while True:
        messages = await _messages_of(session, going)
        found = {n for n in reached - going if await _only_from(session, n, going, messages)}
        if not found:
            return [source_id, *sorted(going - {source_id}, key=str)]
        going |= found


async def _written_from(
    session: AsyncSession, *, note_ids: list[uuid.UUID], message_ids: list[uuid.UUID]
) -> set[tuple[KeptKind, uuid.UUID]]:
    """What is recorded as written from these notes or messages and stays:
    read before any row goes, since the records go with their source."""
    outputs = await note_derivation.outputs_from(
        session, note_ids=note_ids, message_ids=message_ids
    )
    # A draft answering one of the messages is kept whatever it records.
    drafts = outputs.email_jobs | set(
        (
            await session.execute(
                select(EmailResponderJob.id).where(EmailResponderJob.message_id.in_(message_ids))
            )
        ).scalars()
    )
    notes = await note_derivation.derived_from(session, source_note_ids=note_ids)
    notes |= await note_derivation.derived_from_messages(session, message_ids=message_ids)
    notes |= await note_derivation.hosts_from(session, note_ids=note_ids, message_ids=message_ids)
    by_kind: dict[KeptKind, Iterable[uuid.UUID]] = {
        KeptKind.note: notes - set(note_ids),
        KeptKind.task: outputs.tasks,
        # With the replies under them, which quote or answer them.
        KeptKind.comment: await comment_search.with_replies(session, outputs.comments),
        KeptKind.assistant_reply: outputs.telegram_jobs,
        KeptKind.email_draft: drafts,
        KeptKind.kg_fact: await note_derivation.facts_from(session, note_ids=note_ids),
    }
    return {(kind, i) for kind, ids in by_kind.items() for i in ids}


async def _bury_email_messages(
    session: AsyncSession, *, note_ids: list[uuid.UUID]
) -> list[uuid.UUID]:
    """Turn the messages these notes were made from into tombstones; return
    their ids.

    The row stays: with no row, the next sync would find the provider's id
    unknown and store the message again, with the text the person erased.
    Everything it held of the message goes. What stays is what the sync
    needs to recognise it: the account, the provider's id, and the SHA-256
    of the ``Message-ID`` header, which still names the message when the
    provider lists it under another id (an IMAP UIDVALIDITY reset); and when
    it was received."""
    ids = list(
        (
            await session.execute(
                update(EmailMessage)
                .where(EmailMessage.linked_note_id.in_(note_ids))
                .values(
                    linked_note_id=None,
                    erased_at=func.now(),
                    erased_message_id_sha256=func.sha256(
                        func.convert_to(func.btrim(EmailMessage.message_id), "UTF8")
                    ),
                    subject=None,
                    body_text=None,
                    snippet=None,
                    from_addr="",
                    to_addrs="",
                    thread_id=None,
                    message_id=None,
                    in_reply_to=None,
                    raw_size=None,
                    version=EmailMessage.version + 1,
                )
                .returning(EmailMessage.id)
                .execution_options(synchronize_session=False)
            )
        )
        .scalars()
        .all()
    )
    return sorted(ids, key=str)


async def gdpr_erase_note(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    note_id: uuid.UUID,
) -> NoteErasure:
    """Erase a note (module docstring). The S3 ``audio_ref`` of the note is
    returned for the caller to delete.

    A note in the bin and a proposal at the review gate are erased like any
    other: the erasure that could not find them left them whole."""
    await require_role(session, org_id, actor_id, Role.member)
    if not (await caller_svc.current(session)).is_person:
        raise ForbiddenError(MessageCode.AGENT_PERSON_ONLY)
    source = await notes_svc.get_note(
        session, org_id=org_id, note_id=note_id, include_deleted=True, include_gated=True
    )
    audio_ref = source.audio_ref
    erased_ids = await _going(session, source.id)
    part_ids = sorted(
        {
            *(
                await session.execute(select(NotePart.id).where(NotePart.note_id.in_(erased_ids)))
            ).scalars(),
            *(
                await session.execute(
                    select(NotePartTrash.id).where(NotePartTrash.note_id.in_(erased_ids))
                )
            ).scalars(),
        },
        key=str,
    )
    # Deleted for good before the erasure: a memory may still cite one. Their
    # log rows the database finds by itself (``activity_log_open_erasure``).
    gone_parts = (
        await session.execute(
            text("SELECT note_parts_gone(:org, CAST(:notes AS uuid[]))"),
            {"org": org_id, "notes": [str(n) for n in erased_ids]},
        )
    ).scalars()
    # Before the blobs ingested from the messages are looked up: the UPDATE
    # waits for a sync still writing such a blob
    # (``email.ingest_account_to_memory`` holds the rows it ingests).
    message_ids = await _bury_email_messages(session, note_ids=erased_ids)
    kept = await _written_from(session, note_ids=erased_ids, message_ids=message_ids)
    # Declared to the database before anything is deleted: the redaction of
    # the log at the end takes these ids, and only these, once they are gone.
    await session.execute(
        text("SELECT activity_log_open_erasure(CAST(:notes AS uuid[]), CAST(:parts AS uuid[]))"),
        {"notes": [str(n) for n in erased_ids], "parts": [str(p) for p in part_ids]},
    )
    # The answer kept for a call that carried a key shows what it wrote.
    await idempotency.erase_answers(session, org_id=org_id, entity_ids=[*erased_ids, *part_ids])
    # What names a note by its id with no foreign key: the title a webhook
    # delivery carries, sent or pending, what the classifier read or was asked
    # to read, and the link a run or a handoff that stays has to its artifact.
    ids = {"ids": [str(n) for n in erased_ids]}
    for stmt in (
        "DELETE FROM webhook_deliveries"
        " WHERE entity = 'note' AND entity_id = ANY(CAST(:ids AS uuid[]))",
        "DELETE FROM precomputed_suggestions"
        " WHERE node_kind = 'note' AND node_id = ANY(CAST(:ids AS uuid[]))",
        "DELETE FROM classification_jobs"
        " WHERE node_kind = 'note' AND node_id = ANY(CAST(:ids AS uuid[]))",
        "UPDATE agent_runs SET artifact_note_id = NULL"
        " WHERE artifact_note_id = ANY(CAST(:ids AS uuid[]))",
        "UPDATE task_handoffs SET artifact_note_id = NULL"
        " WHERE artifact_note_id = ANY(CAST(:ids AS uuid[]))",
    ):
        await session.execute(text(stmt), ids)
    # Outside the request's project perimeter: a blob takes the project of
    # the note it was written from, and under the request's perimeter the
    # provenance would go and the blob, with the text, would stay.
    async with index_maintenance_scope(session):
        blob_ids, cited_otherwise = await erase_citations(
            session,
            sources=[("note", str(n)) for n in erased_ids]
            + [("note_part", str(p)) for p in [*part_ids, *gone_parts]]
            + [("email_message", str(m)) for m in message_ids]
            # The annotations on the parts die with them.
            + await comment_search.sources_of_parts(session, part_ids),
        )
    # Facts before the rows: ``kg_edge.source_note_id`` is SET NULL, and a
    # fact whose source is emptied can no longer be found by it.
    fact_ids = set(
        (
            await session.execute(select(KgEdge.id).where(KgEdge.source_note_id.in_(erased_ids)))
        ).scalars()
    )
    for nid in erased_ids:
        await kg_svc.erase_by_source(session, org_id=org_id, actor_id=actor_id, source_note_id=nid)
    kept -= {(KeptKind.kg_fact, f) for f in fact_ids}
    kept |= {(KeptKind.memory, b) for b in cited_otherwise}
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
    # The ORM holds an instance of a row the Core DELETE below removes.
    session.expunge(source)
    # The bytes of the attachments, then the rows, whose foreign keys and
    # revision trigger take the satellites: the same delete the bin uses.
    # Every blob citing them went above, so this finds none left.
    await trash.purge_rows(session, task_ids=[], note_ids=erased_ids)
    await session.flush()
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
            "memory_blobs": len(blob_ids),
            "attachments": len(attachment_ids),
            "kg_facts": len(fact_ids),
            "ingest_items": len(item_ids),
            "email_messages": len(message_ids),
            "kept": len(kept),
        },
    )
    # The rows about what went: the database takes the ids from the row just
    # written, and refuses unless they are exactly the ones declared above in
    # this transaction and none of them exists any more.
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
        ingest_item_ids=tuple(sorted(item_ids, key=str)),
        email_message_ids=tuple(message_ids),
        activity_rows_redacted=int(redacted),
        kept=tuple(sorted(kept, key=lambda k: (k[0].value, str(k[1])))),
    )
