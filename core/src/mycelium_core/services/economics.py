"""Who reads the workspace's economic data (docs/adr/0100, docs/adr/0109).

One rule, and a shape of the code that makes it impossible to skip.

- **The money is the owner's.** Invoices (list, detail, lines, XML, PDF,
  notifications, credit notes), issuer profiles and their counters, the
  credit balance and its ledger, the LLM usage and the autonomous spend, the
  rate cards, the payment connectors' events and their dry runs, the rates of
  clients and of time entries, budgets: read only by the owner. Anyone else
  gets ``economics.owner_only``: a refusal with a code, never an empty list
  that reads as "there is nothing", never a 500.
- **Time is the person's.** An owner reads every person's time entries; anyone
  else reads their own hours, and only their own. Another person's single
  entry is answered as a missing one, so its existence does not leak.

The shape (docs/adr/0109). Economic data is reachable only through an
:class:`EconomicGrant`, and the grant is issued here and nowhere else:

- every loader that reads economic rows takes ``grant`` as a required
  argument, so a function that serves them cannot be written without asking
  for one first, and asking is the check. The refusal therefore always comes
  before any lookup: no state of a row can leak through a different error;
- a value embedded in an answer that is not itself economic (a client's
  hourly rate on the client card, a time entry's rate, a workspace's spending
  cap) is typed :class:`Economic`, which is built only from a grant or as
  withheld, and serialises to ``null`` when withheld. A schema field typed
  ``Economic[...]`` refuses a bare value at validation, so a new endpoint that
  forgets the check fails on its first request instead of leaking.

``system_grant`` is the server's own composition (the worker, metering, the
payment pipeline): it carries a purpose, and the surfaces (routers, MCP, CLI,
operations) never call it, which ``core/tests/test_economic_shape.py``
checks along with the rest of the shape.

The role is the one the request ACTS as (``rbac.acting_role``): the "act as"
lever of the web app and the CLI can lower it, never raise it, and a platform
admin in admin mode acts as owner. The workspace role ``admin`` counts as
owner here until task bfa6d24a merges the two.

What this does not protect: it decides who reads through the services. It is
not row-level security, so SQL written outside these services reads whatever
RLS lets the workspace read; the shape test refuses an economic model
imported by a module that is not one of these services.
"""

from __future__ import annotations

import uuid
from typing import Any, final, get_args

from pydantic import GetCoreSchemaHandler, GetJsonSchemaHandler
from pydantic.json_schema import JsonSchemaValue
from pydantic_core import core_schema
from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core.errors import ForbiddenError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.membership import Role
from mycelium_core.services import caller as caller_svc
from mycelium_core.services.rbac import acting_role

# The roles that read all of it. ``admin`` is here until task bfa6d24a folds
# it into ``owner``; ``member`` and ``guest`` read their own hours and nothing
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

# The key that mints a grant. Module-private: the shape test refuses any
# reference to it, and to the grant's constructor, outside this module.
_MINT = object()


@final
class EconomicGrant:
    """The capability to read one workspace's economic data.

    Issued by :func:`require_owner` and :func:`grant_if_reader` after the
    check, and by :func:`system_grant` to the server's own composition.
    ``basis`` says which: ``"reader"`` or the system purpose."""

    __slots__ = ("basis", "org_id")

    def __init__(self, *, key: object, org_id: uuid.UUID, basis: str) -> None:
        if key is not _MINT:
            raise TypeError("an EconomicGrant is issued by services.economics only")
        self.org_id = org_id
        self.basis = basis

    def covers(self, org_id: uuid.UUID) -> None:
        """Refuse a grant used on another workspace's rows. RLS already
        scopes every read to the session's workspace; this makes a grant
        carried across workspaces an error rather than an assumption."""
        if org_id != self.org_id:
            raise ForbiddenError(MessageCode.ECONOMICS_OWNER_ONLY, role="other-workspace")

    def __repr__(self) -> str:
        return f"EconomicGrant(org_id={self.org_id}, basis={self.basis!r})"


async def _reads_all(
    session: AsyncSession, *, org_id: uuid.UUID, actor_id: uuid.UUID
) -> Role | None:
    """``None`` when the caller reads all of it, else the role that does not."""
    if (await caller_svc.actor_kind(session)) in _WORKSPACE_PRINCIPALS:
        return None
    role = await acting_role(session, org_id, actor_id)
    return None if role in _READS_ALL else role


async def reads_all(session: AsyncSession, *, org_id: uuid.UUID, actor_id: uuid.UUID) -> bool:
    """Whether the caller reads every person's economic data. What ``GET
    /workspaces/me`` publishes as the caller's economic capability, so the
    web app reads it rather than deducing it from the role."""
    return await _reads_all(session, org_id=org_id, actor_id=actor_id) is None


async def require_owner(
    session: AsyncSession, *, org_id: uuid.UUID, actor_id: uuid.UUID
) -> EconomicGrant:
    """The grant, or ``economics.owner_only``: the gate of every invoice,
    issuer, balance, ledger, usage, rate-card, payment-connector and budget
    read, and of the writes whose answer is one of them."""
    refused = await _reads_all(session, org_id=org_id, actor_id=actor_id)
    if refused is not None:
        raise ForbiddenError(MessageCode.ECONOMICS_OWNER_ONLY, role=refused.value)
    return EconomicGrant(key=_MINT, org_id=org_id, basis="reader")


async def grant_if_reader(
    session: AsyncSession, *, org_id: uuid.UUID, actor_id: uuid.UUID
) -> EconomicGrant | None:
    """The grant when the caller reads economic data, else ``None``: for an
    answer that is not economic but carries an economic value, which it
    withholds (:meth:`Economic.of`) instead of refusing the whole answer."""
    if await _reads_all(session, org_id=org_id, actor_id=actor_id) is not None:
        return None
    return EconomicGrant(key=_MINT, org_id=org_id, basis="reader")


