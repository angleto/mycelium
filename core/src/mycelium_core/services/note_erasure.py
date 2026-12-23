"""The erasure of a note, and of everything written from it (docs/adr/0106).

``gdpr_erase_note`` is the one implementation of the erasure (REST
``POST /notes/{id}/erase`` and the web app; over MCP it is proposed, and
runs when the person confirms it, task 6568cd4d). It is a person's act: an agent's credential, a
person's words turned into calls by a model, the CLI's token and the server
acting on its own are refused (``agent.person_only``). It erases the note and
its *closure*: what the note's content went into, followed until nothing new
is found.

- A note a model wrote from a note of the closure (``note_derivation``,
  recorded by the generator in the transaction that created it, and refused
  at commit when it is missing).
- The parts merged out of a note of the closure into another note
  (``generation_source.moved_part_id``, recorded by the merge), wherever they
  are now. Every note that received them, at any remove (the *host*,
  ``generation_source.host_note_id``, recorded when the text arrived), stays,
  without them and without the revisions that photographed them. A note the
  part left before it reached the closure is not a host: it gave the text,
  it did not receive it.
- The part a model wrote from a note of the closure into a note that is not
  its own: a handoff in a task's work note (``generation_source.part_id``).
  The work note is a host like the one above, and so are its parts a model
  wrote from the host; the host's own parts, merged on elsewhere, stay.
- Everything generated from a host: the notes a model wrote from it, the
  facts extracted from it and the memory blobs that cite it. Nothing
  records whether a generation over the host came before or after the
  merge, so all of it goes; it is generated again from what is left. The
  search blobs of the host's own parts stay: they hold the text of those
  parts, which stays too.
- What a model, a memory or the knowledge graph wrote from a note that was
  itself written from the closure and deleted for good since: every writer
  records the whole lineage of what it read (``note_lineage.lineage``), so
  the erasure finds it by the erased note's id (``blob_sources``,
  ``kg_entity_source``, ``generation_source.kg_edge_id``).
- A note a model wrote from the email message a note of the closure was
  made from (``generation_source``).

What a model wrote in the request that read it is followed by what the
request recorded it read (``note_derivation.ReadSet``): the notes above, the
memory blobs (by their provenance), a Telegram assistant's reply and the
conversation turns that hold it (deleted), a drafted email reply (a
tombstone: status ``erased``, no draft, so the message is not drafted again).

For every note of the closure: its parts and their search blobs, every blob
that cites it or one of its parts (whatever else the blob cites), the search
blobs of the annotations on its parts (docs/adr/0120), its facts
in the knowledge graph, its attachments' bytes, its turns, its revisions
(trigger ``trg_note_revision_cascade``) and every satellite row its foreign
keys cascade. For every host: the revisions that photographed a part of the
closure, and the parts themselves, live or in the part bin.

Around the closure: the row of the reference a connector delivered the note
from becomes a tombstone (no content, ``erased``), so a re-delivery writes
nothing; the copy of the email message a note was made from becomes a
tombstone too (no content, ``erased_at``), and the blobs ingested from it and
the replies drafted from it go; and the rows of the activity log about an
erased note or part get a marker in place of their ``diff``. The database
redacts the log, from the ids this transaction declared before deleting them
(``activity_log_open_erasure``) and has since deleted
(``activity_log_redact_erasure``): the one UPDATE the append-only log allows.
The same function empties the contracts frozen from a task that became a
tombstone, which the application cannot rewrite. The answer kept for a call
that carried a key, when it names anything erased or a host, is replaced by a
marker (``idempotency.erase_answers``): the key stays spent, so a repeat is
refused and does not write the text again.

What it does not reach is written in the ADR: text a person copied by hand
and the task a person promoted from the note, which are the person's own
acts; the upstream a connector or a mailbox took the note from.

Concurrency. The source and every note found are locked FOR UPDATE before
what was written from them is read. A generation holds its sources with
KEY SHARE when it writes, and checks that they still read as what it read
(``note_derivation.hold_sources``), so either the erasure waits for the
generation and finds what it wrote, or the generation finds the source gone
or its text changed and writes nothing. The erasure does not wait for a model
call that has not written yet; an agent run or an assistant turn that has
written holds its sources to its commit, through its remaining steps.
"""

from __future__ import annotations

import enum
import uuid
from collections.abc import Iterable
from dataclasses import dataclass

