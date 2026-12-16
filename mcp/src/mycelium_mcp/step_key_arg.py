"""The ``idempotency_key`` argument of every MCP tool that writes, for an
executor's step keys (task 3aa8edfe, P3 of ADR-0121, docs/executor-contract.md).

An executor that resumes a run after a kill repeats the calls of the step it
was in. It names each call with a key derived from the task, the round, the
step and the call's index (``idempotency.StepKey``), and the hub applies the
call once: the claim is taken in the transaction of the write, and the answer
the first application gave is kept with it and returned to a repeat.

Accepted in ONE place for the whole registry, as ``worker_arg`` accepts the
worker: :class:`worker_arg.Registry` wraps every write tool, hand-written and
registry-bound alike, so a write tool added tomorrow takes the key with no
code of its own. Measured on this branch before the change: 232 write tools,
of which 53 bind a registry operation and 179 are hand-written, and 4 took a
key (the creates of task 35f3f3a9). Rejected, a claim in each service write
like those four: 228 functions each with its own request digest, and the
next write added without one.

How the claim and the write share a transaction: the wrapper opens the
call's tenant session itself and publishes it (:func:`shared_session`), and
``server._tenant``, which every tool opens exactly once (measured: 262 tools,
none twice, none committing on its own), yields that session instead of
opening a second. The wrapper claims, runs the tool, keeps its answer, and
the session commits once, so the effect and the claim commit or vanish
together. A tool that raises rolls back its claim with it: a refusal is not
an effect, and the repeat is refused again.

A free-form key keeps its meaning where a tool declares the argument itself
(``create_task``, ``create_note``, ``add_comment``, ``memory_write``: the
service's create claim). On any other write it is refused
(``idempotency.key_not_step``) rather than accepted and ignored, since a key
that changes nothing reads to its caller exactly like one that works.

What it does not cover: the REST surface, whose writes take the
``X-Mycelium-Worker`` header but no step key yet; a tool whose answer is
not JSON is kept as its JSON rendering, which is what a caller of this
transport receives anyway.
"""

from __future__ import annotations

import functools
import inspect
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from contextvars import ContextVar
from typing import Annotated, Any, cast

from pydantic import Field
from pydantic_core import to_jsonable_python
from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core.errors import UnprocessableError
from mycelium_core.i18n import MessageCode
from mycelium_core.services import idempotency

#: The argument's name, the same the creates of task 35f3f3a9 declare.
STEP_KEY_ARG = "idempotency_key"

#: Short because it is repeated on every write tool: measured over the
#: registry's input schemas, 203,520 bytes without the argument, 255,048 with
#: a 130-character description, 237,264 with this one (worker_id costs
#: about as much: 33,000).
#: The rule is stated once, in the server's instructions.
STEP_KEY_DOC = "Executor step key: task:<id>:round:<n>:step:<s>:call:<i>"

#: Arguments that are not part of what a call asks for: who calls and as
#: which worker, and the key itself.
_NOT_THE_REQUEST = frozenset({"token", "org_id", "worker_id", STEP_KEY_ARG})

_Tenant = tuple[AsyncSession, Any, Any]
_SHARED: ContextVar[_Tenant | None] = ContextVar("_STEP_KEY_SESSION", default=None)


def shared_session() -> _Tenant | None:
    """The tenant session a keyed call opened for the tool it runs, which
    ``server._tenant`` yields instead of opening another."""
    return _SHARED.get()


@asynccontextmanager
async def _call_session() -> AsyncIterator[_Tenant]:
    # Imported here: ``server`` imports this module through ``worker_arg``.
    from mycelium_mcp.server import _tenant

    async with _tenant() as tenant:
        reset = _SHARED.set(tenant)
        try:
            yield tenant
        finally:
            _SHARED.reset(reset)


def with_step_key(fn: Callable[..., Any], name: str) -> Callable[..., Any]:
    """``fn`` with a keyword-only ``idempotency_key`` that applies a step's
    call once. A tool that declares the argument keeps it, and a free-form
    key still reaches it."""
    sig = inspect.signature(fn, eval_str=True)
    own = STEP_KEY_ARG in sig.parameters
    if own:
        new_sig = sig
    else:
        param = inspect.Parameter(
            STEP_KEY_ARG,
            inspect.Parameter.KEYWORD_ONLY,
            # Empty rather than ``str | None``, for the reason ``worker_arg``
            # measured: the optional form adds a null branch to every schema.
            default="",
            annotation=Annotated[str, Field(description=STEP_KEY_DOC)],
        )
        params = list(sig.parameters.values())
        at = len(params)
        if params and params[-1].kind is inspect.Parameter.VAR_KEYWORD:
            at -= 1
        new_sig = sig.replace(parameters=[*params[:at], param, *params[at:]])
    operation = f"mcp:{name}"

    if not inspect.iscoroutinefunction(fn):
        # Every write tool is a coroutine (measured: none is not); one that
        # is not keeps its signature and takes no key.
        return fn

    @functools.wraps(fn)
    async def wrapped(*args: Any, **kwargs: Any) -> Any:
        raw = kwargs.get(STEP_KEY_ARG) or None
        if not own:
            kwargs.pop(STEP_KEY_ARG, None)
        key = idempotency.step_key(raw)
        if key is None:
            if raw is not None and not own:
                raise UnprocessableError(MessageCode.IDEMPOTENCY_KEY_NOT_STEP)
            return await fn(*args, **kwargs)
        if own:
            # The step claim is this call's; the service's create claim would
            # keep a second row for the same call, with no round to end it.
            kwargs[STEP_KEY_ARG] = None
        try:
            bound = new_sig.bind(*args, **{**kwargs, STEP_KEY_ARG: raw})
        except TypeError:
            return await fn(*args, **kwargs)  # malformed: the tool says so
        request = to_jsonable_python(
            {k: v for k, v in bound.arguments.items() if k not in _NOT_THE_REQUEST},
            fallback=str,
        )
        async with _call_session() as (session, org, user):
            claimed = await idempotency.claim_step(
                session,
                org_id=org,
                actor_id=user,
                key=key,
                operation=operation,
                request=request,
            )
            if claimed.replayed:
                return claimed.answer
            answer = await fn(*args, **kwargs)
            await idempotency.record_step(
                session, claimed, to_jsonable_python(answer, fallback=str)
            )
            return answer

    cast(Any, wrapped).__signature__ = new_sig
    wrapped.__annotations__ = {p.name: p.annotation for p in new_sig.parameters.values()} | {
        "return": new_sig.return_annotation
    }
    return wrapped


__all__ = ["STEP_KEY_ARG", "STEP_KEY_DOC", "shared_session", "with_step_key"]
