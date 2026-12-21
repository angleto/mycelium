"""What another installation calls to report here (docs/adr/0130 decisions
14-17; the contract is :mod:`mycelium_core.report_wire`, the logic
:mod:`mycelium_core.services.report_intake`).

No session credential reaches these routes: pairing presents a one-time
code, and every other call a token signed with the installation's key. Each
request is charged to its network origin first; then its declared length is
checked against the endpoint's bound; then the token is verified from the
header alone; only then is the body read, never past the bound.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel

from mycelium_api.deps import _resolve_issuer_client_ip
from mycelium_api.step_keys import StepKeyRoute
from mycelium_core import report_wire as wire
from mycelium_core.errors import PayloadTooLargeError
from mycelium_core.i18n import MessageCode
from mycelium_core.oauth.origin import origin_bucket
from mycelium_core.services import report_intake as svc
from mycelium_core.services.auth_throttle import AuthRouteClass, charge_origin

router = APIRouter(route_class=StepKeyRoute, prefix="/report-intake", tags=["report-intake"])


def _charged(route_class: AuthRouteClass) -> Any:
    async def charge(request: Request) -> None:
        await charge_origin(route_class, origin=origin_bucket(_resolve_issuer_client_ip(request)))

    return Depends(charge)


def _declared_length(request: Request, limit: int) -> None:
    raw = request.headers.get("content-length")
    if raw is None:
        return
    try:
        declared = int(raw)
    except ValueError as exc:
        raise PayloadTooLargeError(MessageCode.REPORT_INTAKE_BODY_TOO_LARGE, limit=limit) from exc
    if declared > limit:
        raise PayloadTooLargeError(MessageCode.REPORT_INTAKE_BODY_TOO_LARGE, limit=limit)


def _reader(request: Request, limit: int) -> Callable[[], Awaitable[bytes]]:
    """Read the body, refusing it the moment it passes ``limit``, whatever
    length it declared."""

    async def read() -> bytes:
        chunks: list[bytes] = []
        size = 0
        async for chunk in request.stream():
            size += len(chunk)
            if size > limit:
                raise PayloadTooLargeError(MessageCode.REPORT_INTAKE_BODY_TOO_LARGE, limit=limit)
            chunks.append(chunk)
        return b"".join(chunks)

    return read


@router.post(
    "/pair",
    response_model=wire.PairOut,
    dependencies=[_charged(AuthRouteClass.report_pair)],
)
async def pair(request: Request) -> wire.PairOut:
    """Present a one-time pairing code and the public half of the key this
    installation generated."""
    limit = svc.BODY_MAX[wire.Endpoint.pair]
    _declared_length(request, limit)
    return await svc.pair(await _reader(request, limit)())


async def _signed(request: Request, endpoint: wire.Endpoint) -> BaseModel:
    limit = svc.BODY_MAX[endpoint]
    _declared_length(request, limit)
    return await svc.handle(endpoint, request.headers.get("authorization"), _reader(request, limit))


_SIGNED = [_charged(AuthRouteClass.report_signed)]


@router.post("/reports", response_model=wire.ReportSnapshot, dependencies=_SIGNED)
async def file_report(request: Request) -> BaseModel:
    """File a report, as ``report_wire.ReportIn``; a repeated idempotency key
    returns the report it filed."""
    return await _signed(request, wire.Endpoint.reports)


@router.post("/messages", response_model=wire.ReportSnapshot, dependencies=_SIGNED)
async def write_message(request: Request) -> BaseModel:
    """Write on a report, and confirm, say it is still broken, or withdraw."""
    return await _signed(request, wire.Endpoint.messages)


@router.post("/seen", dependencies=_SIGNED)
async def mark_seen(request: Request) -> BaseModel:
    """The reporter read these messages."""
    return await _signed(request, wire.Endpoint.seen)


@router.post("/changes", response_model=wire.ChangesOut, dependencies=_SIGNED)
async def changes(request: Request) -> BaseModel:
    """The reports that changed after a cursor, each as it is now."""
    return await _signed(request, wire.Endpoint.changes)


@router.get("/status", response_model=wire.StatusOut, dependencies=_SIGNED)
async def status(request: Request) -> BaseModel:
    """Whether a report filed now would be accepted, and what this receiver
    accepts."""
    return await _signed(request, wire.Endpoint.status)
