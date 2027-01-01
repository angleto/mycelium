"""A person's methods over HTTP (task b2b4f38b).

What an operation can say is bound to the registry. Written by hand is what
moves bytes, and what a machine asks with a credential of its own: which
bytes the active release is made of. ``GET /methods/manifest`` and ``GET
/methods/archive`` answer the active release of whoever asks, and take no
argument that could name another.
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Header, Request, Response, status
from pydantic import BaseModel, Field

from mycelium_api.deps import (
    MethodsReader,
    TenantCtx,
    methods_export_ctx,
    methods_reader,
    tenant_ctx,
)
from mycelium_api.op_routes import bind_route
from mycelium_api.routers.device import KIT, client_of
from mycelium_api.step_keys import StepKeyRoute
from mycelium_core.db import admin_session, tenant_session
from mycelium_core.errors import NotFoundError, PayloadTooLargeError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.methods import MethodRelease
from mycelium_core.operations.methods import ReleaseOut, release_out
from mycelium_core.services import device_authorization, method_machines
from mycelium_core.services import methods as svc
from mycelium_core.services import methods_source as source_svc

router = APIRouter(route_class=StepKeyRoute, prefix="/methods", tags=["methods"])

_ROUTES: tuple[tuple[str, str, str, str], ...] = (
    ("GET", "/agent-setup", "methods.agent_setup", "get_agent_setup"),
    ("GET", "/budget", "methods.budget_get", "get_methods_budget"),
    ("PUT", "/budget", "methods.budget_set", "set_methods_budget"),
    ("PUT", "/startup-text", "methods.startup_text_set", "set_methods_startup_text"),
    ("GET", "/source", "methods.source_get", "get_methods_source"),
    ("PUT", "/source", "methods.source_set", "set_methods_source"),
    ("PUT", "/source/note-role", "methods.source_note_role_set", "set_source_note_role"),
    ("GET", "/active", "methods.active", "get_active_methods"),
    ("GET", "/releases", "methods.releases", "list_method_releases"),
    ("GET", "/releases/{release_id}/diff", "methods.diff", "diff_method_release"),
    ("POST", "/activate", "methods.activate", "activate_method_release"),
    ("POST", "/stop", "methods.stop", "stop_methods"),
    ("GET", "/machines", "methods.machines", "list_method_machines"),
    ("POST", "/machines/revoke", "methods.machine_revoke", "revoke_method_machine"),
)

for _method, _path, _op_id, _name in _ROUTES:
    bind_route(router, _method, _path, _op_id, name=_name)

_GZIP = "application/gzip"


async def _body(request: Request, limit: int) -> bytes:
    """The body, stopped at the first chunk past ``limit``."""
    out = bytearray()
    async for chunk in request.stream():
        out += chunk
        if len(out) > limit:
            raise PayloadTooLargeError(MessageCode.ARCHIVE_TOO_BIG, limit=limit)
    return bytes(out)


@router.post(
    "/export",
    response_class=Response,
    responses={200: {"content": {_GZIP: {}}}},
    openapi_extra={
        "requestBody": {"required": True, "content": {"application/json": {"schema": {}}}}
    },
)
async def export_notes(
    project_id: uuid.UUID,
    request: Request,
    ctx: Annotated[TenantCtx, Depends(methods_export_ctx, scope="function")],
) -> Response:
    """The files a lock names, made from the notes of this project: a tar.gz
    with ``manifest.json`` first. The body is the lock. Bearer, or a
    single-use ``methods:export`` capability (``notes_export_capability``)."""
    packed = await svc.export_notes(
        ctx.session,
        org_id=ctx.org_id,
        actor_id=ctx.user_id,
        project_id=project_id,
        lock=await _body(request, svc.LOCK_MAX),
    )
    return Response(packed, media_type=_GZIP)


@router.post("/build", status_code=status.HTTP_201_CREATED)
async def build_methods_from_source(
    ctx: Annotated[TenantCtx, Depends(tenant_ctx, scope="function")],
) -> ReleaseOut:
    """Compile a candidate release from the explicitly marked notes of your
    configured source project (human-only).

    Runs compilation and secret scanning in a bounded process pool with NO
    database transaction held open; a second transaction locks the notes and
    verifies no part changed before storing the immutable release."""
    source_svc.enter_build(ctx.user_id)
    try:
        # TX 1: read-only snapshot using caller's tenant session, then commit/release.
        snapshot = await source_svc.snapshot_source(
            ctx.session, org_id=ctx.org_id, actor_id=ctx.user_id
        )
        await ctx.session.commit()

        # Process pool compile + secret scan (no DB transaction held open).
        payload = await source_svc.run_compile_isolated(snapshot)

        # TX 2: lock notes, verify exact part versions, check budget, persist.
        async with tenant_session(
            org_id=str(ctx.org_id), user_id=str(ctx.user_id)
        ) as write_session:
            release = await source_svc.persist_compiled_release(write_session, snapshot, payload)
            await write_session.commit()
            return release_out(release)
    finally:
        source_svc.leave_build(ctx.user_id)


async def _active(reader: MethodsReader) -> MethodRelease:
    """The active release of whoever asks. A machine is noted as heard either
    way, and told why there is none: it stops handing out its copy."""
    bundle = await svc.bundle_for(reader.session)
    if reader.machine:
        await method_machines.heard(
            reader.session,
            served_sha256=bundle.release.manifest_sha256 if bundle.release else None,
        )
    if bundle.release is None:
        # Kept though the answer is a refusal: a person who stopped their
        # methods reads here which machine has learned it.
        await reader.session.commit()
        why = bundle.why_none.value if bundle.why_none else ""
        raise NotFoundError(MessageCode.METHODS_NONE_ACTIVE, reason=why)
    return bundle.release


def _tag(release: MethodRelease) -> dict[str, str]:
    return {"ETag": f'"{release.manifest_sha256}"', "Cache-Control": "private, no-cache"}


@router.get(
    "/manifest",
    response_class=Response,
    responses={
        200: {"content": {"application/json": {}}},
        304: {"description": "The active release is the one If-None-Match names."},
        404: {"description": "No release is active; ``params.reason`` says why."},
    },
)
async def read_method_manifest(
    reader: Annotated[MethodsReader, Depends(methods_reader, scope="function")],
    if_none_match: Annotated[str | None, Header()] = None,
) -> Response:
    """The manifest of your active release, byte for byte as you approved it:
    its sha256 is the release's digest. For your sessions, your agents and
    your machines, each with its own credential."""
    release = await _active(reader)
    if if_none_match is not None and release.manifest_sha256 in if_none_match:
        return Response(status_code=status.HTTP_304_NOT_MODIFIED, headers=_tag(release))
    return Response(
        await svc.manifest_bytes(reader.session, release),
        media_type="application/json",
        headers=_tag(release),
    )


@router.get("/archive", response_class=Response, responses={200: {"content": {_GZIP: {}}}})
async def read_method_archive(
    reader: Annotated[MethodsReader, Depends(methods_reader, scope="function")],
) -> Response:
    """Your active release whole: a tar.gz with ``manifest.json`` first and
    every file it lists."""
    release = await _active(reader)
    return Response(
        await svc.pack(reader.session, release), media_type=_GZIP, headers=_tag(release)
    )


class MachineTokenIn(BaseModel):
    device_code: str = Field(max_length=200)
    machine: str = Field(
        min_length=1,
        max_length=method_machines.NAME_MAX,
        description="The name of the machine, for its person to tell it from the others.",
    )


class MachineTokenOut(BaseModel):
    secret: str = Field(description="Given once. It reads the active release and nothing else.")
    machine_id: uuid.UUID
    expires_at: dt.datetime


@router.post("/machines", status_code=status.HTTP_201_CREATED)
async def collect_method_machine(body: MachineTokenIn) -> MachineTokenOut:
    """Collect the credential of a machine, once the person approved the
    request it opened at ``/auth/device/authorize`` as ``methods_kit``. The
    refusals are those of ``/auth/device/token``."""
    async with admin_session() as session:
        pending = await device_authorization.describe(session, device_code=body.device_code)
        if client_of(pending.client) is not KIT:
            raise NotFoundError(MessageCode.AUTH_DEVICE_CODE_INVALID)
        made = await device_authorization.redeem_machine(
            session, device_code=body.device_code, machine=body.machine
        )
    return MachineTokenOut(
        secret=made.raw, machine_id=made.credential.id, expires_at=made.credential.expires_at
    )