from sqlalchemy import delete, func, or_, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core.db import index_maintenance_scope
from mycelium_core.errors import ForbiddenError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.annotation import Annotation
from mycelium_core.models.attachment import Attachment
from mycelium_core.models.email import EmailMessage, EmailResponderJob
from mycelium_core.models.ingest_connector import IngestItem, IngestOutcome
from mycelium_core.models.kg import KgEdge
from mycelium_core.models.membership import Role
from mycelium_core.models.note import Note
from mycelium_core.models.note_part import NotePart, NotePartTrash
from mycelium_core.models.notification import Notification
from mycelium_core.models.reference_migration_ledger import ReferenceMigrationLedger
from mycelium_core.models.task import Task
from mycelium_core.models.task_handoff import TaskHandoff
from mycelium_core.models.telegram import TelegramAssistantJob
from mycelium_core.services import (
    audit,
    comment_search,
    idempotency,
    note_derivation,
    task_search,
    trash,
)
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
    # turns a connector's reference or an email message into a tombstone.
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
# what an erasure does with it. A reference with no foreign key
# (``entity_revision``, ``precomputed_suggestions``...) is not in the catalogue
# to compare: ``note_erasure_places.UNKEYED`` declares every one of them, and
# ``note_erasure_places.PLACES`` every table that can hold text.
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
    # The email messages a note of the closure was made from, now tombstones.
    email_message_ids: tuple[uuid.UUID, ...]
    # Telegram assistant replies written from what went, deleted with the
    # conversation turns that held them.
    assistant_reply_ids: tuple[uuid.UUID, ...]
    # Email replies drafted from what went, now tombstones.
    email_draft_ids: tuple[uuid.UUID, ...]
    # Tasks a model created or rewrote from what went: tombstones with no
    # title, no description and no revisions.
    task_ids: tuple[uuid.UUID, ...]
    # Task comments a model wrote from what went, and the replies to them,
    # whoever wrote those, deleted.
    comment_ids: tuple[uuid.UUID, ...]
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
    # Parts whose text came from a note of the closure, merged out of it or
    # written from it by a model, live and in the part bin.
    foreign_parts: frozenset[uuid.UUID]
    foreign_trashed_parts: frozenset[uuid.UUID]
    # Those, and the parts that are now only in a host's revisions.
    came: frozenset[uuid.UUID]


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


async def _holders(
    session: AsyncSession, part_ids: Iterable[uuid.UUID]
) -> tuple[set[uuid.UUID], set[uuid.UUID], set[uuid.UUID]]:
    """(live part ids, binned part ids, the notes holding them) among these.

    Only the notes holding a part now. The notes a part passed through on its
    way, or that deleted it for good, are hosts by their own record
    (``note_derivation.hosts_from``); a note whose revisions photographed the
    part *before* it came from the closure is not a host. Taking every note
    that photographed the part counted that one too: merge S into H, H into
    L, erase H, and S, which the part left before it ever reached H, lost
    its revisions and its distillation (verification of d154ad98)."""
    ids = list(set(part_ids))
    if not ids:
        return set(), set(), set()
    live = (
        await session.execute(select(NotePart.id, NotePart.note_id).where(NotePart.id.in_(ids)))
    ).all()
    binned = (
        await session.execute(
            select(NotePartTrash.id, NotePartTrash.note_id).where(NotePartTrash.id.in_(ids))
        )
    ).all()
    return (
        {r[0] for r in live},
        {r[0] for r in binned},
        {r[1] for r in live} | {r[1] for r in binned},
    )


