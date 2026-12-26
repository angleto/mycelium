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

Two bodies the JSON parser accepts were answered 500 (task b77eb11c, measured on
983e654b):

- a string with half of a surrogate pair (``"\\ud800"``). It is no text: nothing
  can encode it, neither the hash of an address nor the database's driver.
  Pydantic lets it through, because the parser has already made a ``str`` of it.
  It is refused here, before any route sees it;
- ``NaN`` and ``Infinity``, which the framework's answer repeated and no JSON
  can write. This one repeats no value.
"""

from __future__ import annotations

import json
import re
from typing import Any

from fastapi import Request, Response
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from starlette.responses import JSONResponse

#: What a surrogate can come from: its escape, or its three bytes, which the
#: parser accepts though they are not UTF-8; or anything at all in the encodings
#: of two and four bytes a character, which the parser reads too and which alone
#: hold a zero byte. A pair written whole matches as well, so a match is only the
#: reason to look.
_MAY_HOLD_ONE = re.compile(rb"\\u[dD][89a-fA-F]|\xed[\xa0-\xbf]|\x00")


def whole_json(raw: bytes) -> Any:
    """``raw`` parsed, or a ``ValueError``: it is no JSON, or a string in it is
    no text. For a route that parses its own body and refuses in its own words."""
    parsed = json.loads(raw)
    if _MAY_HOLD_ONE.search(raw):
        json.dumps(parsed, ensure_ascii=False).encode()
    return parsed


async def refuse_broken_text(request: Request) -> None:
    """Dependency of every route: 422 for a JSON body with a string that is no
    text. Only a body the framework has parsed for the route is looked at, and
    only one that may hold such a string is parsed again."""
    kind = request.headers.get("content-type", "").split(";")[0].strip().lower()
    if not (kind == "application/json" or kind.endswith("+json")):
        return
    if getattr(request.scope.get("route"), "body_field", None) is None:
        return
    raw = await request.body()
    if not _MAY_HOLD_ONE.search(raw):
        return
    try:
        whole_json(raw)
    except UnicodeEncodeError as exc:
        raise RequestValidationError(
            [
                {
                    "type": "string_unicode",
                    "loc": ("body",),
                    "msg": "Input should be valid text: a string holds half of a surrogate pair",
                    "input": None,
                }
            ]
        ) from exc


async def invalid_request(request: Request, exc: Exception) -> Response:
    """The framework's own 422, without what was sent."""
    assert isinstance(exc, RequestValidationError)  # noqa: S101 (registered for it alone)
    said = [{k: v for k, v in error.items() if k != "input"} for error in exc.errors()]
    return JSONResponse(status_code=422, content={"detail": jsonable_encoder(said)})
