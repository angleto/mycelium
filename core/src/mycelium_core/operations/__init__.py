"""One declaration per operation, bound by REST and MCP (ADR-0068).

An operation is what the system can do, independent of how it is reached:
its id, its domain, whether it reads or writes, who may call it, the shape of
its arguments and the shape of its answer. The REST adapter and the MCP
adapter each *bind* an operation to a transport -- an HTTP verb and path, a
tool name -- and keep only what is genuinely theirs: how the caller is
authenticated, how the session is opened, how the answer is wrapped.

Everything the two surfaces used to declare twice by hand is declared here
once and read from here by both:

- the scope an operation costs (both scope maps derive their entry for a
  bound route or tool from ``access``; a hand-written entry for a bound name
  is refused at import);
- the argument model, validated once, so a malformed id is a domain error
  with a code on both surfaces instead of a traceback on one of them;
- the read model, so a field cannot exist on one surface and not the other
  by accident;
- the domain and kind ``search_tools`` and the MCP tool annotations report.

An operation reachable from one surface only says so in its declaration
(``only=`` and ``why=``), where a reviewer reads it, instead of in a list
nobody opens.
"""

from __future__ import annotations

import enum
import importlib
import inspect
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any, Literal, get_args

from pydantic import BaseModel, TypeAdapter, ValidationError
from pydantic.fields import FieldInfo
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core.errors import UnprocessableError
from mycelium_core.i18n import MessageCode
from mycelium_core.mcp_scopes import HUMAN_ONLY, VALID_SCOPE_KEYS, SurfaceGate
from mycelium_core.services import economics
from mycelium_core.services.economics import EconomicGrant


class Kind(enum.Enum):
    """What an operation does to the workspace. ``DESTRUCTIVE`` is a write
    whose effect cannot be undone from the product (a purge), not a write
    that merely removes something restorable."""

    READ = "read"
    WRITE = "write"
    DESTRUCTIVE = "destructive"


class Gate(enum.Enum):
    """Access values that are not a scope key and not ``HUMAN_ONLY``."""

    #: Callable under any scope, the empty one included: the questions a
    #: client must be able to ask before it knows what it may do.
    META = "meta"


META = Gate.META

#: A scope key, an any-of set of keys, ``HUMAN_ONLY`` or ``META``.
Access = str | frozenset[str] | SurfaceGate | Gate

Surface = Literal["rest", "mcp"]

#: Domains an operation may declare. Grows as domains move onto the
#: registry; ``search_tools`` reads a bound tool's domain from here.
DOMAINS: frozenset[str] = frozenset(
    {
        "agents",
        "annotations",
        "attention",
        "billing",
        "connections",
        "decisions",
        "garden",
        "kg",
        "memory",
        "methods",
        "notes",
        "notifications",
        "reports",
        "sessions",
        "tasks",
        "time",
        "workflows",
    }
)

#: The modules that declare operations. Importing one registers its
#: operations; :func:`load_all` imports every one, which is what a parity
#: check needs before it can say what is unbound.
OPERATION_MODULES: tuple[str, ...] = (
    "mycelium_core.operations.agents",
    "mycelium_core.operations.billing",
    "mycelium_core.operations.connections",
    "mycelium_core.operations.decisions",
    "mycelium_core.operations.escalation",
    "mycelium_core.operations.person_decisions",
    "mycelium_core.operations.garden",
    "mycelium_core.operations.kg",
    "mycelium_core.operations.memory",
    "mycelium_core.operations.methods",
    "mycelium_core.operations.notes",
    "mycelium_core.operations.notifications",
    "mycelium_core.operations.proposals",
    "mycelium_core.operations.reports",
    "mycelium_core.operations.sessions",
    "mycelium_core.operations.suggestions",
    "mycelium_core.operations.tasks",
    "mycelium_core.operations.time_entries",
    "mycelium_core.operations.today",
    "mycelium_core.operations.verification",
    "mycelium_core.operations.workflows",
)