async def _closure(session: AsyncSession, source_id: uuid.UUID) -> _Closure:
    """The notes erased with ``source_id`` and the hosts that lose text, each
    locked before what was written from it is read. Every note found here has
    ``source_id`` among its ancestors (``note_lineage``), so a writer, which
    holds ancestors first, never holds one of them while it waits for one this
    has locked."""
    notes: set[uuid.UUID] = {source_id}
    hosts: set[uuid.UUID] = set()
    # Every part whose text came from the closure, held somewhere or not.
    came: set[uuid.UUID] = set()
    parts: set[uuid.UUID] = set()
    binned: set[uuid.UUID] = set()
    frontier: set[uuid.UUID] = {source_id}
    # Hosts found in the round before: what a model wrote from them is looked
    # up in the next, as for a note of the closure.
    fresh: set[uuid.UUID] = set()
    while frontier or fresh:
        # The email messages these notes were made from become tombstones
        # below: what a model wrote from one of them goes too.
        made_from = (
            (
                await session.execute(
                    select(EmailMessage.id).where(EmailMessage.linked_note_id.in_(list(frontier)))
                )
            )
            .scalars()
            .all()
        )
        found_parts = (
            await note_derivation.parts_from(
                session, note_ids=frontier, message_ids=made_from, host_ids=fresh
            )
            - came
        )
        came |= found_parts
        live_parts, binned_parts, holders = await _holders(session, found_parts)
        parts |= live_parts
        binned |= binned_parts
        received = await note_derivation.hosts_from(
            session, note_ids=frontier, message_ids=made_from
        )
        new_hosts = (holders | received) - notes - hosts
        await _lock(session, new_hosts)
        hosts |= new_hosts
        found = await note_derivation.derived_from(session, source_note_ids=frontier | new_hosts)
        found |= await note_derivation.derived_from_messages(session, message_ids=made_from)
        frontier = found - notes
        await _lock(session, frontier)
        notes |= frontier
        fresh = new_hosts
    # A host that is itself erased is not a host: its parts go with it.
    hosts -= notes
    return _Closure(
        notes=frozenset(notes),
        hosts=frozenset(hosts),
        foreign_parts=frozenset(parts),
        foreign_trashed_parts=frozenset(binned),
        came=frozenset(came),
    )


async def _parts_deleted_for_good(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    note_ids: list[uuid.UUID],
    came: Iterable[uuid.UUID],
) -> set[uuid.UUID]:
    """The parts that held text of the closure and are in no table any more:
    deleted for good by the person, from one of these notes or from a host.
    A memory may still cite one by its id. The parts of these notes are
    found by the database (``note_parts_gone``, which the declaration to the
    activity log reads too); a part that left the closure for a host is in
    ``came``."""
    found = set(
        (
            await session.execute(
                text("SELECT note_parts_gone(:org, CAST(:notes AS uuid[]))"),
                {"org": org_id, "notes": [str(n) for n in note_ids]},
            )
        ).scalars()
    )
    left = sorted(set(came) - found, key=str)
    if left:
        present = set(
            (await session.execute(select(NotePart.id).where(NotePart.id.in_(left)))).scalars()
        ) | set(
            (
                await session.execute(select(NotePartTrash.id).where(NotePartTrash.id.in_(left)))
            ).scalars()
        )
        found |= set(left) - present
    return found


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


async def _erase_outputs(
    session: AsyncSession,
    *,
    outputs: note_derivation.Outputs,
    message_ids: list[uuid.UUID],
) -> tuple[list[uuid.UUID], list[uuid.UUID]]:
    """The replies a model wrote from these notes or messages: (Telegram
    assistant jobs deleted, email drafts turned into tombstones).

    A Telegram reply goes with its job and with the conversation turns the
    job stored, which name it. An email draft stays as a tombstone, status
    ``erased`` and no draft: with no row, the next sync would draft the
    message again, and one already answered would be answered twice. Every
    draft of a message that became a tombstone goes the same way."""
    tg_jobs = set(outputs.telegram_jobs)
    email_jobs = set(outputs.email_jobs)
    if message_ids:
        email_jobs.update(
            (
                await session.execute(
                    select(EmailResponderJob.id).where(
                        EmailResponderJob.message_id.in_(message_ids)
                    )
                )
            )
            .scalars()
            .all()
        )
    drafts = sorted(email_jobs, key=str)
    if drafts:
        await session.execute(
            update(EmailResponderJob)
            .where(EmailResponderJob.id.in_(drafts))
            .values(status="erased", draft_reply=None, error=None)
            .execution_options(synchronize_session=False)
        )
    replies = sorted(tg_jobs, key=str)
    if replies:
        await session.execute(
            text(
                """
                UPDATE telegram_conversations c
                   SET turns = coalesce((
                         SELECT jsonb_agg(t.turn ORDER BY t.ord)
                           FROM jsonb_array_elements(c.turns) WITH ORDINALITY AS t(turn, ord)
                          WHERE NOT coalesce(t.turn ->> 'job' = ANY(CAST(:jobs AS text[])), false)
                       ), '[]'::jsonb),
                       updated_at = now()
                 WHERE EXISTS (
                         SELECT 1 FROM jsonb_array_elements(c.turns) t
                          WHERE t ->> 'job' = ANY(CAST(:jobs AS text[])))
                """
            ),
            {"jobs": [str(j) for j in replies]},
        )
        await session.execute(
            delete(TelegramAssistantJob)
            .where(TelegramAssistantJob.id.in_(replies))
            .execution_options(synchronize_session=False)
        )
    return replies, drafts


