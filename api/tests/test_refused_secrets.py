"""A refused request is answered without anything that was sent (task 9481e817).

Observed on 9d0e5dbe: the 422 repeats the value it refuses, and with a field
missing that is the whole body, so a PATCH of an email account without
``expected_version`` answered the password beside it.

Every route that takes a body is asked, with every field of its body filled, so
no list says which fields hold a secret.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterator
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.dependencies.models import Dependant
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from httpx import ASGITransport, AsyncClient
from pydantic import BaseModel, field_validator

from mycelium_api.invalid_request import invalid_request, refuse_broken_text
from mycelium_api.main import app

#: Each value sent begins with it, and no message of ours holds it.
_MARK = "Zq7x"
_WRONG_TYPE = [[_MARK]]


@pytest.fixture
def anybody() -> Iterator[None]:
    """Every route reads its body, whoever asks: a dependency that refuses the
    caller does so before the body is looked at."""

    def calls(dependant: Dependant) -> Iterator[Callable[..., Any]]:
        for inner in dependant.dependencies:
            if inner.call is not None and inner.call is not refuse_broken_text:
                yield inner.call

    for route in app.routes:
        if isinstance(route, APIRoute):
            app.dependency_overrides |= {call: lambda: None for call in calls(route.dependant)}
    yield
    app.dependency_overrides.clear()


def _filled(schema: dict[str, Any], leaf: Any, schemas: dict[str, Any], depth: int = 0) -> Any:
    """A body with ``leaf`` in every field ``schema`` has, down to the innermost."""
    if ref := schema.get("$ref"):
        return _filled(schemas[ref.rsplit("/", 1)[-1]], leaf, schemas, depth + 1)
    for choice in ("anyOf", "oneOf", "allOf"):
        if choice in schema:
            some = [s for s in schema[choice] if s.get("type") != "null"]
            return _filled(some[0], leaf, schemas, depth)
    if depth > 6:
        return leaf
    if schema.get("type") == "array":
        return [_filled(schema.get("items", {}), leaf, schemas, depth + 1)]
    if fields := schema.get("properties"):
        return {name: _filled(s, leaf, schemas, depth + 1) for name, s in fields.items()}
    return leaf


def _bodies(schema: dict[str, Any], schemas: dict[str, Any]) -> Iterator[tuple[str, Any]]:
    """What to send, each with why it is refused."""
    if ref := schema.get("$ref"):
        schema = schemas[ref.rsplit("/", 1)[-1]]
    whole = _filled(schema, _MARK, schemas)
    if needed := schema.get("required"):
        yield "a field is missing", {k: v for k, v in whole.items() if k != needed[0]}
    yield "each is of the wrong type", _filled(schema, _WRONG_TYPE, schemas)
    for size, leaf in (("text", _MARK), ("a long text", _MARK * 4_000), ("a short text", _MARK)):
        body = _filled(schema, leaf[:4] if size == "a short text" else leaf + "-sent", schemas)
        if not isinstance(body, dict) or len(body) == 1:
            yield size, body
            continue
        for other in (next(iter(body)), next(reversed(body))):
            yield f"{size} beside a wrong {other}", body | {other: _WRONG_TYPE}


async def _repeated(served: FastAPI) -> tuple[set[str], list[str]]:
    """The routes of ``served`` that refused a body, and the refusals that hold
    something of it."""
    described = served.openapi()
    schemas = described.get("components", {}).get("schemas", {})
    refused, wrong = set(), []
    transport = ASGITransport(app=served, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://t") as c:
        for path, methods in described["paths"].items():
            url = "/".join(str(uuid.uuid4()) if p.startswith("{") else p for p in path.split("/"))
            for method, operation in methods.items():
                for kind, media in operation.get("requestBody", {}).get("content", {}).items():
                    for why, body in _bodies(media["schema"], schemas):
                        sent = {"json": body} if "json" in kind else {"data": body}
                        r = await c.request(method, url, **sent)
                        if r.status_code != 422:
                            continue
                        refused.add(f"{method.upper()} {path}")
                        if _MARK in r.text:
                            wrong.append(f"{method.upper()} {path}, {why}: {r.text[:200]}")
    return refused, wrong


async def test_no_refusal_repeats_what_was_sent(anybody: None) -> None:
    refused, wrong = await _repeated(app)
    assert wrong == []
    asked = {
        f"{method.upper()} {path}"
        for path, methods in app.openapi()["paths"].items()
        for method, operation in methods.items()
        if "requestBody" in operation
    }
    assert asked - refused == set() and "PATCH /email/accounts/{account_id}" in asked


class _Told(BaseModel):
    password: str

    @field_validator("password")
    @classmethod
    def _strong(cls, v: str) -> str:
        raise ValueError(f"{v} is too weak")


async def test_the_search_finds_a_validator_that_writes_the_value() -> None:
    """``msg`` is the validator's, and nothing takes the value out of it: the
    test above is what keeps one like this out of the API."""
    telling = FastAPI()
    telling.add_exception_handler(RequestValidationError, invalid_request)

    @telling.post("/account")
    async def account(body: _Told) -> None: ...

    refused, wrong = await _repeated(telling)
    assert refused == {"POST /account"}
    assert [w.split(":")[0] for w in wrong] == [
        "POST /account, text",
        "POST /account, a long text",
        "POST /account, a short text",
    ], wrong