@dataclass(frozen=True, slots=True)
class OpCtx:
    """What an operation receives from the transport that called it.

    ``actor_id`` is the user the credential acts for. ``agent_token_id`` is
    set when the credential is an agent token, on either surface, so an
    operation that records who CARRIED OUT an act can tell an assistant
    executing a person's decision from the person acting directly.

    ``scope`` is the scope list of the assistant behind the credential, or
    None when there is none: a person's session, or a token with no
    assistant bound, both of which the gate already lets through to every
    key. The gate decides whether the operation runs at all; ``scope`` is for
    an operation whose answer is assembled from several kinds of data, so it
    can leave out the parts the caller may not read (see :meth:`may`).
    ``page_bytes`` is how much of a list the caller's reader can take."""

    session: AsyncSession
    org_id: uuid.UUID
    actor_id: uuid.UUID
    project_id: uuid.UUID | None = None
    agent_token_id: uuid.UUID | None = None
    scope: frozenset[str] | None = None
    #: The bytes a page of a list may take, for a transport whose reader has
    #: a budget (MCP: ``text_window.READ_BUDGET_BYTES``); None for one that
    #: reads an answer whole (REST, which the web renders in full). An
    #: operation that lists passes it to ``text_window.page``.
    page_bytes: int | None = None

    def may(self, key: str) -> bool:
        """Whether the caller holds scope ``key``. Default-deny for a key the
        catalogue does not know, so a typo cannot read as a grant."""
        if key not in VALID_SCOPE_KEYS:
            raise ValueError(f"unknown scope key {key!r}")
        return self.scope is None or key in self.scope

    async def economic_grant(self) -> EconomicGrant | None:
        """The caller's economic grant, or ``None``: what an answer carrying
        an economic value passes to ``Economic.of`` (docs/adr/0109). The
        rule is ``services.economics``; this only asks it."""
        return await economics.grant_if_reader(
            self.session, org_id=self.org_id, actor_id=self.actor_id
        )


@dataclass(frozen=True)
class Operation:
    id: str
    domain: str
    kind: Kind
    access: Access
    params: type[BaseModel]
    result: Any
    fn: Callable[[OpCtx, Any], Awaitable[Any]]
    only: Surface | None = None
    why: str | None = None
    #: For an act reserved to a person: the objects it touches, recorded
    #: when a model proposes it and compared when the person confirms it.
    targets: tuple[Target, ...] = ()
    #: For an act reserved to a person: what refuses the act as things are
    #: now, asked before a request to run it is written, whichever way it is
    #: asked (``person_acts.write_down``), for the person who would confirm.
    #: The act asks it again when it runs. A proposal nobody could confirm
    #: promises a capability the surface does not have (task 6568cd4d meeting
    #: ADR-0109 on the integration of 2.6). What it does not cover: a refusal
    #: that comes to hold after the proposal, which the run gives.
    admit: Callable[[OpCtx, Any], Awaitable[None]] | None = None

    @property
    def doc(self) -> str:
        """The operation's description, the one text both surfaces publish."""
        return inspect.cleandoc(self.fn.__doc__ or "")

    @property
    def summary(self) -> str:
        return self.doc.strip().splitlines()[0] if self.doc.strip() else self.id

    def parse(self, raw: Mapping[str, Any]) -> BaseModel:
        """The typed arguments, or a domain error naming what is wrong.

        Raised as ``UnprocessableError`` so it reaches a REST client as a 422
        and an MCP client as ``{"error": {"code": ...}}``, the envelope every
        other refusal already uses."""
        try:
            return self.params.model_validate(dict(raw))
        except ValidationError as exc:
            detail = "; ".join(
                f"{'.'.join(str(x) for x in e['loc']) or 'arguments'}: {e['msg']}"
                for e in exc.errors(include_url=False)
            )
            raise UnprocessableError(
                MessageCode.OPERATION_INVALID_ARGUMENT, operation=self.id, detail=detail
            ) from None

    async def __call__(self, ctx: OpCtx, params: BaseModel) -> Any:
        return await self.fn(ctx, params)

    def dump(self, value: Any) -> Any:
        """The JSON shape of a result, as both surfaces serialise it."""
        return _adapter(self.result).dump_python(value, mode="json")


_ADAPTERS: dict[int, TypeAdapter[Any]] = {}


def _adapter(tp: Any) -> TypeAdapter[Any]:
    key = id(tp)
    if key not in _ADAPTERS:
        _ADAPTERS[key] = TypeAdapter(tp)
    return _ADAPTERS[key]


REGISTRY: dict[str, Operation] = {}


