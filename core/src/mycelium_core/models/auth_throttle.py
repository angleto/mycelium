"""Fixed-window counter behind the throttle on the open auth routes (task
00e6eb46, migration 0106). Written by raw SQL in
``mycelium_core.services.auth_throttle``; the model exists so the ORM mirrors
the database."""

from __future__ import annotations

import datetime

from sqlalchemy import DateTime, Index, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from mycelium_core.models.base import Base


class AuthThrottle(Base):
    __tablename__ = "auth_throttle"
    __table_args__ = (Index("ix_auth_throttle_window_start", "window_start"),)

    bucket: Mapped[str] = mapped_column(String(64), primary_key=True)
    window_start: Mapped[datetime.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    count: Mapped[int] = mapped_column(Integer, nullable=False)


__all__ = ["AuthThrottle"]
