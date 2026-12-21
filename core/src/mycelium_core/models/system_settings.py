"""Global, single-row system settings (not org-scoped, no RLS).

Holds deployment-wide toggles an operator flips at runtime. Today: the SdI
environment (``test`` | ``production``) that selects which configured endpoint
URL the live RiceviFile send targets, so the test<->production switch is a DB
flip from Settings, not an env-var redeploy. Singleton: the boolean PK is
pinned TRUE so exactly one row can exist.
"""

from __future__ import annotations

import uuid

from sqlalchemy import Boolean, CheckConstraint, ForeignKey, String, text
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from mycelium_core.models.base import Base, TimestampMixin


class SystemSettings(TimestampMixin, Base):
    __tablename__ = "system_settings"
    __table_args__ = (
        CheckConstraint("id IS TRUE", name="system_settings_singleton"),
        CheckConstraint(
            "sdi_environment IN ('test', 'production')", name="system_settings_sdi_env"
        ),
        CheckConstraint("report_mode IN ('off', 'here')", name="system_settings_report_mode"),
    )

    id: Mapped[bool] = mapped_column(Boolean, primary_key=True, server_default=text("true"))
    # 'test' (default, safe) or 'production'. Selects config.sdi_endpoint_url_test
    # vs sdi_endpoint_url_prod for the live SdICoop RiceviFile send.
    sdi_environment: Mapped[str] = mapped_column(String(16), nullable=False, server_default="test")
    #: FatturaPA 1.1.1.2 IdTrasmittente/IdCodice: the accredited channel's own
    #: fiscal code. Here rather than in an env var because it is a value with a
    #: reason to change and an operator has to be able to see and correct it
    #: without a redeploy. Empty means "not configured here", and the resolver
    #: then falls back to ``MYCELIUM_SDI_INTERMEDIARY_ID_CODICE`` -- which is
    #: what makes the move expand-only. 28 is CodiceType's maximum.
    sdi_intermediary_id_codice: Mapped[str] = mapped_column(
        String(28), nullable=False, server_default=""
    )
    #: How this installation handles a problem a person reports with it
    #: (docs/adr/0130): ``off`` offers no way to report, ``here`` files each
    #: report as a task in the project below, created under the person below.
    report_mode: Mapped[str] = mapped_column(String(16), nullable=False, server_default="off")
    report_org_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("organizations.id", ondelete="SET NULL"), nullable=True
    )
    report_project_tag_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("tags.id", ondelete="SET NULL"), nullable=True
    )
    report_user_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
