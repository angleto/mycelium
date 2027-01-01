"""The releases of a person's methods, which one their sessions receive, and
the credential of a machine of theirs (migration 0141).

Everything here is a person's, not their workspace's: the policies are keyed
by the person, and another member of the workspace reads no row, its owner
included."""

from __future__ import annotations

import datetime
import enum
import uuid

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from mycelium_core.models.base import Base, UUIDPKMixin


class ActivationEnd(enum.StrEnum):
    #: Another release was activated.
    replaced = "replaced"
    #: The person stopped it and activated none.
    stopped = "stopped"
    #: A note it held was erased.
    withdrawn = "withdrawn"


class Emptied(enum.StrEnum):
    """Why a release holds nothing any more."""

    #: A note it was made from was erased.
    withdrawn = "withdrawn"
    #: Its days after the last activation passed.
    expired = "expired"


def _person(table: str) -> ForeignKeyConstraint:
    """Who leaves the workspace takes their rows along."""
    return ForeignKeyConstraint(
        ["org_id", "person_id"],
        ["memberships.org_id", "memberships.user_id"],
        ondelete="CASCADE",
        name=f"fk_{table}_person_memberships",
    )


def _release(table: str) -> ForeignKeyConstraint:
    return ForeignKeyConstraint(
        ["release_id", "org_id", "person_id"],
        ["method_releases.id", "method_releases.org_id", "method_releases.person_id"],
        ondelete="CASCADE",
        name=f"fk_{table}_release_method_releases",
    )


class MethodRelease(UUIDPKMixin, Base):
    __tablename__ = "method_releases"
    __table_args__ = (
        CheckConstraint(
            "num_nulls(emptied_at, emptied_why) = CASE WHEN manifest IS NULL THEN 0 ELSE 2 END",
            name="emptied",
        ),
        CheckConstraint("emptied_why IN ('withdrawn', 'expired')", name="emptied_why"),
        # The content of an expired one can be made again, as a release of its own.
        Index(
            "uq_method_releases_manifest",
            "org_id",
            "person_id",
            "manifest_sha256",
            unique=True,
            postgresql_where=text("emptied_why IS DISTINCT FROM 'expired'"),
        ),
        UniqueConstraint("id", "org_id", "person_id", name="uq_method_releases_person"),
        _person("method_releases"),
    )

    org_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    person_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    #: The project whose notes it is made of.
    project_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    #: What the release's own file declares; the server cannot check either.
    declared_version: Mapped[str] = mapped_column(String(64), nullable=False)
    declared_commit: Mapped[str] = mapped_column(String(40), nullable=False)
    #: The bytes that are served and approved; null once emptied.
    manifest: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True, deferred=True)
    manifest_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    file_count: Mapped[int] = mapped_column(Integer, nullable=False)
    byte_count: Mapped[int] = mapped_column(BigInteger, nullable=False)
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    emptied_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    emptied_why: Mapped[str | None] = mapped_column(String(16), nullable=True)


class MethodBlob(Base):
    """The bytes of a file, once per person and digest."""

    __tablename__ = "method_blobs"
    __table_args__ = (_person("method_blobs"),)

    org_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True)
    person_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True)
    sha256: Mapped[str] = mapped_column(String(64), primary_key=True)
    data: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class MethodReleaseFile(Base):
    __tablename__ = "method_release_files"
    __table_args__ = (
        _release("method_release_files"),
        ForeignKeyConstraint(
            ["org_id", "person_id", "sha256"],
            ["method_blobs.org_id", "method_blobs.person_id", "method_blobs.sha256"],
            deferrable=True,
            initially="DEFERRED",
            name="fk_method_release_files_blob_method_blobs",
        ),
        Index("ix_method_release_files_blob", "org_id", "person_id", "sha256"),
        Index(
            "ix_method_release_files_note_id",
            "note_id",
            postgresql_where=text("note_id IS NOT NULL"),
        ),
    )

    release_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True)
    path: Mapped[str] = mapped_column(Text, primary_key=True)
    org_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    person_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    size: Mapped[int] = mapped_column(Integer, nullable=False)
    executable: Mapped[bool] = mapped_column(Boolean, nullable=False)
    #: These very bytes under this path hold something that looks like a
    #: secret, and whoever built the release declared it an invented example.
    secret_example: Mapped[bool] = mapped_column(Boolean, nullable=False)
    #: The note it was composed from. No foreign key: emptying the bin leaves
    #: a release as it was approved, and only an erasure reaches it.
    note_id: Mapped[uuid.UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)


class MethodActivation(UUIDPKMixin, Base):
    __tablename__ = "method_activations"
    __table_args__ = (
        CheckConstraint("(ended_at IS NULL) = (end_reason IS NULL)", name="ended"),
        CheckConstraint(
            "end_reason IN ('replaced', 'stopped', 'withdrawn')",
            name="end_reason",
        ),
        _release("method_activations"),
        Index("ix_method_activations_release_id", "release_id"),
        Index("ix_method_activations_person_id", "person_id", "opened_at"),
        Index(
            "uq_method_activations_open",
            "person_id",
            unique=True,
            postgresql_where=text("ended_at IS NULL"),
        ),
    )

    release_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    org_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    person_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    opened_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    ended_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    #: An :class:`ActivationEnd`.
    end_reason: Mapped[str | None] = mapped_column(String(16), nullable=True)


class MethodCredential(UUIDPKMixin, Base):
    """One machine of a person's, which reads their active release and
    nothing else, whatever workspace it is in."""

    __tablename__ = "method_credentials"
    __table_args__ = (
        UniqueConstraint("token_sha256", name="uq_method_credentials_token_sha256"),
        Index("ix_method_credentials_person_id", "person_id"),
    )

    person_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE", name="fk_method_credentials_person_id_users"),
        nullable=False,
    )
    machine: Mapped[str] = mapped_column(String(120), nullable=False)
    token_sha256: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    expires_at: Mapped[datetime.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    #: Served, not applied: what the machine did with it is not known here.
    last_asked_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_served_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)


class MethodNoteRole(enum.StrEnum):
    """Explicit delivery role of a note inside a person's methods source."""

    rules = "rules"
    stack = "stack"
    config = "config"


class MethodSource(UUIDPKMixin, Base):
    """The project whose explicitly classified notes build a person's methods."""

    __tablename__ = "method_sources"
    __table_args__ = (
        UniqueConstraint("org_id", "person_id", name="uq_method_sources_org_person"),
        UniqueConstraint("id", "org_id", "person_id", name="uq_method_sources_person"),
        _person("method_sources"),
    )

    org_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    person_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    project_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("tags.id", ondelete="CASCADE", name="fk_method_sources_project_id_tags"),
        nullable=False,
    )
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class MethodSourceNote(Base):
    """Explicit membership of one note in a source project with a closed role."""

    __tablename__ = "method_source_notes"
    __table_args__ = (
        CheckConstraint("role IN ('rules', 'stack', 'config')", name="role"),
        ForeignKeyConstraint(
            ["source_id", "org_id", "person_id"],
            ["method_sources.id", "method_sources.org_id", "method_sources.person_id"],
            ondelete="CASCADE",
            name="fk_method_source_notes_source_method_sources",
        ),
        Index("ix_method_source_notes_note_id", "note_id"),
    )

    source_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True)
    note_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("notes.id", ondelete="CASCADE", name="fk_method_source_notes_note_id_notes"),
        primary_key=True,
    )
    org_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    person_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    role: Mapped[str] = mapped_column(String(16), nullable=False)
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
