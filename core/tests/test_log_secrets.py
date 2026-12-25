"""What a server process logs holds no address of a request, so no secret in one
(task 79c0f656).

Each process is started for real in an interpreter of its own, up to the first
thing it does after its log is set, and there it sends what the service sends: a
Telegram message that is delivered, one that is refused, a delivery to a
person's webhook whose secret is in its path. What is read back is the whole of
the process's output.

Seen failing on 2.6.17 (2bc3be9b): see the commit that adds it.
"""

from __future__ import annotations

import os
import subprocess
import sys

import pytest

from mycelium_core.process_logging import without_paths

_TOKEN = "123456789:AAF-made-up-token-of-a-test-bot-0001"
_IN_PATH = "T0000-B0000-made-up-webhook-secret"
_SAID = "the application's own line"

_SENDS = f"""
import asyncio, logging, sys
import httpx

def answer(request):
    if "refused" in request.content.decode():
        return httpx.Response(401, json={{"ok": False}})
    return httpx.Response(200, json={{"ok": True, "result": {{"message_id": 1}}}})

async def public(host, port):
    return ["93.184.216.34"]

async def sends(*_):
    from mycelium_core.services.webhooks import DefaultSender
    from mycelium_core.telegram_client import HttpxTelegramApi

    log = logging.getLogger("mycelium.probe")
    log.info({_SAID!r})
    net = httpx.MockTransport(answer)
    bot = HttpxTelegramApi(bot_token={_TOKEN!r}, timeout_seconds=5, transport=net)
    await bot.send_message(chat_id=1, text="delivered")
    try:
        await bot.send_message(chat_id=1, text="refused")
    except httpx.HTTPError:
        log.exception("reply failed")
    url = "https://hooks.example.com/services/{_IN_PATH}"
    sent = await DefaultSender(inner=net, resolve=public).send(
        url=url, headers={{}}, body=b"{{}}", timeout_s=5
    )
    assert sent.ok, sent
    async with httpx.AsyncClient(transport=net) as c:
        try:
            (await c.post(url, content=b"refused")).raise_for_status()
        except httpx.HTTPError:
            log.exception("delivery failed")
            # An error whose own text quotes the address, on the logger whose
            # handler is uvicorn's and not the root's.
            logging.getLogger("uvicorn.error").exception("Exception in ASGI application")
    logging.getLogger("uvicorn.access").info(
        '%s - "%s %s HTTP/%s" %d', "203.0.113.7:1", "POST", "/telegram/webhook", "1.1", 200
    )
    sys.stdout.flush()
    raise SystemExit(0)
"""

#: The start of each process, with the step after its log is set (the check of
#: the schema) replaced by the sends. The two served by uvicorn are loaded by
#: it, so its handlers are there.
_SERVED = """
import uvicorn
config = uvicorn.Config("{module}.main:app")
config.load()
import {module}.app as service
service.verify_schema_revision = sends
from {module}.main import app

async def start():
    async with app.router.lifespan_context(app):
        pass

asyncio.run(start())
"""
_STARTS = {
    "api": _SERVED.format(module="mycelium_api"),
    "sdi-inbound": _SERVED.format(module="mycelium_sdi_inbound"),
    "worker": """
import mycelium_worker.main as service
service.verify_schema_revision = sends
service.main()
""",
}


@pytest.mark.parametrize("process", sorted(_STARTS))
def test_a_process_logs_no_address_of_what_it_sends(process: str) -> None:
    # At DEBUG, the lowest level the setting takes: what any other level writes
    # is among what this one writes.
    done = subprocess.run(  # noqa: S603 (this interpreter, a text written above)
        [sys.executable, "-c", _SENDS + _STARTS[process]],
        env={**os.environ, "MYCELIUM_LOG_LEVEL": "DEBUG"},
        capture_output=True,
        text=True,
        timeout=300,  # for a hang; the API took 79 s to start on a loaded machine
        check=False,
    )
    out = done.stdout + done.stderr
    assert done.returncode == 0, out[-4000:]
    # The log was on, and the failures are in it with their tracebacks.
    assert _SAID in out
    assert "telegram sendMessage failed: HTTP 401" in out
    assert "delivery failed" in out and "https://hooks.example.com/..." in out
    assert out.count("Traceback (most recent call last)") >= 2
    # The HTTP clients do not announce their requests, even with the address cut.
    assert "HTTP Request:" not in out
    # Neither the secrets nor the addresses that hold them.
    assert _TOKEN not in out
    assert "api.telegram.org/" not in out.replace("api.telegram.org/...", "")
    assert _IN_PATH not in out


@pytest.mark.parametrize(
    ("line", "kept"),
    [
        ("POST https://a.example/x/y?z=1 done", "POST https://a.example/... done"),
        ("for url 'https://a.example/x'\nnext", "for url 'https://a.example/...'\nnext"),
        ("https://a.example", "https://a.example"),
        ("https://a.example:8443?token=t", "https://a.example:8443/..."),
        ("postgresql+asyncpg://user:p@ss@db:5432/app", "postgresql+asyncpg://db:5432/..."),
        ('{"client_id": "https://a.example/c.json"}', '{"client_id": "https://a.example/..."}'),
        ("a note: nothing here / at all", "a note: nothing here / at all"),
    ],
)
def test_an_address_keeps_its_scheme_and_its_host(line: str, kept: str) -> None:
    assert without_paths(line) == kept
    assert without_paths(kept) == kept


async def test_the_webhook_is_registered_with_its_secret_beside_the_address(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mycelium_core import bootstrap_telegram, telegram_client
    from mycelium_core.config import get_settings

    registered: dict[str, str] = {}

    class _Bot:
        async def set_webhook(
            self, *, url: str, secret_token: str
        ) -> telegram_client.TelegramSetWebhookResult:
            registered.update(url=url, secret_token=secret_token)
            return telegram_client.TelegramSetWebhookResult(ok=True, description="")

    for name, value in {
        "BOT_TOKEN": _TOKEN,
        "BOT_USERNAME": "a_test_bot",
        "WEBHOOK_SECRET": _IN_PATH,
        "WEBHOOK_BASE_URL": "https://app.example.com/",
    }.items():
        monkeypatch.setenv(f"MYCELIUM_TELEGRAM_{name}", value)
    monkeypatch.setattr(bootstrap_telegram, "get_telegram_api", _Bot)
    get_settings.cache_clear()
    try:
        said = await bootstrap_telegram.run()
    finally:
        monkeypatch.undo()
        get_settings.cache_clear()
    assert registered == {
        "url": "https://app.example.com/api/telegram/webhook",
        "secret_token": _IN_PATH,
    }
    assert _IN_PATH not in said
