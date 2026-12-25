"""Build info router: static info baked into the image at build time, as
``mycelium_core.build_identity`` reads it. A local image has none of it, and
the endpoint reports "dev".

Public (no auth): the Settings card needs it post-login, but the same
endpoint is also useful to identify the running build from the login
screen without prying on tenant-scoped routes.
"""

from __future__ import annotations

from fastapi import APIRouter
from pydantic import BaseModel

from mycelium_api.step_keys import StepKeyRoute
from mycelium_core.build_identity import build_identity

router = APIRouter(route_class=StepKeyRoute, prefix="/buildinfo", tags=["meta"])


class BuildInfoOut(BaseModel):
    version: str
    git_sha: str
    git_sha_short: str
    built_at: str


@router.get("", response_model=BuildInfoOut)
async def get_buildinfo() -> BuildInfoOut:
    build = build_identity()
    return BuildInfoOut(
        version=build.version,
        git_sha=build.git_sha,
        git_sha_short=build.git_sha[:7],
        built_at=build.built_at,
    )
