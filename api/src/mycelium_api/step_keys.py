"""An executor's step key on the REST surface (task 3aa8edfe, P3 of ADR-0121,
docs/executor-contract.md): a write sent with ``Idempotency-Key:
task:<id>:round:<n>:step:<s>:call:<i>`` applies once, and a repeat answers
the first answer.

The rule is core's (``services.idempotency.claim_step`` and ``record_step``),
the one the MCP transport applies; this module only carries the call into it
and the answer out of it, in two halves that meet in the request:

1. :class:`StepKeyRoute`, the route class of every router, reads the header
   before anything runs, refuses a key the route cannot take, and publishes
   what the claim needs (the key, the operation, the request's path, query
   and media type) as a :class:`PendingStep`. After the endpoint it keeps the
   endpoint's response and the digest of the body with the claim, and on a
   repeat it answers the stored response instead of running the endpoint,
   once the repeat's body has the same digest.
2. :func:`claim_pending_step`, called by ``deps._tenant_scope`` in the
   workspace session it opened, takes the claim in that session: possession,
   round and claim come before the endpoint runs, and the claim, the effect
   and the kept response commit together.

Why the response can be kept inside the transaction: the workspace session
is a dependency with ``yield`` and ``scope="function"``, and FastAPI 0.136
exits such a dependency after the route handler returns, which is after the
route class's wrapper returns (``fastapi.routing.request_response``: the
function-scope exit stack wraps the ``await f(request)`` that is the
wrapper). Measured in ``api/tests/test_rest_step_keys.py``: a failure while
keeping the response rolls the endpoint's effect back with it.

Why a route class and not a middleware: a middleware runs outside the
dependency's exit stack, after the session committed, so the effect and the
kept answer would be two transactions. Why the claim is in the session's
opening and not in a dependency of the route class: a route dependency is
resolved before the endpoint's own and would open a second session.

Why the body is digested as it passes and not before the claim: measured
on the upload routes, ``POST /attachments/stream`` hands ``request.stream()``
to the object store chunk by chunk, up to ``attachment_stream_max_bytes``
(512 MiB), and inserts the attachment row in the workspace session after the
last chunk, so the claim (taken when that session opens) and the row are one
transaction while the body is never whole in memory. Reading the body to
digest it before the claim would hold the whole upload in memory, which is
what that route exists not to do; refusing a key above a bound, the first
version of this module, left a retried upload making a second attachment.
So the claim is taken on what is known before the body (the request's head),
:class:`_BodyDigest` digests the body through the request's ``receive`` while
the endpoint reads it, and the digest is kept with the answer
(``idempotency.record_step``). A repeat reads its own body to the end and is
answered only if the digests match (``idempotency.step_answer``); nothing of
it is stored. The multipart routes are digested by their parts (name, file
name, type, content), because a client draws a new boundary for every send:
measured with httpx, a byte digest refused the second send of the same file
(``test_a_repeated_buffered_upload_applies_once``). A JSON body, on a route
FastAPI reads one for, is digested by its value in core's canonical form
(``idempotency.json_body_digest``), the form MCP's arguments are compared in,
so a resend with its keys reordered or its text reindented is the same
request.

What it does not cover:

- of the response, the status, the body and the headers are kept, except
  ``content-length`` (recomputed) and ``set-cookie`` (a credential is not
  kept in a row); background tasks of the first answer are not run again;
- a capability token (``mycelium_cap_``) takes no step key: whoever holds
  the URL is not the session, as for ``X-Mycelium-Worker``.

A repeat sent while the first application still streams is 409 at once and
gives its connection back (``claim_step``, where the choice is written).
"""

from __future__ import annotations

import base64
import hashlib
import json
import uuid
from collections.abc import Callable, Coroutine, Iterator
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

from fastapi import params
from fastapi.dependencies.models import Dependant
from fastapi.routing import APIRoute
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.datastructures import Headers, UploadFile
from starlette.requests import ClientDisconnect, Request
from starlette.responses import Response
from starlette.types import Message, Receive, Scope, Send

from mycelium_core.errors import UnprocessableError
from mycelium_core.i18n import MessageCode
from mycelium_core.services import idempotency

#: The header, the same a client's create key travels in (and the MCP
#: argument's name): a value starting with ``task:`` is a step key.
STEP_KEY_HEADER = "Idempotency-Key"

#: Methods that change nothing take no key, as MCP's read tools do not.
_SAFE = frozenset({"GET", "HEAD", "OPTIONS"})

#: Response headers not kept with a step's answer: the length is the
#: replayed body's own, and a cookie may carry a credential.
_NOT_KEPT = frozenset({b"content-length", b"set-cookie"})


#: Where :meth:`StepKeyRoute.handle` leaves the request's :class:`_BodyDigest`
#: for the wrapper: the scope is the one dict both see for the request.
_BODY_DIGEST = "mycelium.step_body_digest"

