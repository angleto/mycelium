"""Failed password logins per claimed address or per trusted device (task
199d282a, migration 0107, docs/adr/0128). Written by raw SQL in
``mycelium_core.services.auth_throttle``; the model exists so the ORM mirrors
the database."""

from __future__ import annotations

import datetime

from sqlalchemy import DateTime, Index, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from mycelium_core.models.base import Base


class AuthLoginFailures(Base):
    __tablename__ = "auth_login_failures"
    __table_args__ = (Index("ix_auth_login_failures_last_failure_at", "last_failure_at"),)

    bucket: Mapped[str] = mapped_column(String(64), primary_key=True)
    failures: Mapped[int] = mapped_column(Integer, nullable=False)
    last_failure_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    not_before: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


__all__ = ["AuthLoginFailures"]
