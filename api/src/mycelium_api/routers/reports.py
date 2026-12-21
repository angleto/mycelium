"""Problem reports with Mycelium over REST (docs/adr/0130).

The reporter's and the handling workspace's operations are bound from the
registry, so REST and MCP answer the same. The platform administrator's
settings are an admin route (``require_admin``), like the SdI switch: they
are global, and no workspace credential reaches them.
"""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict

from mycelium_api.deps import require_admin
from mycelium_api.op_routes import bind_route
from mycelium_api.step_keys import StepKeyRoute
from mycelium_core.db import admin_session
from mycelium_core.models.user import User
from mycelium_core.services import report_intake as intake_svc
from mycelium_core.services import user_reports as svc

router = APIRouter(route_class=StepKeyRoute, prefix="/reports", tags=["reports"])

bind_route(router, "GET", "/availability", "reports.availability", name="reports_availability")
bind_route(router, "POST", "", "reports.file", name="reports_file")
bind_route(router, "GET", "", "reports.mine", name="reports_mine")
# POST: opening a report marks its replies as read.
bind_route(router, "POST", "/open", "reports.read", name="reports_open")
bind_route(router, "POST", "/reply", "reports.reply", name="reports_reply")
bind_route(router, "POST", "/for-task", "reports.for_task", name="reports_for_task")
bind_route(router, "POST", "/answer", "reports.answer", name="reports_answer")
bind_route(
    router,
    "POST",
    "/withdraw-question",
    "reports.withdraw_question",
    name="reports_withdraw_question",
)


admin_router = APIRouter(route_class=StepKeyRoute, prefix="/admin/reports", tags=["admin"])


class ReportSettingsIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: svc.ReportMode
    org_id: uuid.UUID | None = None
    project_tag_id: uuid.UUID | None = None
    user_id: uuid.UUID | None = None


class ReportSettingsOut(BaseModel):
    mode: svc.ReportMode
    org_id: uuid.UUID | None
    project_tag_id: uuid.UUID | None
    user_id: uuid.UUID | None


@admin_router.get("", response_model=ReportSettingsOut)
async def get_report_settings(
    _admin: Annotated[User, Depends(require_admin)],
) -> ReportSettingsOut:
    async with admin_session() as s:
        row = await svc.settings(s)
        return ReportSettingsOut(
            mode=svc.ReportMode(row.report_mode),
            org_id=row.report_org_id,
            project_tag_id=row.report_project_tag_id,
            user_id=row.report_user_id,
        )


@admin_router.put("", response_model=ReportSettingsOut)
async def set_report_settings(
    body: ReportSettingsIn,
    _admin: Annotated[User, Depends(require_admin)],
) -> ReportSettingsOut:
    """Set how this installation handles problem reports: ``off``, or
    ``here`` with the workspace, project and person each report's task is
    created under."""
    async with admin_session() as s:
        row = await svc.configure(
            s,
            report_mode=body.mode,
            org_id=body.org_id,
            project_tag_id=body.project_tag_id,
            user_id=body.user_id,
        )
        return ReportSettingsOut(
            mode=svc.ReportMode(row.report_mode),
            org_id=row.report_org_id,
            project_tag_id=row.report_project_tag_id,
            user_id=row.report_user_id,
        )


# ---------------------------------------------------------------------------
# Installations paired to report here (docs/adr/0130 decisions 14-17)

sources_router = APIRouter(route_class=StepKeyRoute, prefix="/admin/report-sources", tags=["admin"])


class SourceCreateIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str


class SourceRefIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_id: uuid.UUID


class SourceSuspendIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_id: uuid.UUID
    suspended: bool


@sources_router.get("", response_model=list[intake_svc.ReportSourceView])
async def list_report_sources(
    _admin: Annotated[User, Depends(require_admin)],
) -> list[intake_svc.ReportSourceView]:
    async with admin_session() as s:
        return await intake_svc.list_sources(s)


@sources_router.post("", response_model=intake_svc.ReportSourceView)
async def create_report_source(
    body: SourceCreateIn,
    admin: Annotated[User, Depends(require_admin)],
) -> intake_svc.ReportSourceView:
    """Register an installation that will report here; it pairs with a code."""
    async with admin_session() as s:
        return await intake_svc.create_source(s, name=body.name, actor_id=admin.id)


@sources_router.post("/pairing-code", response_model=intake_svc.ReportPairingCode)
async def issue_report_source_pairing_code(
    body: SourceRefIn,
    _admin: Annotated[User, Depends(require_admin)],
) -> intake_svc.ReportPairingCode:
    """A one-time code, shown once, for the other installation's
    administrator to enter there. Pairing again replaces the key."""
    async with admin_session() as s:
        return await intake_svc.issue_pairing_code(s, source_id=body.source_id)


@sources_router.post("/suspend", response_model=intake_svc.ReportSourceView)
async def suspend_report_source(
    body: SourceSuspendIn,
    _admin: Annotated[User, Depends(require_admin)],
) -> intake_svc.ReportSourceView:
    async with admin_session() as s:
        return await intake_svc.set_suspended(s, source_id=body.source_id, suspended=body.suspended)


@sources_router.post("/revoke", response_model=intake_svc.ReportSourceView)
async def revoke_report_source(
    body: SourceRefIn,
    _admin: Annotated[User, Depends(require_admin)],
) -> intake_svc.ReportSourceView:
    async with admin_session() as s:
        return await intake_svc.revoke(s, source_id=body.source_id)