#: How much of a parsed multipart file is read at a time to digest it.
_PART_CHUNK = 1024 * 1024


class _BodyDigest:
    """The request's ``receive``, digesting the body's bytes as they pass to
    whoever reads them (module docstring)."""

    def __init__(self, receive: Receive) -> None:
        self._receive = receive
        self._sha = hashlib.sha256()
        self._done = False

    async def __call__(self) -> Message:
        message = await self._receive()
        if message["type"] == "http.request" and not self._done:
            self._sha.update(message.get("body", b""))
            self._done = not message.get("more_body", False)
        return message

    async def hexdigest(self) -> str:
        """The digest of the whole body, reading what the endpoint left."""
        while not self._done:
            if (await self())["type"] == "http.disconnect":
                raise ClientDisconnect
        return self._sha.hexdigest()


@dataclass(slots=True)
class PendingStep:
    """A step key the route accepted, waiting for the workspace session that
    claims it; then the claim and the session it lives in."""

    key: idempotency.StepKey
    operation: str
    request: dict[str, Any]
    claimed: idempotency.StepClaim | None = None
    session: AsyncSession | None = field(default=None, repr=False)


class StepReplayed(Exception):
    """Raised in the session's opening on a repeat, so nothing runs; the
    route class answers the claim's answer once the body matches."""

    def __init__(self, claimed: idempotency.StepClaim) -> None:
        super().__init__("step replayed")
        self.claimed = claimed


_PENDING: ContextVar[PendingStep | None] = ContextVar("_REST_STEP_KEY", default=None)


async def claim_pending_step(
    session: AsyncSession, *, org_id: uuid.UUID, actor_id: uuid.UUID
) -> None:
    """Claim the request's step key in the workspace session ``session``,
    if it carries one. On a repeat this raises :class:`StepReplayed` and the
    session rolls back with nothing applied."""
    pending = _PENDING.get()
    if pending is None:
        return
    if pending.claimed is not None:
        # One step-keyed request, one session: a second would wait on the
        # first's uncommitted claim, which only this request can commit.
        raise RuntimeError("a step-keyed request opened two workspace sessions")
    claimed = await idempotency.claim_step(
        session,
        org_id=org_id,
        actor_id=actor_id,
        key=pending.key,
        operation=pending.operation,
        request=pending.request,
    )
    if claimed.replayed:
        raise StepReplayed(claimed)
    pending.claimed, pending.session = claimed, session


def refuse_pending_step() -> None:
    """For a session the step key cannot be claimed in (a capability
    token's): refuse the write before it runs."""
    if _PENDING.get() is not None:
        raise UnprocessableError(MessageCode.IDEMPOTENCY_STEP_KEY_NOT_TAKEN)


def _media_type(request: Request) -> str | None:
    """The request's media type, without its parameters: a multipart
    boundary is drawn anew for every send of the same request."""
    raw = request.headers.get("content-type")
    return raw.split(";", 1)[0].strip().lower() if raw else None


def _request_head(request: Request) -> dict[str, Any]:
    """What a repeat must equal before its body is read: the path's
    parameters, the query string and the body's media type."""
    return {
        "path": {k: str(v) for k, v in request.path_params.items()},
        "query": sorted(request.query_params.multi_items()),
        "media_type": _media_type(request),
    }


async def _body_digest(request: Request, body: _BodyDigest, *, json_body: bool) -> str:
    """The digest a repeat's body must equal: of a JSON body's value, on a
    route FastAPI reads a JSON body for (it holds the whole body already, and
    core gives the one canonical form); of a multipart form's parts (module
    docstring), read from the form FastAPI parsed for the endpoint, or
    parsed here if the endpoint read none; of the bytes otherwise."""
    if json_body:
        await body.hexdigest()
        raw = await request.body()
        return idempotency.json_body_digest(json.loads(raw) if raw else None)
    if _media_type(request) != "multipart/form-data":
        return "bytes:" + await body.hexdigest()
    sha = hashlib.sha256()
    for name, value in (await request.form()).multi_items():
        if isinstance(value, UploadFile):
            part = hashlib.sha256()
            await value.seek(0)
            while chunk := await value.read(_PART_CHUNK):
                part.update(chunk)
            await value.seek(0)
            item = [name, value.filename, value.content_type, part.hexdigest()]
        else:
            item = [name, None, None, hashlib.sha256(value.encode("utf-8")).hexdigest()]
        sha.update(json.dumps(item).encode("utf-8") + b"\n")
    await body.hexdigest()
    return "parts:" + sha.hexdigest()


def _keep(response: Response) -> dict[str, Any]:
    """The response as a step's answer: JSON in the store, and enough to
    answer the same bytes again."""
    if not hasattr(response, "body"):
        # A streamed answer has no body to keep; raising rolls the write back.
        raise RuntimeError("a step-keyed write answered with a stream")
    raw = bytes(response.body)
    kept: dict[str, Any] = {
        "status": response.status_code,
        "headers": [
            [k.decode("latin-1"), v.decode("latin-1")]
            for k, v in response.raw_headers
            if k.lower() not in _NOT_KEPT
        ],
    }
    try:
        kept["text"] = raw.decode("utf-8")
    except UnicodeDecodeError:
        kept["base64"] = base64.b64encode(raw).decode("ascii")
    return kept


