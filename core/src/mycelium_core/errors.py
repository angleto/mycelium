"""Domain exceptions.

Raised by the service layer and mapped by adapters (api/mcp) to error
codes. Each error carries a stable ``MessageCode`` plus parameters; no
hardcoded user-facing text here (docs/adr/0017). ``ConflictError`` maps
to HTTP 409 (optimistic concurrency, docs/adr/0002).
"""

from __future__ import annotations

from typing import Any, Self

from mycelium_core.i18n import DEFAULT_LOCALE, MessageCode, render


class DomainError(Exception):
    """Base of all domain errors. Holds a machine code + params.

    ``wording`` is the catalogue entry the sentence for a person is rendered
    from: the code's own, unless the error was built with :meth:`worded`."""

    def __init__(self, code: MessageCode, /, **params: Any) -> None:
        self.code = code
        self.wording = code
        self.params = params
        super().__init__(render(code, DEFAULT_LOCALE, **params))

    @classmethod
    def worded(cls, code: MessageCode, wording: MessageCode, /, **params: Any) -> Self:
        """The same refusal, worded for the client that met it. The code
        stays what a caller branches on; only the sentence changes. Used
        for a write with no worker from the browser extension
        (``task.write.needs_worker``): an extension too old to open a worker
        shows the server's sentence as it comes, and the code's own sentence
        tells an agent how to open one, which nobody in the panel can do."""
        error = cls(code, **params)
        error.wording = wording
        error.args = (render(wording, DEFAULT_LOCALE, **params),)
        return error


class NotFoundError(DomainError):
    """Entity missing or not visible in the current tenant context."""


class ConflictError(DomainError):
    """Write on a stale version: optimistic concurrency (409)."""


class UnprocessableError(DomainError):
    """Well-formed request the server cannot act on (HTTP 422). The base
    gate passed but the unified diff is malformed or does not apply to the
    live body; re-downloading the body would not help (unlike a stale
    ConflictError). See services/text_patch.py."""


class AuthError(DomainError):
    """Invalid credentials or missing/expired token (401)."""


class ForbiddenError(DomainError):
    """Insufficient role in the current org context (403)."""


class LockedError(DomainError):
    """Account temporarily locked (repeated failed logins): HTTP 423.
    Distinct from AuthError so clients can stop retrying (ADR-0024)."""


class QuotaExceededError(DomainError):
    """Rate/volume quota exhausted: HTTP 429. The event-bus anti-runaway
    cap on an actor's emissions (ADR-0036 / c19b5489)."""


def jsonable_params(params: dict[str, Any]) -> dict[str, Any]:
    """Coerce ``DomainError.params`` to JSON-safe values so an adapter
    can embed them in a structured error envelope without the serializer
    choking on a UUID/Decimal/datetime. Lists/tuples and dicts are
    coerced element-wise; anything else falls back to ``str()``."""

    def _coerce(v: Any) -> Any:
        if v is None or isinstance(v, (str, int, float, bool)):
            return v
        if isinstance(v, (list, tuple)):
            return [_coerce(x) for x in v]
        if isinstance(v, dict):
            return {str(k): _coerce(x) for k, x in v.items()}
        return str(v)

    return {k: _coerce(v) for k, v in params.items()}
