"""A person's passkeys: listing, registering, revoking (docs/adr/0112,
task 6568cd4d). A passkey is what signs a confirmation of an act a model
proposed. Every route is a person's (HUMAN_ONLY in ``route_scopes``), and
registering asks for the password too, which a session read from a disk
does not carry. The user is resolved from the session, with no workspace,
as for MFA."""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Response, status

from mycelium_api.deps import current_user_id
from mycelium_api.schemas import PasskeyBeginIn, PasskeyBeginOut, PasskeyOut, PasskeyRegisterIn
from mycelium_core.models.passkey import Passkey
from mycelium_core.services import passkeys as svc

router = APIRouter(prefix="/passkeys", tags=["passkeys"])


def _out(key: Passkey) -> PasskeyOut:
    return PasskeyOut(
        id=key.id, name=key.name, created_at=key.created_at, last_used_at=key.last_used_at
    )


@router.get("", response_model=list[PasskeyOut])
async def list_passkeys(
    user_id: Annotated[uuid.UUID, Depends(current_user_id)],
) -> list[PasskeyOut]:
    """Your passkeys, oldest first."""
    return [_out(k) for k in await svc.listing(user_id=user_id)]


@router.post("/begin", response_model=PasskeyBeginOut)
async def begin_passkey(
    body: PasskeyBeginIn,
    user_id: Annotated[uuid.UUID, Depends(current_user_id)],
) -> PasskeyBeginOut:
    """The options of a new passkey, after your password; a wrong one counts
    as a failed login."""
    challenge_id, options = await svc.register_begin(user_id=user_id, password=body.password)
    return PasskeyBeginOut(challenge_id=challenge_id, options=options)


@router.post("", response_model=PasskeyOut, status_code=status.HTTP_201_CREATED)
async def register_passkey(
    body: PasskeyRegisterIn,
    user_id: Annotated[uuid.UUID, Depends(current_user_id)],
) -> PasskeyOut:
    """Store the passkey your authenticator created for the challenge of
    ``/passkeys/begin``."""
    key = await svc.register_complete(
        user_id=user_id, challenge_id=body.challenge_id, name=body.name, credential=body.credential
    )
    return _out(key)


@router.delete("/{passkey_id}", status_code=status.HTTP_204_NO_CONTENT)
async def revoke_passkey(
    passkey_id: uuid.UUID,
    user_id: Annotated[uuid.UUID, Depends(current_user_id)],
) -> Response:
    """Revoke one of your passkeys: it confirms nothing any more."""
    await svc.revoke(user_id=user_id, passkey_id=passkey_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