async def _erase_task_writes(
    session: AsyncSession, *, task_ids: list[uuid.UUID], comment_ids: list[uuid.UUID]
) -> None:
    """The tasks and task comments a model wrote from what goes.

    A comment goes, and its revisions with it (``trg_comment_revision_cascade``).
    A task stays, because a workflow, its dependencies, its time entries and
    other tasks refer to it, but as a tombstone: no title and no description,
    none of its revisions, which photographed them, none of the
    notifications that quote it, no handoff message quoting it, and no row
    of the ``@`` migration's ledger, which copied its description. A task
    the model created and one it rewrote are treated alike, and so is a task
    a person edited since: as for a note, nothing tells whether a later edit
    removed what the model wrote, so all of its text goes (docs/adr/0106)."""
    if comment_ids:
        await session.execute(
            delete(Annotation)
            .where(Annotation.id.in_(comment_ids))
            .execution_options(synchronize_session=False)
        )
    if task_ids:
        await session.execute(
            update(Task)
            .where(Task.id.in_(task_ids))
            .values(title="", description=None, version=Task.version + 1)
            .execution_options(synchronize_session=False)
        )
        await session.execute(
            text(
                "DELETE FROM entity_revision"
                " WHERE entity_kind = 'task' AND entity_id = ANY(CAST(:ids AS uuid[]))"
            ),
            {"ids": [str(t) for t in task_ids]},
        )
        # A notification about the task quotes its title: a reminder names it
        # in ``task_id``, a coordination offer, claim, decline or handoff in
        # ``subject_task_id``. It goes, sent or pending; a pending reminder is
        # scheduled again, if due, from the tombstone.
        await session.execute(
            delete(Notification)
            .where(
                or_(
                    Notification.task_id.in_(task_ids),
                    Notification.subject_task_id.in_(task_ids),
                )
            )
            .execution_options(synchronize_session=False)
        )
        # A handoff from the task quotes its title in its message; the
        # handoff stays, for the successor that waits on it.
        await session.execute(
            update(TaskHandoff)
            .where(TaskHandoff.predecessor_task_id.in_(task_ids))
            .values(message="")
            .execution_options(synchronize_session=False)
        )
        # The ledger of the ``@`` migration copies the description it
        # rewrote, and the anchors it moved; its row goes with a body that
        # goes (migration 0123), and the tombstone is a body that stays.
        await session.execute(
            delete(ReferenceMigrationLedger)
            .where(ReferenceMigrationLedger.task_id.in_(task_ids))
            .execution_options(synchronize_session=False)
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
    foreign_parts = (closure.foreign_parts | closure.foreign_trashed_parts) - own_parts
    part_ids = sorted(own_parts | foreign_parts, key=str)
    # Deleted for good before the erasure: a memory may still cite one. Their
    # log rows the database finds by itself (``activity_log_open_erasure``).
    gone_parts = await _parts_deleted_for_good(
        session, org_id=org_id, note_ids=erased_ids, came=closure.came
    )
    # The email messages the notes were made from become tombstones before
    # the blobs ingested from them are looked up: the UPDATE waits for a sync
    # still writing such a blob (``email.ingest_account_to_memory`` holds the
    # rows it ingests), so the lookup below finds it.
    message_ids = await _bury_email_messages(session, note_ids=erased_ids)
    # What a model wrote, other than notes, from what goes. Read before any
    # row goes: their foreign keys take the records with them.
    outputs = await note_derivation.outputs_from(
        session, note_ids=[*erased_ids, *host_ids], message_ids=message_ids
    )
    task_ids = sorted(outputs.tasks, key=str)
    # With their replies, which the foreign key takes with them.
    comment_ids = sorted(await comment_search.with_replies(session, outputs.comments), key=str)
    # Declared to the database before anything is deleted or emptied: the
    # redaction of the log at the end takes these ids, and only these, once
    # the notes, parts and comments are gone and the tasks are tombstones.
    await session.execute(
        text(
            "SELECT activity_log_open_erasure(CAST(:notes AS uuid[]), CAST(:parts AS uuid[]),"
            " CAST(:tasks AS uuid[]), CAST(:comments AS uuid[]))"
        ),
        {
            "notes": [str(n) for n in erased_ids],
            "parts": [str(p) for p in part_ids],
            "tasks": [str(t) for t in task_ids],
            "comments": [str(c) for c in comment_ids],
        },
    )
    reply_ids, draft_ids = await _erase_outputs(session, outputs=outputs, message_ids=message_ids)
    await _erase_task_writes(session, task_ids=task_ids, comment_ids=comment_ids)
    # The answer kept for a call that carried a key shows what it wrote.
    await idempotency.erase_answers(
        session,
        org_id=org_id,
        entity_ids=[*erased_ids, *host_ids, *part_ids, *task_ids, *comment_ids],
    )
    # A workspace event about a note or a task carries its title
    # (``outbound_events``); the delivery row keeps that snapshot, sent or
    # pending, until its retention. It goes: a receiver is not sent the text
    # of an erased note, and Mycelium keeps none of it.
    await session.execute(
        text(
            "DELETE FROM webhook_deliveries WHERE (entity = 'note'"
            " AND entity_id = ANY(CAST(:notes AS uuid[])))"
            " OR (entity = 'task' AND entity_id = ANY(CAST(:tasks AS uuid[])))"
        ),
        {"notes": [str(n) for n in erased_ids], "tasks": [str(t) for t in task_ids]},
    )
    citations = (
        [("note", str(n)) for n in [*erased_ids, *host_ids]]
        + [("note_part", str(p)) for p in [*part_ids, *sorted(gone_parts, key=str)]]
        + [("email_message", str(m)) for m in message_ids]
        # The task's search blob and every memory written from its text.
        + [("task", str(t)) for t in task_ids]
        # The annotations on the parts die with them, and their search blobs
        # quote the note as much as the parts do (docs/adr/0120). Those of a
        # comment a model wrote: its row goes by a statement the search
        # index's listeners do not see.
        + await comment_search.sources_of_parts(session, part_ids)
        + [(comment_search.SOURCE_KIND, str(c)) for c in comment_ids]
    )
    # Outside the request's project perimeter: a blob takes the project of
    # the note it was written from, and under the request's perimeter the
    # provenance would go and the blob, with the text, would stay.
    async with index_maintenance_scope(session):
        blob_ids = await erase_blobs_citing(session, sources=citations)
        # The tombstoned tasks get their search blob again, with no text.
        for task_id in task_ids:
            task_search.mark_task_dirty(session, task_id)
        await task_search.flush_task_search_dirty(session)
    # Facts before the rows: ``kg_edge.source_note_id`` is SET NULL, and a
    # fact whose source is emptied can no longer be found by it.
    read_in = await note_derivation.facts_from(session, note_ids=[*erased_ids, *host_ids])
    fact_ids = (
        (
            await session.execute(
                select(KgEdge.id).where(
                    KgEdge.org_id == org_id,
                    or_(
                        KgEdge.source_note_id.in_([*erased_ids, *host_ids]),
                        KgEdge.id.in_(sorted(read_in, key=str)),
                    ),
                )
            )
        )
        .scalars()
        .all()
    )
    for nid in [*erased_ids, *host_ids]:
        await kg_svc.erase_by_source(session, org_id=org_id, actor_id=actor_id, source_note_id=nid)
    if closure.came:
        foreign = sorted(closure.came - own_parts, key=str)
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
            {"hosts": [str(h) for h in host_ids], "parts": [str(p) for p in foreign]},
        )
        await session.execute(delete(NotePart).where(NotePart.id.in_(foreign)))
        await session.execute(delete(NotePartTrash).where(NotePartTrash.id.in_(foreign)))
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
            "email_messages": len(message_ids),
            "assistant_replies": len(reply_ids),
            "email_drafts": len(draft_ids),
            "tasks": [str(t) for t in task_ids],
            "comments": [str(c) for c in comment_ids],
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
        host_note_ids=tuple(host_ids),
        ingest_item_ids=tuple(sorted(item_ids, key=str)),
        email_message_ids=tuple(message_ids),
        assistant_reply_ids=tuple(reply_ids),
        email_draft_ids=tuple(draft_ids),
        task_ids=tuple(task_ids),
        comment_ids=tuple(comment_ids),
        activity_rows_redacted=int(redacted),
    )
