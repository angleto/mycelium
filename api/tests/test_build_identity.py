"""Which build answers is said once, and the same by every surface (task b847a6e8).

Seen failing on 21a98664: ``ping`` answered ``mycelium-core 0.0.0`` on both MCP
servers whatever the image was built from, while ``/api/buildinfo`` answered the
release.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from mycelium_api.app import create_app
from mycelium_mcp import gateway, server
from mycelium_sdi_inbound.app import create_app as create_sdi_app

ROOT = Path(__file__).resolve().parents[2]
_VARIABLES = ("MYCELIUM_VERSION", "MYCELIUM_GIT_SHA", "MYCELIUM_BUILD_AT")


async def _endpoint() -> dict[str, str]:
    async with AsyncClient(
        transport=ASGITransport(app=create_app()), base_url="http://t"
    ) as client:
        response = await client.get("/buildinfo")
    assert response.status_code == 200
    answered: dict[str, str] = response.json()
    return answered


async def test_ping_answers_the_build_the_endpoint_answers(monkeypatch: pytest.MonkeyPatch) -> None:
    # A tree with uncommitted changes, as ``git describe --dirty`` names it.
    given = ("2.7.3-4-gabc1234-dirty", "abc1234" + "0" * 33, "2026-12-25T09:00:00Z")
    for name, value in zip(_VARIABLES, given, strict=True):
        monkeypatch.setenv(name, value)
    answered = await _endpoint()
    assert (answered["version"], answered["git_sha"], answered["built_at"]) == given
    for ping in (gateway.ping, server.ping):
        said = ping()
        assert [value for value in given if value not in said] == []


@pytest.mark.parametrize("make", [create_app, create_sdi_app])
def test_the_openapi_document_is_of_the_build_that_serves_it(
    monkeypatch: pytest.MonkeyPatch, make: Callable[[], FastAPI]
) -> None:
    """Seen failing on 95126e42: the documents said 0.0.0 and 0.1.0."""
    monkeypatch.setenv("MYCELIUM_VERSION", "2.7.3")
    assert make().version == "2.7.3"


@pytest.mark.parametrize("given", [None, "", "dev"])
async def test_a_build_given_no_identity_says_so(
    monkeypatch: pytest.MonkeyPatch, given: str | None
) -> None:
    """Outside an image nothing is set; an image built without the arguments
    has ``dev`` and two empty values."""
    for name in _VARIABLES:
        monkeypatch.delenv(name, raising=False)
        if given is not None:
            monkeypatch.setenv(name, given if name == "MYCELIUM_VERSION" else "")
    assert (await _endpoint())["version"] == "dev"
    for ping in (gateway.ping, server.ping):
        said = ping()
        assert "unknown build" in said
        assert not re.search(r"\d", said), "nothing that reads as a version"


async def test_half_an_identity_names_the_half_it_lacks(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in _VARIABLES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("MYCELIUM_GIT_SHA", "f" * 40)
    said = gateway.ping()
    assert "f" * 40 in said and "at an unknown time" in said


def test_no_shipped_package_carries_a_version_of_its_own() -> None:
    """The constant ``ping`` answered. The CLI's is another thing: it is read
    from the installed distribution, which the release versions."""
    constant = re.compile(r"^__version__ = ", re.M)
    assert constant.search('__version__ = "0.0.0"\n')
    packages = [
        init
        for part in ("core", "api", "mcp", "worker", "sdi-inbound")
        for init in (ROOT / part / "src").glob("*/__init__.py")
    ]
    assert len(packages) == 5
    assert [p.parent.name for p in packages if constant.search(p.read_text())] == []
    literal = re.compile(r"\bversion=\"\d")
    assert literal.search('FastAPI(title="Mycelium API", version="0.0.0")')
    assert [
        str(source.relative_to(ROOT))
        for package in packages
        for source in package.parent.rglob("*.py")
        if literal.search(source.read_text())
    ] == []