def system_grant(org_id: uuid.UUID, *, purpose: str) -> EconomicGrant:
    """A grant for the server's own composition, never for an answer to a
    caller: the worker's budget check, metering, the payment pipeline that
    reads the invoice it emitted, the timer returning the entry it wrote.
    The shape test refuses it in any router, MCP module, CLI or operation."""
    if not purpose:
        raise ValueError("a system grant names its purpose")
    return EconomicGrant(key=_MINT, org_id=org_id, basis=f"system:{purpose}")


#: The economic inputs of entities that are not economic as a whole, by
#: entity (docs/adr/0109, D5 closed on 2026-12-08: the owner's to read and
#: to write). A write that names one of them needs the grant; the other
#: fields of the same entity stay a member's to write. The write sweep
#: (``api/tests/test_economic_writes.py``) reads these sets, and the shape
#: test checks every request schema that carries one of these names.
ECONOMIC_INPUTS: dict[str, frozenset[str]] = {
    "task": frozenset({"monetary_cost", "budget_id"}),
    "task_budget": frozenset({"tokens", "credits"}),
    "project": frozenset({"budget"}),
    "client": frozenset({"hourly_rate", "agent_hourly_rate", "payment_iban"}),
    "executor": frozenset({"credit_budget", "credit_rate_per_hour"}),
}


async def grant_to_write(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    entity: str,
    written: object,
    grant: EconomicGrant | None = None,
) -> EconomicGrant | None:
    """Ask for the grant when a write names an economic input of
    ``entity``; called first in the write, before anything is read, so the
    refusal (``economics.owner_only``) is the same whatever the target's
    state or existence.

    ``written`` is the set of names the caller sent (a mapping's keys, or
    any iterable of names). A name that is ABSENT is not a write. A name
    that is PRESENT is a write whatever its value, the stored one included:
    accepting an unchanged value and refusing a changed one would let a
    non-owner find the value by trying, which is reading it.

    ``grant`` is for the server's own composition (a recurring task copying
    its template): a ``system_grant`` that says so. Without it the grant is
    the caller's, as for a read."""
    names = set(written)  # type: ignore[call-overload]
    if not ECONOMIC_INPUTS[entity] & names:
        return grant
    if grant is None:
        grant = await require_owner(session, org_id=org_id, actor_id=actor_id)
    grant.covers(org_id)
    return grant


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


def reveal_str(grant: EconomicGrant | None, value: object) -> str | None:
    """An economic value for an answer built as a plain mapping (the MCP
    tools that return dicts): its text with a grant, ``None`` without one or
    when there is no value. The shape test requires every economic attribute
    a surface reads to pass through here or through :meth:`Economic.of`."""
    if grant is None or value is None:
        return None
    return str(value)


@final
class Economic[T]:
    """An economic value inside an answer that is not itself economic.

    Built only by :meth:`of`, from a grant (shown) or from ``None``
    (withheld); serialised as the value or as ``null``. A pydantic field
    typed ``Economic[X]`` accepts nothing else, so a bare ``Decimal`` put in
    it fails validation where it is written, and ``from_attributes`` over a
    row fails the same way: the check cannot be forgotten silently. In the
    published schema the field is ``X | null`` marked ``x-economic``, which
    is how the surface sweep finds every one of them."""

    __slots__ = ("_shown", "_value")

    def __init__(self, *, key: object, value: T | None, shown: bool) -> None:
        if key is not _MINT:
            raise TypeError("an Economic value is built by Economic.of only")
        self._value = value
        self._shown = shown

    @classmethod
    def of(cls, grant: EconomicGrant | None, value: T | None) -> Economic[T]:
        if grant is None:
            return cls(key=_MINT, value=None, shown=False)
        return cls(key=_MINT, value=value, shown=True)

    @property
    def shown(self) -> bool:
        return self._shown

    def serialised(self) -> T | None:
        return self._value if self._shown else None

    def __eq__(self, other: object) -> bool:
        return (
            isinstance(other, Economic)
            and other._shown == self._shown
            and other._value == self._value
        )

    def __hash__(self) -> int:
        return hash((self._shown, self._value))

    def __repr__(self) -> str:
        return f"Economic({self._value!r})" if self._shown else "Economic(<withheld>)"

    @classmethod
    def __get_pydantic_core_schema__(
        cls, source: Any, handler: GetCoreSchemaHandler
    ) -> core_schema.CoreSchema:
        args = get_args(source)
        inner = handler.generate_schema(args[0] if args else Any)
        nullable = core_schema.nullable_schema(inner)

        def _validate(v: Any) -> Economic[Any]:
            if isinstance(v, Economic):
                return v
            raise ValueError(
                "an economic field takes Economic.of(grant, value), never a bare value"
            )

        return core_schema.no_info_plain_validator_function(
            _validate,
            json_schema_input_schema=nullable,
            serialization=core_schema.plain_serializer_function_ser_schema(
                lambda v: v.serialised(), return_schema=nullable
            ),
        )

    @classmethod
    def __get_pydantic_json_schema__(
        cls, schema: core_schema.CoreSchema, handler: GetJsonSchemaHandler
    ) -> JsonSchemaValue:
        out = handler(schema)
        out = handler.resolve_ref_schema(out) if "$ref" in out and len(out) == 1 else out
        return {**out, "x-economic": True}


__all__ = [
    "ECONOMIC_INPUTS",
    "Economic",
    "EconomicGrant",
    "grant_if_reader",
    "grant_to_write",
    "reads_all",
    "require_owner",
    "reveal_str",
    "system_grant",
    "time_owner_filter",
]
