"""Who reads the workspace's economic data (docs/adr/0100, task 2d7930d4).

One rule, asked here by every service that serves economic data, so the web
app, REST, MCP and the CLI give the same answer: no router and no tool decides
it on its own.

- **The money is the owner's.** Invoices (list, detail, lines, XML, PDF,
  notifications), issuer profiles and their counters, the credit balance and
  its ledger, the LLM usage and the rate cards are read only by the owner.
  Anyone else gets ``economics.owner_only``: a refusal with a code, never an
  empty list that reads as "there is nothing", never a 500.
- **Time is the person's.** An owner reads every person's time entries; anyone
  else reads their own, and only their own: lists, a single entry, the CSV
  and every report computed from them. Asking for another person's entries
  by ``user_id`` is refused with ``time_entry.own_only``; another person's
  single entry is answered as a missing one, so its existence does not leak.

The role is the one the request ACTS as (``rbac.acting_role``): the "act as"
lever of the web app and the CLI can lower it, never raise it, and a platform
admin in admin mode acts as owner. The workspace role ``admin`` counts as
owner here: it is to be merged into owner (task bfa6d24a), and until then
refusing it would take the money away from the person who administers the
workspace. The general theory (roles, rates per person, what an aggregate
lets one deduce) is task 7e5c2407, note b10217e4; budgets and the cost per
minute of a project are left to it (question D5 there).

What this does not protect: it decides who reads through the services. It is
not row-level security, so a new query written outside these services reads
whatever RLS lets the workspace read, which is everything in the workspace.
``core/tests/test_economic_reads_surface.py`` checks that no router and no MCP
tool calls the unchecked loaders the services keep for their own composition.
"""

from __future__ import annotations

import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core.errors import ForbiddenError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.membership import Role
from mycelium_core.services import caller as caller_svc
from mycelium_core.services.rbac import acting_role

# The roles that read all of it. ``admin`` is here until task bfa6d24a folds
# it into ``owner``; ``member`` and ``guest`` read their own time and nothing
# else.
_READS_ALL = frozenset({Role.owner, Role.admin})

# Credentials of the workspace rather than of a person: an issuer API key and
# a payment connector. Each was set up by an owner, is confined to one issuer
# profile by its own checks (the key's permission list on the public invoice
# API, the connector's configuration), and runs with the role pinned to
# ``member`` because it has no membership of its own. Reading and writing the
# invoices of its issuer is what it exists for, so the owner's rule admits it
# by its kind; a person's credential is never one of these kinds.
_WORKSPACE_PRINCIPALS = frozenset({"issuer_api_key", "payment_connector"})


async def reads_all(session: AsyncSession, *, org_id: uuid.UUID, actor_id: uuid.UUID) -> bool:
    """Whether the caller reads every person's economic data."""
    if (await caller_svc.actor_kind(session)) in _WORKSPACE_PRINCIPALS:
        return True
    return await acting_role(session, org_id, actor_id) in _READS_ALL


async def require_owner(session: AsyncSession, *, org_id: uuid.UUID, actor_id: uuid.UUID) -> None:
    """Refuse anyone but the owner: the gate of every invoice, issuer,
    balance, ledger, usage and rate-card read, and of the invoice writes,
    whose answer is the invoice itself."""
    if (await caller_svc.actor_kind(session)) in _WORKSPACE_PRINCIPALS:
        return
    role = await acting_role(session, org_id, actor_id)
    if role not in _READS_ALL:
        raise ForbiddenError(MessageCode.ECONOMICS_OWNER_ONLY, role=role.value)


async def time_owner_filter(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    user_id: uuid.UUID | None = None,
) -> uuid.UUID | None:
    """The person whose time entries the caller may read, given the
    ``user_id`` it asked for: ``None`` means every person's.

    An owner gets back what it asked for. Anyone else gets back itself, and
    asking for somebody else is refused rather than quietly answered with
    the caller's own entries, which would look like the other person's."""
    if await reads_all(session, org_id=org_id, actor_id=actor_id):
        return user_id
    if user_id is not None and user_id != actor_id:
        raise ForbiddenError(MessageCode.TIME_ENTRY_OWN_ONLY)
    return actor_id


__all__ = ["reads_all", "require_owner", "time_owner_filter"]
