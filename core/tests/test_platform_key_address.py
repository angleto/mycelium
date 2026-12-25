"""The platform's key never goes to an address a workspace chose, and an
address a workspace chose is on the public internet.

Defect found on 23 December 2026, reviewing task e33caea7: a workspace that
stored an address and no key of its own had its calls, and the listing of
models, sent there with the platform's key. The requests are read as they
leave: respx answers at both addresses and the test looks at who was sent
what. The rows are written straight to the table where the setter now refuses
them, because such a row may already be stored.

Observed failing on 062028bc: every case of the platform's key (the request
reached the workspace's address) and both setters, 7 of 12.

The second half is task 07f3ba84. Observed failing on 983e654b's clients, which
opened a plain connection to whatever was stored: every internal address was
sent the request with the workspace's key, over http too, by each of the seven
calls; both setters stored it; and the Anthropic client ignored the address. An
address ending in "?x=" or "#" was joined to the path of the call as it was, so
the request went to the path before it: on a public host still so with the
transport alone, which judges the host.
"""

from __future__ import annotations

import socket
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
import respx
from httpx import HTTPError, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core.config import get_settings
from mycelium_core.crypto import decrypt_secret, encrypt_secret
from mycelium_core.db import admin_session, tenant_session
from mycelium_core.embedder import EmbedSide
from mycelium_core.errors import DomainError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.org_embedder_provider import EmbedderProviderKind, OrgEmbedderProvider
from mycelium_core.models.org_llm_provider import LLMProviderKind, OrgLLMProvider
from mycelium_core.services import embedder_resolver, llm_resolver, scaleway
from mycelium_core.services.auth import signup

_PLATFORM = "platform-key-for-tests"
_OWN = "workspace-key-for-tests"
_THEIRS = "https://workspace-chosen.example/v1"
_OURS = "https://operator-chosen.example/v1"
#: Where the workspace's name is, for the resolver of these tests.
_PUBLIC, _INTERNAL = "8.8.8.8", "10.0.0.5"


@pytest.fixture(autouse=True)
def _platform(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = get_settings()
    for name in ("openai", "scaleway", "anthropic"):
        monkeypatch.setattr(settings, f"{name}_api_key", _PLATFORM)
        monkeypatch.setattr(settings, f"{name}_base_url", _OURS)


@pytest.fixture(autouse=True)
def resolver(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[str]]:
    """What the system resolver answers, name by name: one address a lookup,
    the last one ever after. Every other name (the database's) is looked up."""
    names = {
        "workspace-chosen.example": [_PUBLIC],
        "elsewhere.example": [_PUBLIC],
        "inward.example": [_INTERNAL],
    }
    real = socket.getaddrinfo

    def lookup(host: Any, port: Any, *rest: Any, **kw: Any) -> Any:
        if host not in names:
            return real(host, port, *rest, **kw)
        left = names[host]
        address = left.pop(0) if len(left) > 1 else left[0]
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port))]

    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    return names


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
    pytest.param(OrgLLMProvider, "anthropic", _complete, id="completion-anthropic"),
    pytest.param(OrgEmbedderProvider, "scaleway", _embed, id="embedding"),
    pytest.param(OrgLLMProvider, "scaleway", _models, id="models"),
    pytest.param(OrgEmbedderProvider, "scaleway", _embedding_models, id="embedding-models"),
]


def _key_sent(request: Request) -> str:
    return request.headers.get("x-api-key") or request.headers["authorization"].split()[1]


def _answers() -> tuple[respx.Route, respx.Route]:
    """The route to the workspace's address is the address its name had when it
    was checked: that is where the connection goes, with the name in ``Host``."""
    body = {
        "content": [{"type": "text", "text": "pong"}],
        "choices": [{"message": {"content": "pong"}}],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1},
        "data": [{"id": "m", "index": 0, "embedding": [0.1] * 4096}],
    }
    theirs = respx.route(host=_PUBLIC).mock(Response(200, json=body))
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
    assert _key_sent(ours.calls.last.request) == _PLATFORM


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
    sent = theirs.calls.last.request
    assert _key_sent(sent) == _OWN
    assert sent.headers["host"] == "workspace-chosen.example"
    assert sent.extensions["sni_hostname"] == "workspace-chosen.example"


#: Addresses whose end takes the path of a call into the query or the fragment,
#: so that whoever writes one chooses the path. The public ones reach no
#: machine of ours, and answer nothing a model would.
_NO_BASE = [
    "https://10.0.0.5/admin?x=",
    "https://10.0.0.5/admin#",
    "https://workspace-chosen.example/admin?x=",
    "https://workspace-chosen.example/admin#",
]

