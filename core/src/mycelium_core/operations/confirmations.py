"""Confirming an act a model proposed, on the registry (ADR-0068, migration
0077, task 6568cd4d).

The proposal is made by the MCP tool of the act itself (``op_tools``); what
is declared here is the rest: the person's list of what waits for them,
the reading of one proposal in their words, their confirmation and their
refusal, all REST-only and reserved to a person, and the proposer's reading
of where its proposal stands, MCP-only.
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any, Literal

from pydantic import BaseModel, Field

from mycelium_core.mcp_scopes import HUMAN_ONLY
from mycelium_core.models.person_confirmation import PersonConfirmation
from mycelium_core.operations import Kind, OpCtx, get, operation
from mycelium_core.services import person_confirmations as svc

CONFIRMATIONS = "confirmations"

_WEB_ONLY = (
    "a confirmation is the person's act, signed with their passkey in the web app: "
    "no MCP caller is known to be the person, so none confirms"
)

Status = Literal["pending", "expired", "confirmed", "declined"]


class ConfirmationIn(BaseModel):
    confirmation_id: uuid.UUID


class ObjectOut(BaseModel):
    id: uuid.UUID
    label: str | None = Field(description="Its title or name; null if it is gone.")


class FieldOut(BaseModel):
    name: str
    label: str
    value: str | None = Field(description="The value as text; null for a field naming objects.")
    objects: list[ObjectOut] = Field(description="The objects this field names.")


class ConfirmationOut(BaseModel):
    id: uuid.UUID
    operation: str
    summary: str = Field(description="What the act does, in one line.")
    description: str = Field(description="What the act does, whole.")
    fields: list[FieldOut] = Field(description="Its arguments, in the person's words.")
    params_digest: str = Field(description="Send it back to confirm exactly these arguments.")
    proposed_by: str = Field(description="Who proposed it.")
    created_at: dt.datetime
    expires_at: dt.datetime
    status: Status


async def _out(ctx: OpCtx, row: PersonConfirmation) -> ConfirmationOut:
    op = get(row.operation)
    return ConfirmationOut(
        id=row.id,
        operation=row.operation,
        summary=op.summary,
        description=op.doc,
        fields=[
            FieldOut(
                name=f.name,
                label=f.label,
                value=f.value,
                objects=[ObjectOut(id=uuid.UUID(i), label=label) for i, label in f.objects],
            )
            for f in await svc.describe(ctx.session, row)
        ],
        params_digest=row.params_digest,
        proposed_by=await svc.proposer(ctx.session, row),
        created_at=row.created_at,
        expires_at=row.expires_at,
        status=await svc.status(ctx.session, row),
    )


class PendingIn(BaseModel):
    limit: int = Field(50, ge=1, le=200)


class PendingOut(BaseModel):
    confirmations: list[ConfirmationOut] = Field(description="Newest first.")


@operation(
    "confirmations.pending",
    domain=CONFIRMATIONS,
    kind=Kind.READ,
    access=HUMAN_ONLY,
    params=PendingIn,
    result=PendingOut,
    only="rest",
    why=_WEB_ONLY,
)
async def pending(ctx: OpCtx, p: PendingIn) -> PendingOut:
    """The acts proposed to you that wait for your confirmation, each with
    what it does, on what, and who proposed it."""
    rows = await svc.pending(ctx.session, org_id=ctx.org_id, person_id=ctx.actor_id, limit=p.limit)
    return PendingOut(confirmations=[await _out(ctx, r) for r in rows])


@operation(
    "confirmations.show",
    domain=CONFIRMATIONS,
    kind=Kind.READ,
    access=HUMAN_ONLY,
    params=ConfirmationIn,
    result=ConfirmationOut,
    only="rest",
    why=_WEB_ONLY,
)
async def show(ctx: OpCtx, p: ConfirmationIn) -> ConfirmationOut:
    """One act proposed to you: what it does, on which objects, with which
    arguments, who proposed it, and until when it can be confirmed."""
    row = await svc.get(
        ctx.session, org_id=ctx.org_id, person_id=ctx.actor_id, confirmation_id=p.confirmation_id
    )
    return await _out(ctx, row)


class ConfirmIn(BaseModel):
    confirmation_id: uuid.UUID
    params_digest: str = Field(
        min_length=64,
        max_length=64,
        description="The digest of the arguments you read; anything else is refused.",
    )
    challenge_id: uuid.UUID | None = Field(
        None, description="The passkey challenge confirmations.challenge issued for this page."
    )
    assertion: dict[str, Any] | None = Field(
        None,
        description=(
            "The WebAuthn assertion your passkey made over that challenge, as JSON "
            "(id, rawId, type, response with clientDataJSON, authenticatorData and "
            "signature, base64url). Without it the confirmation is refused."
        ),
    )


class ChallengeOut(BaseModel):
    challenge_id: uuid.UUID
    options: dict[str, Any] = Field(
        description=(
            "PublicKeyCredentialRequestOptions as JSON (binary fields base64url): what the "
            "page hands navigator.credentials.get."
        )
    )


@operation(
    "confirmations.challenge",
    domain=CONFIRMATIONS,
    kind=Kind.WRITE,
    access=HUMAN_ONLY,
    params=ConfirmationIn,
    result=ChallengeOut,
    only="rest",
    why=_WEB_ONLY,
)
async def challenge(ctx: OpCtx, p: ConfirmationIn) -> ChallengeOut:
    """A passkey challenge for confirming an act proposed to you, bound to it
    and to what its page shows now; used once, for a few minutes. Refused if
    you have no passkey: register one in Settings, Passkeys."""
    challenge_id, options = await svc.challenge(
        ctx.session, org_id=ctx.org_id, actor_id=ctx.actor_id, confirmation_id=p.confirmation_id
    )
    return ChallengeOut(challenge_id=challenge_id, options=options)


class DecidedOut(BaseModel):
    id: uuid.UUID
    operation: str
    status: Status
    result: Any = Field(None, description="What the act answered, when confirmed.")


@operation(
    "confirmations.confirm",
    domain=CONFIRMATIONS,
    kind=Kind.WRITE,
    access=HUMAN_ONLY,
    params=ConfirmIn,
    result=DecidedOut,
    only="rest",
    why=_WEB_ONLY,
)
async def confirm(ctx: OpCtx, p: ConfirmIn) -> DecidedOut:
    """Confirm an act proposed to you, signed with your passkey over the
    challenge of its page: it runs now, as yours, recorded with who proposed
    it. Refused without a passkey's assertion, if it expired or was decided,
    if the arguments are not the ones you read, or if what it touches
    changed since."""
    done = await svc.confirm(
        ctx.session,
        org_id=ctx.org_id,
        actor_id=ctx.actor_id,
        confirmation_id=p.confirmation_id,
        params_digest=p.params_digest,
        challenge_id=p.challenge_id,
        assertion=p.assertion,
    )
    return DecidedOut(
        id=done.row.id, operation=done.row.operation, status="confirmed", result=done.row.result
    )


@operation(
    "confirmations.decline",
    domain=CONFIRMATIONS,
    kind=Kind.WRITE,
    access=HUMAN_ONLY,
    params=ConfirmationIn,
    result=DecidedOut,
    only="rest",
    why=_WEB_ONLY,
)
async def decline(ctx: OpCtx, p: ConfirmationIn) -> DecidedOut:
    """Decline an act proposed to you: nothing runs, and the proposal cannot
    be confirmed afterwards."""
    row = await svc.decline(
        ctx.session, org_id=ctx.org_id, actor_id=ctx.actor_id, confirmation_id=p.confirmation_id
    )
    return DecidedOut(id=row.id, operation=row.operation, status="declined")


class StatusOut(BaseModel):
    id: uuid.UUID
    operation: str
    status: Status
    confirm_url: str = Field(description="Where the person confirms it.")
    expires_at: dt.datetime
    result: Any = Field(None, description="What the act answered, once confirmed.")


@operation(
    "confirmations.status",
    domain=CONFIRMATIONS,
    kind=Kind.READ,
    access="person:propose",
    params=ConfirmationIn,
    result=StatusOut,
    only="mcp",
    why="the proposer's view: the person reads the whole proposal with confirmations.show",
)
async def status(ctx: OpCtx, p: ConfirmationIn) -> StatusOut:
    """Where an act you proposed stands: pending, expired, confirmed or
    declined by the person, and its answer once confirmed. Proposals are
    read only by credentials of the person they were made for."""
    row = await svc.get(
        ctx.session, org_id=ctx.org_id, person_id=ctx.actor_id, confirmation_id=p.confirmation_id
    )
    return StatusOut(
        id=row.id,
        operation=row.operation,
        status=await svc.status(ctx.session, row),
        confirm_url=svc.confirm_url(row.id, row.org_id),
        expires_at=row.expires_at,
        result=row.result,
    )
