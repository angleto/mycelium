"""The credentials with which a person's machines read their methods.

A machine asks for the active release with a credential of its own, which
reads that and nothing else: not a note, not a task, not a workspace's name.
It is the person's and names no workspace, and it is given to a machine by the
person through the device ceremony (``device_authorization``).

Whether one is good is decided by the database on every read (migration 0141,
``method_person``): :func:`person_of` only turns "no person" into a refusal.
No interface returns a digest of one, and the raw value leaves once.
"""

from __future__ import annotations

import datetime
import hashlib
import secrets
import uuid
from dataclasses import dataclass
from typing import Final

from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core.config import get_settings
from mycelium_core.db import deadline
from mycelium_core.errors import AuthError, NotFoundError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.methods import MethodCredential

RAW_PREFIX: Final = "mycelium_mth_"
#: The name a machine gives itself, shown to its person.
NAME_MAX: Final = 120


def is_machine_token(raw: str) -> bool:
    return raw.startswith(RAW_PREFIX)


def digest(raw: str) -> bytes:
    return hashlib.sha256(raw.encode()).digest()


@dataclass(frozen=True, slots=True)
class Registered:
    raw: str
    credential: MethodCredential


async def register(session: AsyncSession, *, person_id: uuid.UUID, machine: str) -> Registered:
    """A credential for a machine of the person this session is of."""
    raw = RAW_PREFIX + secrets.token_urlsafe(32)
    credential = MethodCredential(
        id=uuid.uuid4(),
        person_id=person_id,
        machine=machine[:NAME_MAX],
        token_sha256=digest(raw),
        expires_at=await deadline(
            session, datetime.timedelta(days=get_settings().method_machine_ttl_days)
        ),
    )
    session.add(credential)
    await session.flush()
    return Registered(raw, credential)


async def mine(session: AsyncSession) -> list[MethodCredential]:
    """The person's machines, the one heard last first; a revoked one is gone
    from the list."""
    return list(
        (
            await session.execute(
                select(MethodCredential)
                .where(MethodCredential.revoked_at.is_(None))
                .order_by(
                    MethodCredential.last_asked_at.desc().nulls_last(),
                    MethodCredential.created_at.desc(),
                )
            )
        ).scalars()
    )


async def revoke(session: AsyncSession, *, machine_id: uuid.UUID) -> None:
    gone = (
        await session.execute(
            update(MethodCredential)
            .where(MethodCredential.id == machine_id, MethodCredential.revoked_at.is_(None))
            .values(revoked_at=func.now())
            .returning(MethodCredential.id)
        )
    ).scalar_one_or_none()
    if gone is None:
        raise NotFoundError(MessageCode.METHODS_MACHINE_NOT_FOUND)


async def person_of(session: AsyncSession) -> uuid.UUID:
    """The person a machine's session answers for, or a refusal: unknown,
    expired and revoked read alike."""
    person: uuid.UUID | None = (await session.execute(text("SELECT method_person()"))).scalar_one()
    if person is None:
        raise AuthError(MessageCode.METHODS_NO_PERSON)
    return person


async def heard(session: AsyncSession, *, served_sha256: str | None) -> None:
    """The machine of this session asked now, and was given this release or
    none. That it was applied is not known here."""
    values = {"last_asked_at": func.now()}
    await session.execute(
        update(MethodCredential)
        .where(
            MethodCredential.token_sha256
            == func.decode(func.current_setting("app.current_method_token"), "hex")
        )
        .values(**values, last_served_sha256=served_sha256)
        .execution_options(synchronize_session=False)
    )
