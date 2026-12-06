"""Organization: the tenancy root.

Issuer fiscal profile as JSONB in the F0 skeleton (the typed
structuring, ADR-0003, is refined in the invoicing phases).
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import ForeignKey, String, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from mycelium_core.models.base import Base, TimestampMixin, UUIDPKMixin, VersionMixin


class Organization(UUIDPKMixin, TimestampMixin, VersionMixin, Base):
    __tablename__ = "organizations"

    name: Mapped[str] = mapped_column(String(200), nullable=False)
    # 'active' | 'archived'. Archived workspaces are hidden from the
    # switcher by default but stay fully usable (mirrors tag archive).
    status: Mapped[str] = mapped_column(String(16), nullable=False, server_default="active")
    # Per-workspace UI/config bag (e.g. estimate_presets). Generic so
    # small workspace prefs do not each need a column/migration.
    settings: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'")
    )
    fiscal_profile: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    # Set when the workspace is its owner's personal one (docs/adr/0101):
    # only that person may be a member, and no account-wide credential
    # reaches it. Both rules are enforced by triggers and by
    # ``credential_reaches_workspace`` (migration 0059), not by this
    # mapping. No ``ondelete``: removing the person must not silently turn
    # the workspace into an ordinary one, nor erase it as a side effect.
    personal_owner_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", name="fk_organizations_personal_owner_id_users"),
        nullable=True,
    )
