"""A personal workspace: one person's own, and nobody else's (docs/adr/0101).

A workspace its owner marks personal is read by nobody else: an option a
person chooses for their personal data, not the place every personal datum
must go (that is the project the person names, ADR-0101 as amended). The
workspace is already the reading boundary row-level security draws on every
table, so what makes it personal is two rules on who may come in:

- its owner is its only member, people and guests alike;
- an ``account``-bound credential, which follows its holder into every
  workspace they belong to, does not reach it. A credential minted for the
  personal workspace itself, or an OAuth grant consented in it, does: that
  is how the owner's own connector reaches their own data.

Both rules are the database's (migration 0059): the membership and
workspace triggers, and ``credential_reaches_workspace`` asked by
``tenant_session``. What this module adds is the clean refusal before the
database has to give its own, so a caller gets a ``MessageCode`` it can show
rather than a failed statement. Marking and unmarking is
``auth.set_workspace_personal``, beside the rest of the workspace's
lifecycle. This module depends on the models only, so the services that
mint credentials and add members can ask it without a cycle.
"""

from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core.errors import DomainError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.organization import Organization


async def personal_owner(session: AsyncSession, org_id: uuid.UUID) -> uuid.UUID | None:
    """The person whose personal workspace this is, or None.

    Read in the caller's TENANT session for ``org_id``. ``organizations`` is
    under forced row-level security, so the same read from another tenant
    sees no row at all; ``one()`` makes that an internal fault rather than
    the answer "not personal", which is the reading that would let an
    account-wide credential be minted where it must not be."""
    return (
        await session.execute(
            select(Organization.personal_owner_id).where(Organization.id == org_id)
        )
    ).scalar_one()


async def refuse_member(session: AsyncSession, *, org_id: uuid.UUID, user_id: uuid.UUID) -> None:
    """Refuse a membership for anyone but the owner of a personal workspace."""
    owner = await personal_owner(session, org_id)
    if owner is not None and owner != user_id:
        raise DomainError(MessageCode.WORKSPACE_PERSONAL_MEMBERS_REFUSED)


async def refuse_account_credential(session: AsyncSession, *, org_id: uuid.UUID) -> None:
    """Refuse to mint, or to approve the minting of, an account-wide
    credential from inside a personal workspace.

    Such a credential would be refused at this workspace's door on every
    request (``credential_reaches_workspace``); its home being the personal
    workspace would only make it a secret that names a place it cannot go,
    and on MCP, where the home IS the tenant, a credential that works
    nowhere."""
    if await personal_owner(session, org_id) is not None:
        raise DomainError(MessageCode.AGENT_ACCOUNT_BINDING_PERSONAL)


__all__ = [
    "personal_owner",
    "refuse_account_credential",
    "refuse_member",
]
