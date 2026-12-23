"""What a failed call to a model provider says about the key and the model.

Both probes that check a workspace's own key before storing it
(``llm_resolver``, ``embedder_resolver``) read their failure here. Each
refuses to store the key in every case; what differs is what the person is
told to change. Blaming the key for everything sent them to replace a valid
one when the model was the fault, or the provider was down.
"""

from __future__ import annotations

import httpx

from mycelium_core.errors import DomainError
from mycelium_core.i18n import MessageCode


def refusal(exc: Exception, *, model: str) -> DomainError:
    """The error to raise for ``exc``, raised by a call that asked for
    ``model``."""
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        if status in (401, 403):
            return DomainError(MessageCode.PROVIDER_KEY_INVALID)
        # Scaleway says it with a 422 and the words MODEL NOT FOUND (seen
        # live on 2 July 2026); OpenAI and Anthropic with a 404.
        said = exc.response.text.lower().replace("_", " ")
        if status == 404 or (status in (400, 422) and "model not found" in said):
            return DomainError(MessageCode.PROVIDER_MODEL_NOT_FOUND, model=model)
    return DomainError(MessageCode.PROVIDER_CHECK_FAILED)
