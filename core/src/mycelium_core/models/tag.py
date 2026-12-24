"""Unified tag (docs/adr/0003): one concept with a ``kind``; client
and project carry typed satellite profiles (separate tables)."""

from __future__ import annotations

import enum

from sqlalchemy import Enum as SAEnum
from sqlalchemy import String, UniqueConstraint, case
from sqlalchemy.orm import Mapped, mapped_column

from mycelium_core.models.base import (
    Base,
    OrgScopedMixin,
    TimestampMixin,
    UUIDPKMixin,
    VersionMixin,
)

#: ``tags.status`` of a tag in use; the other value is ``archived``, which
#: takes the tag out of the pickers and out of a connector's routing.
TAG_ACTIVE = "active"


class TagKind(enum.StrEnum):
    generic = "generic"
    client = "client"
    project = "project"
    # A memory "channel": an orthogonal facet for grouping memory blobs
    # (e.g. an agent's working set). Created/listed via the generic tag
    # endpoints; member-level like ``generic`` (see taxonomy.create_tag).
    memory_channel = "memory_channel"


# The kinds a task or a note carries exactly one of (docs/adr/0050): its
# client and its project. A blob's tags of these kinds follow its source
# exactly; every other kind is a facet and is only ever added (ADR-0114).
STRUCTURAL_TAG_KINDS: tuple[TagKind, ...] = (TagKind.client, TagKind.project)


class Tag(UUIDPKMixin, OrgScopedMixin, TimestampMixin, VersionMixin, Base):
    __tablename__ = "tags"
    __table_args__ = (
        UniqueConstraint("org_id", "kind", "name"),
        # Implied by the primary key; the target of composite keys that pin a
        # referencing row to the tag's own workspace (migration 0066).
        UniqueConstraint("id", "org_id", name="uq_tags_id_org_id"),
    )

    kind: Mapped[TagKind] = mapped_column(
        SAEnum(TagKind, name="tag_kind", native_enum=True, create_type=False),
        nullable=False,
    )
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    color: Mapped[str | None] = mapped_column(String(16), nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, server_default="active")
    # Stable slug for a ``memory_channel`` tag (e.g. "email", "telegram",
    # "manual", "agent"): the DETERMINISTIC target an integration writes
    # into. NULL for every non-channel tag and for an admin-added custom
    # channel with no integration binding. A partial unique index keeps
    # it unique per (org_id, system_key) only where it is set
    # (migration 0042). Enable/disable reuses ``status`` (active vs
    # archived), no separate flag.
    system_key: Mapped[str | None] = mapped_column(String(64), nullable=True, default=None)


# The order the tags of a task or a note come back in, whatever reads them.
# The structural pair leads (docs/adr/0003: exactly one project and exactly one
# client), because that is what a reader scanning a list is looking for, and
# because a surface that shows only the first few chips must not be the thing
# that decides WHICH few. Ordered here rather than in the SPA so the list, the
# board, the CLI and MCP agree without four sorts. A query that joins tags and
# omits it answers in whatever order the plan produces, and two reads of one
# unchanged note then differ (task 97854641).
TAG_DISPLAY_ORDER = (
    case(
        (Tag.kind == TagKind.project, 0),
        (Tag.kind == TagKind.client, 1),
        (Tag.kind == TagKind.generic, 2),
        else_=3,
    ),
    Tag.name,
)