@dataclass(frozen=True, slots=True)
class Target:
    """An object an act reserved to a person touches, named by an argument.

    When a model proposes the act, the state of each target is recorded;
    when the person confirms it, the state is read again, and a change in
    between refuses the answer that runs it (``person_acts.run``): the person
    confirms an act on the object they were shown, not on what it became.

    ``table`` is the table the argument's ids live in, or, when the argument
    ``by`` picks the kind of object, the table for each value of ``by``. An
    argument may hold one id, a list of ids, or nothing (an optional one).
    ``field`` is an argument, or a path into one (``states.id``, the ``id`` of
    each item of ``states``, as :func:`object_paths` spells it); ``by``
    applies to an argument only."""

    table: str | Mapping[str, str]
    field: str
    by: str | None = None


def _names_an_object(annotation: Any) -> bool:
    """Whether an argument's type holds an object's id: ``uuid.UUID``, alone,
    optional or in a list."""
    if annotation is uuid.UUID:
        return True
    return any(_names_an_object(a) for a in get_args(annotation))


def models_in(annotation: Any) -> list[type[BaseModel]]:
    """The models an argument's type holds: alone, optional or in a list."""
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return [annotation]
    return [m for a in get_args(annotation) for m in models_in(a)]


class NullMeans(enum.Enum):
    """What an act does with an argument left null. A person reads the act
    before it runs: a null that removes a value must be shown as removing
    it, and a null that leaves the value as it is must not be shown at all
    (``person_acts.describe``). The two exist side by side:
    ``tasks.set_budget(seconds=None)`` removes the limit, while
    ``time.entry.update(memo=None)`` keeps the memo."""

    clears = "clears"
    keeps = "keeps"


def null(means: NullMeans) -> dict[str, Any]:
    """``json_schema_extra`` of an optional argument of a person's act."""
    return {"null": means.value}


def null_means(field: FieldInfo) -> NullMeans | None:
    """What a null does to this argument, as it declares; None when it says
    nothing (the registry refuses that for a person's act)."""
    extra = field.json_schema_extra
    raw = extra.get("null") if isinstance(extra, dict) else None
    return None if raw is None else NullMeans(raw)


def _admits_null(field: FieldInfo) -> bool:
    return type(None) in get_args(field.annotation)


def object_paths(model: type[BaseModel], prefix: str = "") -> list[str]:
    """Every place in ``model``'s arguments that holds an object's id, as a
    path: ``task_id``, or ``states.id`` for the ``id`` of each item of
    ``states``. An act reserved to a person declares every such place a
    target, so the page names the object by its title and the confirmation
    compares its state.

    The check looked at the arguments themselves until the second
    verification of task 6568cd4d: ``workflows.update`` took its states'
    ids inside ``states`` and showed each as a bare uuid, and a swap of two
    states' names was not readable."""
    out: list[str] = []
    for name, fi in model.model_fields.items():
        if _names_an_object(fi.annotation):
            out.append(prefix + name)
        for inner in models_in(fi.annotation):
            out.extend(object_paths(inner, f"{prefix}{name}."))
    return out


def _check_access(op_id: str, access: Access) -> None:
    if access is HUMAN_ONLY or access is META:
        return
    keys = access if isinstance(access, frozenset) else {access}
    unknown = sorted(str(k) for k in keys if k not in VALID_SCOPE_KEYS)
    if unknown:
        raise ValueError(f"operation {op_id}: access names unknown scope keys {unknown}")


