"""What a caller is told of an error nobody handled, and what the log is.

The two halves of one rule, for every surface: the caller gets a stable code and
the identifier of its request, and nothing of the error, because its text holds
whatever the code that failed was holding (a statement of the database with its
parameters, a path, a value of somebody else's); the log gets the error under
the same identifier. A surface adds only the shape its protocol wants.

What the log keeps of the error is decided in one place for the whole process,
:mod:`mycelium_core.process_logging`.
"""

from __future__ import annotations

import logging
import uuid
from typing import Any


def correlation_id(request: Any) -> str:
    """The identifier the API's middleware gave ``request``, an ASGI request
    object. A fresh one when there is none: a call that came with no request, a
    unit test's or a script's."""
    given = getattr(getattr(request, "state", None), "correlation_id", None)
    return given if isinstance(given, str) else mint()


def mint() -> str:
    return uuid.uuid4().hex


def internal_error(
    error: BaseException, *, correlation_id: str, log: logging.Logger, where: str
) -> dict[str, str]:
    """Log ``error`` and return the body that answers it. ``where`` says which
    call it was, in words that hold no value of the caller's."""
    log.error("unhandled error correlation_id=%s %s", correlation_id, where, exc_info=error)
    return {"code": "internal", "detail": "internal error", "correlation_id": correlation_id}


__all__ = ["correlation_id", "internal_error", "mint"]