def _answer(kept: dict[str, Any]) -> Response:
    raw = (
        kept["text"].encode("utf-8") if "text" in kept else base64.b64decode(kept.get("base64", ""))
    )
    response = Response(content=raw, status_code=int(kept["status"]))
    response.raw_headers = [
        *((k.encode("latin-1"), v.encode("latin-1")) for k, v in kept["headers"]),
        (b"content-length", str(len(raw)).encode("latin-1")),
    ]
    return response


Handler = Callable[[Request], Coroutine[Any, Any, Response]]


def step_keyed(
    handler: Handler,
    *,
    path: str,
    takes_step_key: bool,
    takes_client_key: bool,
    json_body: bool,
) -> Handler:
    """``handler`` applying a step key once. ``path``: the route's template,
    which with the method names the operation; ``takes_step_key``: the route
    opens a workspace session, where the claim is taken; ``takes_client_key``:
    the route declares the header itself, for a client's create key;
    ``json_body``: FastAPI reads the route's body as JSON."""

    async def wrapped(request: Request) -> Response:
        raw = request.headers.get(STEP_KEY_HEADER) or None
        key = idempotency.step_key(raw)
        if key is None:
            if raw is not None and takes_step_key and not takes_client_key:
                # Accepted and ignored would read like a key that works.
                raise UnprocessableError(MessageCode.IDEMPOTENCY_KEY_NOT_STEP)
            return await handler(request)
        if request.method in _SAFE or not takes_step_key:
            raise UnprocessableError(MessageCode.IDEMPOTENCY_STEP_KEY_NOT_TAKEN)
        body = request.scope.get(_BODY_DIGEST)
        if not isinstance(body, _BodyDigest):
            raise RuntimeError("a step-keyed request reached the endpoint undigested")
        operation = f"rest:{request.method} {path}"
        pending = PendingStep(key, operation, _request_head(request))
        reset = _PENDING.set(pending)
        try:
            try:
                response = await handler(request)
            except StepReplayed as replay:
                digest = await _body_digest(request, body, json_body=json_body)
                return _answer(idempotency.step_answer(replay.claimed, body=digest))
            if pending.claimed is None or pending.session is None:
                raise RuntimeError("a step key reached a write no session claimed")
            await idempotency.record_step(
                pending.session,
                pending.claimed,
                _keep(response),
                body=await _body_digest(request, body, json_body=json_body),
            )
            return response
        finally:
            _PENDING.reset(reset)

    return wrapped


#: The attribute a dependency carries when it opens the workspace session
#: (``deps._tenant_scope``) that claims a step key: set by
#: :func:`opens_workspace_session`.
_OPENS_SESSION = "__opens_workspace_session__"


def opens_workspace_session[F: Callable[..., Any]](fn: F) -> F:
    """Mark a dependency that opens the workspace session through
    ``deps._tenant_scope``, so a route depending on it takes step keys."""
    setattr(fn, _OPENS_SESSION, True)
    return fn


def _dependants(d: Dependant) -> Iterator[Dependant]:
    yield d
    for sub in d.dependencies:
        yield from _dependants(sub)


class StepKeyRoute(APIRoute):
    """The route class of every router: a step key in ``Idempotency-Key``
    applies the write once (module docstring). A route whose dependencies
    open no workspace session (sign-in, the public invoice API, webhooks)
    refuses a step key; one that declares the header itself keeps a
    client's free-form key."""

    async def handle(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Digest the body of a step-keyed request as it is received: the
        request the endpoint reads is built on this ``receive``."""
        raw = Headers(scope=scope).get(STEP_KEY_HEADER)
        if raw is not None and raw.startswith(idempotency.STEP_KEY_PREFIX):
            body = _BodyDigest(receive)
            scope[_BODY_DIGEST] = body
            receive = body
        await super().handle(scope, receive, send)

    def get_route_handler(self) -> Handler:
        tree = list(_dependants(self.dependant))
        return step_keyed(
            super().get_route_handler(),
            path=self.path_format,
            takes_step_key=any(getattr(d.call, _OPENS_SESSION, False) for d in tree),
            takes_client_key=any(
                p.alias.lower() == STEP_KEY_HEADER.lower() for d in tree for p in d.header_params
            ),
            json_body=self.body_field is not None
            and not isinstance(self.body_field.field_info, params.Form),
        )


__all__ = [
    "STEP_KEY_HEADER",
    "PendingStep",
    "StepKeyRoute",
    "StepReplayed",
    "claim_pending_step",
    "opens_workspace_session",
    "refuse_pending_step",
    "step_keyed",
]
