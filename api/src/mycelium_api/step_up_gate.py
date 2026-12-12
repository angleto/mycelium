"""Hold a person's reserved act until their passkey signs for it (task
6568cd4d, docs/adr/0112, ``mycelium_core.services.step_up``).

Two pieces, one rule:

- :func:`step_up_gate`, an application-level dependency after the agent
  gate. On a person's write it keeps the request as an act; if the request
  names an approved step-up whose act is this one, it spends it and marks
  the request approved; a route reserved to a person whose request is not
  approved is refused here, before its handler runs.
- :func:`step_up_refused`, the handler of :class:`StepUpRequired`, wherever
  it was raised (here, or in a service that reserves an act to a person).
  It holds the act and answers 403 with the step-up's id, the link where
  the person approves it and the options their authenticator signs with.

An agent credential never gets here: the agent gate refuses it every
HUMAN_ONLY route, and a service refuses it a reserved act before asking for
a step-up. A capability is an agent's or a person's grant of one action,
checked where it is redeemed, and is not held either.
"""

from __future__ import annotations

import contextvars
import hashlib
import json
import logging
import uuid
from collections.abc import AsyncIterator
from typing import Annotated

from fastapi import Depends, Request
from fastapi.responses import JSONResponse, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from starlette.datastructures import UploadFile

from mycelium_api import correlation, route_scopes
from mycelium_core.errors import AuthError, DomainError
from mycelium_core.i18n import MessageCode
from mycelium_core.security import decode_token_async
from mycelium_core.services import agent_tokens as agent_tokens_svc
from mycelium_core.services import capability_tokens
from mycelium_core.services import step_up as svc

_bearer = HTTPBearer(auto_error=False)
_log = logging.getLogger(__name__)

_FORMS = ("multipart/form-data", "application/x-www-form-urlencoded")


async def _person(request: Request, token: str) -> uuid.UUID | None:
    """The person whose session this is, or None for any other bearer."""
    if capability_tokens.is_capability_token(token) or agent_tokens_svc.is_agent_token(token):
        return None
    claims = getattr(request.state, "claims", None)
    if claims is None:
        try:
            claims = await decode_token_async(token)
        except AuthError:
            return None  # the route's own dependency answers 401
        request.state.claims = claims
    try:
        return uuid.UUID(str(claims.get("sub")))
    except ValueError:
        return None


async def _form_bytes(request: Request) -> bytes:
    """A form, spelled one way whatever boundary the client chose: every
    field in order, a file by its name, type and content. A client that
    sends the same form again sends the same act."""
    form = await request.form()
    parts: list[object] = []
    for name, value in form.multi_items():
        if isinstance(value, UploadFile):
            data = await value.read()
            await value.seek(0)
            parts.append(
                [
                    name,
                    {
                        "filename": value.filename,
                        "content_type": value.content_type,
                        "sha256": hashlib.sha256(data).hexdigest(),
                        "size": len(data),
                    },
                ]
            )
        else:
            parts.append([name, value])
    return json.dumps(parts, ensure_ascii=False, separators=(",", ":")).encode()


async def _act(request: Request, template: str) -> svc.Act:
    content_type = request.headers.get("content-type", "")
    base = content_type.split(";", 1)[0].strip().lower()
    if base in _FORMS:
        body = await _form_bytes(request)
        content_type = "application/x.mycelium-form+json"
    else:
        body = await request.body()
        content_type = base
    route = request.scope.get("route")
    path = request.url.path + (f"?{request.url.query}" if request.url.query else "")
    authority = tuple(
        (h, request.headers[h]) for h in svc.AUTHORITY_HEADERS if request.headers.get(h)
    )
    return svc.Act(
        method=request.method.upper(),
        path=path,
        route=getattr(route, "name", None) or template,
        authority=authority,
        content_type=content_type,
        body=body,
    )


def _sends_no_body(request: Request) -> bool:
    """Whether the request declares no body: nothing to stream, so keeping
    the act costs nothing."""
    if request.headers.get("transfer-encoding"):
        return False
    return request.headers.get("content-length", "0").strip() in ("", "0")


async def step_up_gate(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)] = None,
) -> AsyncIterator[None]:
    """Keep a person's write as an act, spend its approval if it carries
    one, and refuse a reserved route that carries none. The approval lasts
    for this request and is withdrawn when it ends, whatever task the
    server ran it in."""
    approval = await _gate(request, credentials)
    try:
        yield
    finally:
        if approval is not None:
            svc.forget(approval)


async def _gate(
    request: Request, credentials: HTTPAuthorizationCredentials | None
) -> contextvars.Token[bytes | None] | None:
    if request.method.upper() in ("GET", "HEAD", "OPTIONS"):
        return None
    if credentials is None or credentials.scheme.lower() != "bearer":
        return None
    route = request.scope.get("route")
    template = getattr(route, "path", None)
    if template is None:
        return None
    person = await _person(request, credentials.credentials)
    if person is None:
        return None
    reserved = route_scopes.step_up_reserved(request.method, template)
    claimed = request.headers.get(svc.HEADER)
    # Kept on every person's write a service may reserve: FastAPI has read
    # the body already when the route declares one, and a request with no
    # body costs nothing. A route that streams its body reads it itself,
    # and is read here only when the act must be held or matched anyway.
    keep = getattr(route, "body_field", None) is not None or _sends_no_body(request)
    if not (reserved or claimed or keep):
        return None
    act = await _act(request, template)
    request.state.step_up_act = act
    request.state.step_up_person = person
    if claimed:
        try:
            step_up_id = uuid.UUID(claimed)
        except ValueError:
            raise svc.StepUpRequired() from None
        if not await svc.spend(person_id=person, step_up_id=step_up_id, act=act):
            raise svc.StepUpRequired()
        return svc.approve_this_request(act.digest())
    if reserved:
        raise svc.StepUpRequired()
    return None


async def step_up_refused(request: Request, exc: Exception) -> Response:
    """Hold the refused act for the person, and say where to approve it."""
    from mycelium_api.app import _error_body

    act: svc.Act | None = getattr(request.state, "step_up_act", None)
    person: uuid.UUID | None = getattr(request.state, "step_up_person", None)
    headers = {correlation.HEADER: correlation.current(request)}
    if act is None or person is None:
        # A service reserved an act on a route whose request the gate did
        # not keep: a route that streams its body. Refused, not run.
        _log.error(
            "step-up required on a route the gate did not keep: %s %s",
            request.method,
            request.url.path,
        )
        err = DomainError(MessageCode.STEP_UP_UNDECLARED)
        return JSONResponse(status_code=403, content=_error_body(request, err), headers=headers)
    try:
        row = await svc.hold(person_id=person, act=act)
        shown = await svc.show(person_id=person, step_up_id=row.id)
    except DomainError as refusal:
        from mycelium_api.app import _STATUS

        status = next((v for k, v in _STATUS.items() if isinstance(refusal, k)), 403)
        return JSONResponse(
            status_code=status, content=_error_body(request, refusal), headers=headers
        )
    body = _error_body(request, exc if isinstance(exc, DomainError) else svc.StepUpRequired())
    body["params"] = {
        "step_up_id": str(row.id),
        "approve_url": svc.approve_url(row.id),
        "expires_at": row.expires_at.isoformat(),
        "options": shown.options,
    }
    return JSONResponse(status_code=403, content=body, headers=headers)
