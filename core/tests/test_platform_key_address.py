"""The platform's key never goes to an address a workspace chose.

Defect found on 23 December 2026, reviewing task e33caea7: a workspace that
stored an address and no key of its own had its calls, and the listing of
models, sent there with the platform's key. The requests are read as they
leave: respx answers at both addresses and the test looks at who was sent
what. The rows are written straight to the table where the setter now refuses
them, because such a row may already be stored.

Observed failing on 062028bc: every case of the platform's key (the request
reached the workspace's address) and both setters, 7 of 12.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
import respx
from httpx import Response
from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core.config import get_settings
from mycelium_core.crypto import decrypt_secret, encrypt_secret
from mycelium_core.db import admin_session, tenant_session
from mycelium_core.embedder import EmbedSide
from mycelium_core.errors import DomainError
from mycelium_core.models.org_embedder_provider import OrgEmbedderProvider
from mycelium_core.models.org_llm_provider import OrgLLMProvider
from mycelium_core.services import embedder_resolver, llm_resolver, scaleway
from mycelium_core.services.auth import signup

_PLATFORM = "platform-key-for-tests"
_OWN = "workspace-key-for-tests"
_THEIRS = "https://workspace-chosen.example/v1"
_OURS = "https://operator-chosen.example/v1"


@pytest.fixture(autouse=True)
def _platform(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = get_settings()
    for name in ("openai", "scaleway"):
        monkeypatch.setattr(settings, f"{name}_api_key", _PLATFORM)
        monkeypatch.setattr(settings, f"{name}_base_url", _OURS)


async def _workspace() -> tuple[uuid.UUID, uuid.UUID]:
    async with admin_session() as s:
        a = await signup(
            s,
            email=f"{uuid.uuid4().hex[:10]}@example.test",
            password="pw-strong-123",
            org_name="Address",
        )
    return a.org_id, a.user_id


async def _complete(s: AsyncSession, org: uuid.UUID) -> None:
    provider, _ = await llm_resolver.resolve_provider(s, org)
    await provider.complete(system=None, messages=[("user", "ping")])


async def _embed(s: AsyncSession, org: uuid.UUID) -> None:
    resolved = await embedder_resolver.resolve_hosted_embedder(s, org)
    assert resolved is not None
    await resolved[0].embed("ping", side=EmbedSide.document)


async def _models(s: AsyncSession, org: uuid.UUID) -> None:
    await scaleway.available_models(s, org)


async def _embedding_models(s: AsyncSession, org: uuid.UUID) -> None:
    await scaleway.available_embedding_models(s, org)


_CALLS = [
    pytest.param(OrgLLMProvider, "scaleway", _complete, id="completion"),
    pytest.param(OrgLLMProvider, "openai", _complete, id="completion-openai"),
    pytest.param(OrgEmbedderProvider, "scaleway", _embed, id="embedding"),
    pytest.param(OrgLLMProvider, "scaleway", _models, id="models"),
    pytest.param(OrgEmbedderProvider, "scaleway", _embedding_models, id="embedding-models"),
]


def _answers() -> tuple[respx.Route, respx.Route]:
    body = {
        "choices": [{"message": {"content": "pong"}}],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1},
        "data": [{"id": "m", "index": 0, "embedding": [0.1] * 4096}],
    }
    theirs = respx.route(host="workspace-chosen.example").mock(Response(200, json=body))
    ours = respx.route(host="operator-chosen.example").mock(Response(200, json=body))
    return theirs, ours


@pytest.mark.parametrize(("model", "provider", "call"), _CALLS)
async def test_the_platform_key_stays_at_the_platform_address(
    model: type[Any],
    provider: str,
    call: Callable[[AsyncSession, uuid.UUID], Awaitable[None]],
) -> None:
    org, user = await _workspace()
    async with tenant_session(str(org), str(user)) as s:
        s.add(model(org_id=org, provider=provider, base_url=_THEIRS))
        await s.flush()
        with respx.mock:
            theirs, ours = _answers()
            await call(s, org)
    assert not theirs.called
    assert ours.calls.last.request.headers["authorization"] == f"Bearer {_PLATFORM}"


@pytest.mark.parametrize(("model", "provider", "call"), _CALLS)
async def test_a_workspace_key_goes_to_the_workspace_address(
    model: type[Any],
    provider: str,
    call: Callable[[AsyncSession, uuid.UUID], Awaitable[None]],
) -> None:
    org, user = await _workspace()
    async with tenant_session(str(org), str(user)) as s:
        s.add(
            model(
                org_id=org,
                provider=provider,
                base_url=_THEIRS,
                api_key_ciphertext=encrypt_secret(_OWN),
            )
        )
        await s.flush()
        with respx.mock:
            theirs, ours = _answers()
            await call(s, org)
    assert not ours.called
    assert theirs.calls.last.request.headers["authorization"] == f"Bearer {_OWN}"


_SETTERS = [
    pytest.param(llm_resolver.set_org_llm_provider, id="llm"),
    pytest.param(embedder_resolver.set_org_embedder_provider, id="embedder"),
]


@pytest.mark.parametrize("setter", _SETTERS)
async def test_an_address_comes_with_its_key(setter: Callable[..., Awaitable[Any]]) -> None:
    org, user = await _workspace()

    async def put(**kw: Any) -> Any:
        async with tenant_session(str(org), str(user)) as s:
            return await setter(
                s, org_id=org, actor_id=user, provider="scaleway", validate_key=False, **kw
            )

    async def refused(**kw: Any) -> None:
        with pytest.raises(DomainError) as e:
            await put(**kw)
        assert e.value.code == "provider.address_needs_key"

    await refused(base_url=_THEIRS)
    row = await put(base_url=_THEIRS, api_key=_OWN)
    # The address left as it was keeps the stored key; another does not get it.
    row = await put(base_url=_THEIRS, model="another")
    assert decrypt_secret(row.api_key_ciphertext) == _OWN
    await refused(base_url="https://elsewhere.example/v1")
    await refused(base_url=_THEIRS, api_key="")
    # Back to the provider's own address, with the key or without it.
    await put(base_url=None)
    row = await put(base_url=None, api_key="")
    assert row.api_key_ciphertext is None
