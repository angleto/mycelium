"""A note a model wrote, and the note it wrote it from (docs/adr/0106).

``note_note_link`` with ``hypha_of`` carries the same pair for the graph, but
a link is a person's assertion: it can be drawn between notes nobody
generated, and removed. This row is the fact of the generation. The
application inserts and reads it, never updates nor deletes it (migration
0122); it goes with either note. The erasure of a note reads it to find the
notes written only from the note, which go, and the others, which stay and are
named (``services.note_erasure``), and the database
refuses to commit a note carrying ``origin_model_id`` without one.
"""

from __future__ import annotations

import datetime
import uuid

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, func
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from mycelium_core.models.base import Base, OrgScopedMixin


class NoteDerivation(OrgScopedMixin, Base):
    __tablename__ = "note_derivation"
    __table_args__ = (
        CheckConstraint("source_note_id <> derived_note_id", name="ck_note_derivation_not_itself"),
    )

    source_note_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("notes.id", ondelete="CASCADE"),
        primary_key=True,
    )
    derived_note_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("notes.id", ondelete="CASCADE"),
        primary_key=True,
        index=True,
    )
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class GenerationSource(OrgScopedMixin, Base):
    """What a model read when it wrote something other than a note from a
    note (docs/adr/0106): a note written from an email message, a Telegram
    assistant's reply, a drafted email reply, a task or a task comment the
    assistant wrote, a handoff written into a work note. Exactly one output and one
    source per row; a note written from a note is a :class:`NoteDerivation`.
    Inserted and read by the application, never updated nor deleted
    (migration 0122); the foreign keys take the row with either side. The
    erasure of a note leaves those outputs and reads this to name them."""

    __tablename__ = "generation_source"
    __table_args__ = (
        CheckConstraint(
            "num_nonnulls(derived_note_id, telegram_job_id, email_job_id, task_id, comment_id,"
            " part_id, moved_part_id, host_note_id, kg_edge_id) = 1",
            name="ck_generation_source_one_output",
        ),
        CheckConstraint(
            "num_nonnulls(source_note_id, source_email_message_id) = 1",
            name="ck_generation_source_one_source",
        ),
        CheckConstraint(
            "derived_note_id IS NULL OR source_note_id IS NULL",
            name="ck_generation_source_note_from_note_is_a_derivation",
        ),
        CheckConstraint(
            "host_note_id <> source_note_id",
            name="ck_generation_source_not_its_own_host",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()
    )
    derived_note_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("notes.id", ondelete="CASCADE"), nullable=True
    )
    telegram_job_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("telegram_assistant_jobs.id", ondelete="CASCADE"),
        nullable=True,
    )
    email_job_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("email_responder_jobs.id", ondelete="CASCADE"),
        nullable=True,
    )
    task_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("tasks.id", ondelete="CASCADE"), nullable=True
    )
    comment_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("comments.id", ondelete="CASCADE"), nullable=True
    )
    # A part a model wrote into a note that is not its own: a handoff in a
    # task's work note. No foreign key: a part binned and restored keeps its
    # id across two tables, and the record with it.
    part_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    # A part a merge moved out of the source into another note. No foreign
    # key, for the same reason.
    moved_part_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    # A note that received text of the source without being written from it:
    # a merge into it, a handoff written into it. The row stays when the part
    # moves on or is deleted for good; the erasure names the hosts by it, and a
    # writer orders its locks by it (``services.note_lineage``).
    host_note_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("notes.id", ondelete="CASCADE"), nullable=True
    )
    # A fact read from the source (``kg.add_fact``).
    kg_edge_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("kg_edge.id", ondelete="CASCADE"), nullable=True
    )
    source_note_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("notes.id", ondelete="CASCADE"), nullable=True
    )
    source_email_message_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("email_messages.id", ondelete="CASCADE"),
        nullable=True,
    )
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
