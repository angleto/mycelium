"""A person's passkeys, and the assertion that confirms an act a model
proposed (docs/adr/0112, migration 0086, task 6568cd4d).

What a confirmation needs is something no credential readable from a disk
gives: a session token, a terminal's, an agent's or the web app's own, is a
string a model on the same machine can read and send. A passkey's private
key does not leave its authenticator, and the authenticator signs only
after the person verified themselves to it (``userVerification:
required``). So a confirmation carries a WebAuthn assertion over a
challenge the server issued for that proposal, that person and what the
page showed, and nothing else confirms.

The WebAuthn verification is the ``fido2`` library's (``Fido2Server``):
origin, RP ID hash, the user-present and user-verified flags, the
challenge and the signature. CBOR and COSE are parsed by it, never here.
What it leaves to the caller is done here: the counter, the challenge's
single use and expiry, and the binding of the challenge to the proposal.

The relying party is the deployment's web origin, ``frontend_base_url``:
its host is the RP ID and the origin an assertion must come from. It is
read from the configuration, never from a request's Host header, which the
caller writes.

Every function opens its own sessions. A challenge is spent in a
transaction of its own, committed before the assertion is checked: a
refused attempt spends it too, and a confirmation that fails after the
signature (an object changed, say) does not give it back.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import os
import uuid
from collections.abc import Callable, Mapping
from typing import Any
from urllib.parse import urlsplit

from fido2.server import Fido2Server, reject_cross_origin
from fido2.webauthn import (
    AttestedCredentialData,
    AuthenticationResponse,
    PublicKeyCredentialRpEntity,
    PublicKeyCredentialUserEntity,
    UserVerificationRequirement,
)
from sqlalchemy import delete, func, select, update

from mycelium_core.config import get_settings
from mycelium_core.db import admin_session
from mycelium_core.errors import (
    AuthError,
    ForbiddenError,
    NotFoundError,
    UnprocessableError,
)
from mycelium_core.i18n import MessageCode
from mycelium_core.models.passkey import Passkey, PasskeyChallenge
from mycelium_core.models.user import User

#: What separates a confirmation's challenge from any other digest.
_CONFIRM = b"mycelium.confirmation.v1\x00"


def relying_party() -> tuple[str, str]:
    """(RP ID, origin) of this deployment, from ``frontend_base_url``."""
    parts = urlsplit(get_settings().frontend_base_url)
    if not parts.scheme or not parts.hostname:
        raise ValueError("frontend_base_url is not an absolute URL")
    return parts.hostname, f"{parts.scheme}://{parts.netloc}"


def _server() -> Fido2Server:
    rp_id, origin = relying_party()
    accepts: Callable[[str], bool] = lambda o: o == origin  # noqa: E731
    return Fido2Server(
        PublicKeyCredentialRpEntity(name="Mycelium", id=rp_id),
        verify_origin=accepts,
        verify_top_origin=reject_cross_origin,
    )


def _state(challenge: bytes) -> dict[str, Any]:
    """The state ``Fido2Server`` checks an answer against: the challenge,
    and user verification required."""
    from fido2.utils import websafe_encode

    return {
        "challenge": websafe_encode(challenge),
        "user_verification": UserVerificationRequirement.REQUIRED,
    }


def bound(nonce: bytes, confirmation_id: uuid.UUID, person_id: uuid.UUID, shown: str) -> bytes:
    """The challenge a confirmation's assertion signs: the issued nonce bound
    to the proposal, the person and the digest of what the page showed. It is
    computed again when the assertion comes back, from what the server holds
    then: an assertion for another proposal, another person or a page that
    showed something else does not verify."""
    return hashlib.sha256(
        _CONFIRM + nonce + confirmation_id.bytes + person_id.bytes + bytes.fromhex(shown)
    ).digest()


def _ttl() -> dt.datetime:
    return dt.datetime.now(dt.UTC) + dt.timedelta(
        seconds=get_settings().passkey_challenge_ttl_seconds
    )


async def _issue(
    *, user_id: uuid.UUID, purpose: str, confirmation_id: uuid.UUID | None = None
) -> PasskeyChallenge:
    async with admin_session() as s:
        row = PasskeyChallenge(
            user_id=user_id,
            purpose=purpose,
            nonce=os.urandom(32),
            confirmation_id=confirmation_id,
            expires_at=_ttl(),
        )
        s.add(row)
        await s.flush()
        return row


async def _spend(*, user_id: uuid.UUID, challenge_id: uuid.UUID, purpose: str) -> PasskeyChallenge:
    """Mark the challenge used, in a transaction of its own, and return it;
    refused if it is not this person's, not for this purpose, used or
    expired."""
    async with admin_session() as s:
        row = (
            await s.execute(
                update(PasskeyChallenge)
                .where(
                    PasskeyChallenge.id == challenge_id,
                    PasskeyChallenge.user_id == user_id,
                    PasskeyChallenge.purpose == purpose,
                    PasskeyChallenge.used_at.is_(None),
                    PasskeyChallenge.expires_at > func.now(),
                )
                .values(used_at=func.now())
                .returning(PasskeyChallenge)
            )
        ).scalar_one_or_none()
    if row is None:
        raise ForbiddenError(MessageCode.PASSKEY_CHALLENGE_SPENT)
    return row


async def _keys(user_id: uuid.UUID) -> list[Passkey]:
    async with admin_session() as s:
        return list(
            (
                await s.execute(
                    select(Passkey).where(Passkey.user_id == user_id).order_by(Passkey.created_at)
                )
            ).scalars()
        )


async def listing(*, user_id: uuid.UUID) -> list[Passkey]:
    """The person's passkeys, oldest first."""
    return await _keys(user_id)


