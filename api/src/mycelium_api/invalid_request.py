"""The answer to a request whose body cannot be used.

It names the field and what is wrong with it, never the value sent. The
framework's own answer repeats that value as ``input``, and with a field
missing it is the whole body: a PATCH of an email account without
``expected_version`` answered the account's password (task 9481e817, measured
on 9d0e5dbe). Leaving it out only where a field holds a secret would be a list
of those fields to keep. ``msg`` and ``ctx`` stay, and what they say is the
validators': one that wrote the value there would put it in the answer again,
which ``api/tests/test_refused_secrets.py`` looks for on every route that takes
a secret.

Three bodies the JSON parser accepts were answered 500 (tasks b77eb11c, measured
on 983e654b, and e4d25d5d, on d87ee7608):

- a string with half of a surrogate pair (``"\\ud800"``). It is no text: nothing
  can encode it, neither the hash of an address nor the database's driver.
  Pydantic lets it through, because the parser has already made a ``str`` of it.
  It is refused here, before any route sees it;
- a string with the character zero (``"\\u0000"``), which PostgreSQL holds in no
  text. Refused here too, in a field no route reads as well;
- ``NaN`` and ``Infinity``, which the framework's answer repeated and no JSON
  can write. This one repeats no value.

A body that is not UTF-8 was the fourth, where its type is not JSON: the
framework hands the route its bytes and its answer repeated them as ``input``
(measured on 9d0e5dbe; no longer on 9c83d3b1, which leaves ``input`` out).
"""

from __future__ import annotations

from typing import Any

from fastapi import Request, Response
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from starlette.responses import JSONResponse

from mycelium_core.storable_text import MAY_HOLD_A_FAULT, TextFault, read_json

_TYPES = {TextFault.nul: "string_nul", TextFault.surrogate: "string_unicode"}


class NoText(ValueError):
    """A JSON body with a string that is no text."""

    def __init__(self, fault: TextFault) -> None:
        super().__init__(fault.value)
        self.fault = fault


def whole_json(raw: bytes) -> Any:
    """``raw`` parsed, or a ``ValueError``: it is no JSON, or a string in it is
    no text. For a route that parses its own body and refuses in its own words."""
    parsed, fault = read_json(raw)
    if fault is not None:
        raise NoText(fault)
    return parsed


async def refuse_broken_text(request: Request) -> None:
    """Dependency of every route: 422 for a JSON body with a string that is no
    text. Only a body the framework may have parsed for the route is looked at,
    and only one that may hold such a string is parsed again."""
    kind = request.headers.get("content-type", "").split(";")[0].strip().lower()
    if not (kind == "application/json" or kind.endswith("+json")):
        return
    if getattr(request.scope.get("route"), "body_field", None) is None:
        return
    raw = await request.body()
    if not MAY_HOLD_A_FAULT.search(raw):
        return
    try:
        whole_json(raw)
    except NoText as exc:
        raise RequestValidationError(
            [
                {
                    "type": _TYPES[exc.fault],
                    "loc": ("body",),
                    "msg": f"Input should be valid text: {exc.fault.value}",
                    "input": None,
                }
            ]
        ) from exc
    except ValueError:
        # No JSON, so the framework did not parse it either, with the same parser
        # on the same bytes: it read the type more narrowly (``text/x+json``,
        # ``+json``), or the route takes a file. Its own answer stands. Raised
        # from here it was a 500 to callers nobody had authenticated: 106 of 336
        # requests on 80610c399. Its test of the type is not copied here, where
        # it would drift.
        return


async def invalid_request(request: Request, exc: Exception) -> Response:
    """The framework's own 422, without what was sent."""
    assert isinstance(exc, RequestValidationError)  # noqa: S101 (registered for it alone)
    said = [{k: v for k, v in error.items() if k != "input"} for error in exc.errors()]
    return JSONResponse(status_code=422, content={"detail": jsonable_encoder(said)})