def operation(
    op_id: str,
    *,
    domain: str,
    kind: Kind,
    access: Access,
    params: type[BaseModel],
    result: Any,
    only: Surface | None = None,
    why: str | None = None,
    targets: tuple[Target, ...] | None = None,
    admit: Callable[[OpCtx, Any], Awaitable[None]] | None = None,
) -> Callable[[Callable[[OpCtx, Any], Awaitable[Any]]], Callable[[OpCtx, Any], Awaitable[Any]]]:
    """Declare an operation. Refused at import, not at call time: an
    unknown domain or scope key, a duplicate id, a one-surface operation
    with no reason, a non-async function, a person's act that does not say
    which objects it touches or what a null does to each optional argument,
    or targets on an operation that is not one.

    An act reserved to a person (``access=HUMAN_ONLY``) is bound on MCP as
    a request the person answers in the app (``decision_requests.propose_act``):
    no MCP caller is known to be the person. It declares ``targets``, the
    empty tuple for an act that creates its object, unless it declares
    itself REST-only, as the answer itself does."""

    def register(
        fn: Callable[[OpCtx, Any], Awaitable[Any]],
    ) -> Callable[[OpCtx, Any], Awaitable[Any]]:
        if op_id in REGISTRY:
            raise ValueError(f"operation {op_id} is declared twice")
        if domain not in DOMAINS:
            raise ValueError(f"operation {op_id}: unknown domain {domain!r}")
        if not op_id.startswith(domain + "."):
            raise ValueError(f"operation {op_id}: id must start with its domain {domain!r}")
        if (only is None) != (why is None):
            raise ValueError(f"operation {op_id}: 'only' and 'why' go together")
        proposable = access is HUMAN_ONLY and only != "rest"
        if proposable and targets is None:
            raise ValueError(
                f"operation {op_id}: a person's act proposed over MCP names the objects "
                "it touches (targets=..., () for one that creates its object)"
            )
        if not proposable and targets is not None:
            raise ValueError(
                f"operation {op_id}: targets are declared by a person's act proposed over MCP"
            )
        if not proposable and admit is not None:
            raise ValueError(
                f"operation {op_id}: admit is asked of a person's act proposed over MCP"
            )
        paths = object_paths(params)
        for t in targets or ():
            known = t.field in params.model_fields or t.field in paths
            if not known or (t.by and (t.by not in params.model_fields or "." in t.field)):
                raise ValueError(f"operation {op_id}: target {t.field!r} is not an argument")
            if t.field.count(".") > 1:
                # The page shows an id inside an argument's items by its
                # title one level down only (``person_acts._render``).
                raise ValueError(f"operation {op_id}: target {t.field!r} is nested too deep")
        if proposable:
            declared = {t.field for t in targets or ()}
            unnamed = sorted(p for p in paths if p not in declared)
            if unnamed:
                raise ValueError(
                    f"operation {op_id}: the ids {unnamed} name objects the act reaches and "
                    "are not targets: the person would read a bare id, and a change to the "
                    "object would not refuse the confirmation"
                )
            silent = sorted(
                n
                for n, f in params.model_fields.items()
                if _admits_null(f) and null_means(f) is None
            )
            if silent:
                raise ValueError(
                    f"operation {op_id}: the arguments {silent} may be null and do not say "
                    "whether a null removes the value or keeps it "
                    "(json_schema_extra=null(NullMeans...)): the person would read the act "
                    "without knowing"
                )
        if not inspect.iscoroutinefunction(fn):
            raise ValueError(f"operation {op_id}: must be an async function")
        _check_access(op_id, access)
        REGISTRY[op_id] = Operation(
            id=op_id,
            domain=domain,
            kind=kind,
            access=access,
            params=params,
            result=result,
            fn=fn,
            only=only,
            why=why,
            targets=targets or (),
            admit=admit,
        )
        return fn

    return register


def get(op_id: str) -> Operation:
    load_all()
    try:
        return REGISTRY[op_id]
    except KeyError:
        raise KeyError(f"no operation {op_id!r}") from None


def load_all() -> dict[str, Operation]:
    for module in OPERATION_MODULES:
        importlib.import_module(module)
    return REGISTRY


async def executor_identity(ctx: OpCtx) -> uuid.UUID | None:
    """The AI-assistant identity behind the calling agent token, or None for
    a person's session and for a bare token with no assistant. Resolved the
    same way for both surfaces, so the audit names the same executor
    whichever door the assistant came through."""
    if ctx.agent_token_id is None:
        return None
    from mycelium_core.models.agent_token import AgentToken
    from mycelium_core.models.ai_assistant import AiAssistant
    from mycelium_core.models.identity import Identity

    row = await ctx.session.execute(
        select(Identity.id)
        .join(AiAssistant, AiAssistant.id == Identity.ai_assistant_id)
        .join(AgentToken, AgentToken.assistant_id == AiAssistant.id)
        .where(AgentToken.id == ctx.agent_token_id, Identity.org_id == ctx.org_id)
    )
    return row.scalar_one_or_none()


__all__ = [
    "DOMAINS",
    "META",
    "OPERATION_MODULES",
    "REGISTRY",
    "Access",
    "Gate",
    "Kind",
    "NullMeans",
    "OpCtx",
    "Operation",
    "Surface",
    "Target",
    "executor_identity",
    "get",
    "load_all",
    "null",
    "null_means",
    "operation",
]
