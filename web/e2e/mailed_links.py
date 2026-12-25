"""Prints the links the server mails, for the browser tests that open them
(``mailed-links.spec.ts``).

No mail leaves the API under test, so this asks the service for the two mails,
on the database that API serves, with a mailer that keeps them. Prints one JSON
object: ``{email, password, verify, reset}``, for an account of its own.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

os.environ["MYCELIUM_REQUIRE_EMAIL_VERIFICATION"] = "true"
os.environ["MYCELIUM_FRONTEND_BASE_URL"] = os.environ.get(
    "MYCELIUM_E2E_BASE_URL", "http://localhost:5173"
)

from mycelium_core.services import auth
from mycelium_core.services.mailer import OutboundEmail, set_mailer


class _Kept:
    def __init__(self) -> None:
        self.links: list[str] = []

    async def send(self, message: OutboundEmail) -> None:
        self.links += re.findall(r"https?://\S+", message.body)


async def _with_its_mail(ask: Callable[..., Awaitable[object]], **asked: str) -> None:
    """Ask, then do what the request leaves for after its answer."""
    left: list[tuple[Any, ...]] = []
    await ask(**asked, after=lambda *work: left.append(work))
    for run, *arguments in left:
        await run(*arguments)


async def main() -> dict[str, str]:
    kept = _Kept()
    set_mailer(kept)
    email, password = f"mailed-{uuid.uuid4().hex[:10]}@example.com", "First-password-1"
    await _with_its_mail(auth.open_signup, email=email, password=password, org_name="Mailed")
    await _with_its_mail(auth.request_password_reset, email=email)
    verify, reset = kept.links
    return {"email": email, "password": password, "verify": verify, "reset": reset}


if __name__ == "__main__":
    print(json.dumps(asyncio.run(main())))
