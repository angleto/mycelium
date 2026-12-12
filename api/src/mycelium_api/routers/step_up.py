"""The acts a person's session asked for and their passkey approves (task
6568cd4d, docs/adr/0112, ``mycelium_core.services.step_up``).

``GET /step-up/{id}`` is the act as the approval page shows it, with the
options the authenticator signs it with while it waits; a client that sent
it polls the same route for its status. ``POST /step-up/{id}/approve``
carries the signature. Both are the person's (HUMAN_ONLY): an agent never
holds an act and never approves one.
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Response, status
from pydantic import BaseModel, Field

from mycelium_api.deps import current_user_id
from mycelium_core.services import step_up as svc

router = APIRouter(prefix="/step-up", tags=["step-up"])


class StepUpOut(BaseModel):
    id: uuid.UUID
    status: svc.Status
    method: str
    path: str
    route: str = Field(description="The name of the route the act was sent to.")
    workspace_id: uuid.UUID | None
    authority: list[tuple[str, str]] = Field(
        description="The headers that decide where and as what the act runs."
    )
    content_type: str
    body: str | None = Field(
        description="The body as sent, JSON indented; null when it is too large or not text."
    )
    body_size: int
    body_sha256: str
    expires_at: dt.datetime
    options: dict[str, Any] | None = Field(
        description="WebAuthn request options while the act waits; null otherwise."
    )


class StepUpApproveIn(BaseModel):
    assertion: dict[str, Any] = Field(description="The authenticator's assertion, as JSON.")


@router.get("/{step_up_id}", response_model=StepUpOut)
async def show_step_up(
    step_up_id: uuid.UUID,
    user_id: Annotated[uuid.UUID, Depends(current_user_id)],
) -> StepUpOut:
    """An act of yours waiting for your passkey, and where it stands."""
    shown = await svc.show(person_id=user_id, step_up_id=step_up_id)
    return StepUpOut(**shown.__dict__)


@router.post("/{step_up_id}/approve", status_code=status.HTTP_204_NO_CONTENT)
async def approve_step_up(
    step_up_id: uuid.UUID,
    body: StepUpApproveIn,
    user_id: Annotated[uuid.UUID, Depends(current_user_id)],
) -> Response:
    """Approve the act with your passkey's signature over it; the request
    that sends it again then runs, once."""
    await svc.approve(person_id=user_id, step_up_id=step_up_id, assertion=body.assertion)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