#: An address of the workspace's own that no connection may reach.
_REFUSED = [
    *_NO_BASE,
    "https://10.0.0.5/v1",
    "https://127.0.0.1:11434/v1",
    "https://[::1]/v1",
    "https://169.254.169.254/latest",
    "https://inward.example/v1",
    "http://workspace-chosen.example/v1",
]


async def _probe_llm(kind: LLMProviderKind, address: str) -> None:
    await llm_resolver._probe_provider_key(kind, key=_OWN, model="m", base_url=address)


async def _probe_embedder(address: str) -> None:
    await embedder_resolver._probe_embedder_key(
        EmbedderProviderKind.scaleway, key=_OWN, model="m", base_url=address
    )


@pytest.mark.parametrize("address", _REFUSED)
@pytest.mark.parametrize(("model", "provider", "call"), _CALLS)
async def test_a_workspace_address_that_is_not_public_is_never_reached(
    model: type[Any],
    provider: str,
    call: Callable[[AsyncSession, uuid.UUID], Awaitable[None]],
    address: str,
) -> None:
    """Written straight to the table: a row saved before the setters refused it,
    or a name that moved since."""
    org, user = await _workspace()
    async with tenant_session(str(org), str(user)) as s:
        s.add(
            model(
                org_id=org,
                provider=provider,
                base_url=address,
                api_key_ciphertext=encrypt_secret(_OWN),
            )
        )
        await s.flush()
        with respx.mock:
            respx.route().mock(Response(200, json={}))
            with pytest.raises(HTTPError):
                await call(s, org)
            assert not respx.calls


@pytest.mark.parametrize("address", _REFUSED)
async def test_the_check_of_a_new_key_never_reaches_one_either(address: str) -> None:
    probes = [_probe_llm(kind, address) for kind in LLMProviderKind if kind != "local"]
    for probe in [*probes, _probe_embedder(address)]:
        with respx.mock:
            respx.route().mock(Response(200, json={}))
            with pytest.raises(DomainError) as e:
                await probe
            assert not respx.calls
        assert e.value.code is MessageCode.PROVIDER_CHECK_FAILED


@pytest.mark.parametrize(("model", "provider", "call"), _CALLS)
async def test_a_redirect_and_a_second_lookup_do_not_lead_inside(
    model: type[Any],
    provider: str,
    call: Callable[[AsyncSession, uuid.UUID], Awaitable[None]],
    resolver: dict[str, list[str]],
) -> None:
    resolver["workspace-chosen.example"] = [_PUBLIC, _INTERNAL]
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
            respx.route().mock(Response(307, headers={"location": f"http://{_INTERNAL}/"}))
            for _ in range(2):  # the first is redirected, the second resolves inside
                with pytest.raises(HTTPError):
                    await call(s, org)
            assert [c.request.url.host for c in respx.calls] == [_PUBLIC]


@pytest.mark.parametrize(("model", "provider", "call"), _CALLS)
async def test_the_operators_address_may_be_an_internal_gateway(
    model: type[Any],
    provider: str,
    call: Callable[[AsyncSession, uuid.UUID], Awaitable[None]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(get_settings(), f"{provider}_base_url", f"http://{_INTERNAL}:4000/v1")
    org, user = await _workspace()
    async with tenant_session(str(org), str(user)) as s:
        s.add(model(org_id=org, provider=provider))
        await s.flush()
        with respx.mock:
            gateway = respx.route(host=_INTERNAL, port=4000).mock(Response(200, json={}))
            await call(s, org)
    assert _key_sent(gateway.calls.last.request) == _PLATFORM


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


@pytest.mark.parametrize(
    ("address", "code", "says"),
    [
        *((a, "provider.address_not_a_base", '"?"') for a in _NO_BASE),
        *((a, "provider.address_not_public", "public") for a in _REFUSED if a not in _NO_BASE),
        ("https://[::1", "provider.address_not_public", "public"),
        ("https://a.example:port/v1", "provider.address_not_public", "public"),
        ("x", "provider.address_not_public", "public"),
    ],
)
@pytest.mark.parametrize("setter", _SETTERS)
async def test_an_address_no_call_could_use_is_not_saved(
    setter: Callable[..., Awaitable[Any]], address: str, code: str, says: str
) -> None:
    """The service every surface saves through. No MCP tool saves a provider;
    the REST route is in ``api/tests/test_provider_endpoints.py``."""
    org, user = await _workspace()
    with pytest.raises(DomainError) as e:
        async with tenant_session(str(org), str(user)) as s:
            await setter(
                s,
                org_id=org,
                actor_id=user,
                provider="scaleway",
                base_url=address,
                api_key=_OWN,
                validate_key=False,
            )
    assert e.value.code == code
    assert says in str(e.value)