async def register_begin(*, user_id: uuid.UUID, password: str) -> tuple[uuid.UUID, dict[str, Any]]:
    """The options of a new passkey's creation, after the person's password
    and, once they hold a passkey, in a request one of them approved.

    The password is what a model holding the person's session does not
    have: without it, a session read from a disk would register a key the
    model holds and then sign with it. A wrong password counts as a failed
    login, with the same lockout."""
    from mycelium_core.services.auth import _authenticate

    async with admin_session() as s:
        email = (await s.execute(select(User.email).where(User.id == user_id))).scalar_one()
    try:
        async with admin_session() as s:
            await _authenticate(s, email=email, password=password)
    except AuthError as exc:
        raise ForbiddenError(MessageCode.PASSKEY_PASSWORD) from exc
    if await _keys(user_id):
        # A second passkey is added with one the person holds: with the
        # password alone, whoever learned it and reads the session would
        # register a key of their own (docs/adr/0112).
        from mycelium_core.services import step_up

        step_up.require()
    row = await _issue(user_id=user_id, purpose="register")
    options, _ = _server().register_begin(
        PublicKeyCredentialUserEntity(name=email, id=user_id.bytes, display_name=email),
        credentials=[AttestedCredentialData(k.credential_data) for k in await _keys(user_id)],
        user_verification=UserVerificationRequirement.REQUIRED,
        challenge=row.nonce,
    )
    return row.id, dict(options)["publicKey"]


async def register_complete(
    *, user_id: uuid.UUID, challenge_id: uuid.UUID, name: str, credential: Mapping[str, Any]
) -> Passkey:
    """Store the passkey the authenticator created for this challenge."""
    row = await _spend(user_id=user_id, challenge_id=challenge_id, purpose="register")
    state = _state(row.nonce)
    state["allowed_algorithms"] = [p.alg for p in _server().allowed_algorithms]
    try:
        auth = _server().register_complete(state, credential)
    except (ValueError, KeyError, TypeError) as exc:
        raise UnprocessableError(
            MessageCode.PASSKEY_REGISTRATION_REFUSED, reason=str(exc) or type(exc).__name__
        ) from exc
    data = auth.credential_data
    if data is None:  # register_complete refuses this already
        raise UnprocessableError(MessageCode.PASSKEY_REGISTRATION_REFUSED, reason="no credential")
    async with admin_session() as s:
        key = Passkey(
            user_id=user_id,
            credential_id=bytes(data.credential_id),
            credential_data=bytes(data),
            sign_count=auth.counter,
            name=name,
        )
        s.add(key)
        await s.flush()
        return key


