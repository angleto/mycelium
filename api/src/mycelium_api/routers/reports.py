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