async def revoke(*, user_id: uuid.UUID, passkey_id: uuid.UUID) -> None:
    """Delete one of the person's passkeys: it confirms nothing any more."""
    async with admin_session() as s:
        gone = (
            await s.execute(
                delete(Passkey)
                .where(Passkey.id == passkey_id, Passkey.user_id == user_id)
                .returning(Passkey.id)
            )
        ).scalar_one_or_none()
    if gone is None:
        raise NotFoundError(MessageCode.PASSKEY_NOT_FOUND)


async def confirmation_challenge(
    *, person_id: uuid.UUID, confirmation_id: uuid.UUID, shown: str
) -> tuple[uuid.UUID, dict[str, Any]]:
    """The options the page asks the authenticator to sign with, for this
    proposal as it shows it (``shown``). Refused, saying where to register
    one, if the person has no passkey."""
    keys = await _keys(person_id)
    if not keys:
        raise ForbiddenError(MessageCode.CONFIRMATION_PASSKEY_NONE)
    row = await _issue(user_id=person_id, purpose="confirm", confirmation_id=confirmation_id)
    return row.id, authentication_options(keys, bound(row.nonce, confirmation_id, person_id, shown))


async def verify_confirmation(
    *,
    person_id: uuid.UUID,
    confirmation_id: uuid.UUID,
    shown: str,
    challenge_id: uuid.UUID | None,
    assertion: Mapping[str, Any] | None,
) -> None:
    """Refuse unless ``assertion`` is the person's passkey signing, with the
    person verified, the challenge issued for this proposal as the page
    shows it now; spend the challenge, and move the passkey's counter."""
    keys = await _keys(person_id)
    if not keys:
        raise ForbiddenError(MessageCode.CONFIRMATION_PASSKEY_NONE)
    if challenge_id is None or assertion is None:
        raise ForbiddenError(MessageCode.CONFIRMATION_PASSKEY_MISSING)
    row = await _spend(user_id=person_id, challenge_id=challenge_id, purpose="confirm")
    await verify_assertion(
        person_id=person_id,
        expected=bound(row.nonce, confirmation_id, person_id, shown),
        assertion=assertion,
        keys=keys,
    )


async def verify_assertion(
    *,
    person_id: uuid.UUID,
    expected: bytes,
    assertion: Mapping[str, Any],
    keys: list[Passkey] | None = None,
) -> None:
    """Refuse unless ``assertion`` is one of the person's passkeys signing
    ``expected``, with the person verified and from this deployment's
    origin; then move that passkey's counter. The caller binds ``expected``
    to what is being approved and spends its challenge."""
    if keys is None:
        keys = await _keys(person_id)
    if not keys:
        raise ForbiddenError(MessageCode.CONFIRMATION_PASSKEY_NONE)
    try:
        response = AuthenticationResponse.from_dict(assertion)
        cred = _server().authenticate_complete(
            _state(expected), [AttestedCredentialData(k.credential_data) for k in keys], response
        )
    except (ValueError, KeyError, TypeError) as exc:
        raise ForbiddenError(
            MessageCode.PASSKEY_ASSERTION_REFUSED, reason=str(exc) or type(exc).__name__
        ) from exc
    got = response.response.authenticator_data.counter
    async with admin_session() as s:
        key = (
            await s.execute(
                select(Passkey)
                .where(Passkey.credential_id == bytes(cred.credential_id))
                .with_for_update()
            )
        ).scalar_one()
        # A counter that does not move past the last one is a copy of the
        # key signing; an authenticator that keeps none sends 0 each time.
        if (got or key.sign_count) and got <= key.sign_count:
            raise ForbiddenError(MessageCode.PASSKEY_SIGN_COUNT, got=got, had=key.sign_count)
        key.sign_count = got
        key.last_used_at = dt.datetime.now(dt.UTC)


async def has_passkey(person_id: uuid.UUID) -> bool:
    """Whether the person registered at least one passkey."""
    return bool(await _keys(person_id))


def authentication_options(keys: list[Passkey], challenge: bytes) -> dict[str, Any]:
    """The options the browser asks the authenticator to sign ``challenge``
    with, user verification required."""
    options, _ = _server().authenticate_begin(
        [AttestedCredentialData(k.credential_data) for k in keys],
        user_verification=UserVerificationRequirement.REQUIRED,
        challenge=challenge,
    )
    public: dict[str, Any] = dict(options)["publicKey"]
    return public
