"""What a server process logs holds no address of a request, so no secret in one
(task 79c0f656), and no value of a request the database refused (task 23f41545).

Each process is started for real in an interpreter of its own, up to the first
thing it does after its log is set. There it sends what the service sends: a
Telegram message that is delivered, one that is refused, a delivery to a
person's webhook whose secret is in its path. Or it has the real database refuse
a recognisable value in each way a value comes back, and logs the errors in each
way they reach a line. What is read back is the whole of the process's output.

Seen failing, the first on 2.6.17 (2bc3be9b), the second on c6bf1b27: see the
commits that add them.
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
import traceback

import pytest
from asyncpg.exceptions import UniqueViolationError

from mycelium_core.process_logging import ValueFreeFormatter, without_literals, without_paths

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

async def step(*_):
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

_VALUE = "riconoscibile"

_REFUSED = """
import asyncio, gc, logging, traceback
from sqlalchemy import Enum, bindparam, text
from sqlalchemy.ext.asyncio import AsyncSession

log = logging.getLogger("mycelium.probe")
TABLE = (
    "CREATE TEMP TABLE probe (email text CONSTRAINT probe_one_email UNIQUE,"
    " n int CONSTRAINT probe_small CHECK (n < 5), id uuid)"
)
ONE_OF = Enum("a", "b", native_enum=False, validate_strings=True)
#: By the name of the case: the statement and what is bound to it.
CASES = {
    "unique": ("INSERT INTO probe (email) VALUES (:v), (:v)", dict(v="riconoscibile-1@x.test")),
    "row": (
        "INSERT INTO probe (email, n) VALUES (:v, 9)",
        dict(v="riconoscibile-2\\nriconoscibile-on-a-line-of-its-own\\n\\nTraceback riconoscibile"),
    ),
    "type": ("SELECT CAST(CAST(:v AS text) AS uuid)", dict(v="riconoscibile-3")),
    "argument": ("SELECT email FROM probe WHERE id = :v", dict(v="riconoscibile-4")),
    "batch": (
        "INSERT INTO probe (email, n) VALUES (:v, :n)",
        [dict(v=f"riconoscibile-5-{n}", n=n) for n in range(40)],
    ),
    "batch argument": (
        "INSERT INTO probe (email, n) VALUES (:v, :n)",
        [dict(v="riconoscibile-6", n=1), dict(v="riconoscibile-7", n="riconoscibile-8")],
    ),
    "column type": (
        text("SELECT email FROM probe WHERE email = :v").bindparams(bindparam("v", type_=ONE_OF)),
        dict(v="riconoscibile-11"),
    ),
    "literal": ("INSERT INTO probe (email) VALUES ('riconoscibile-9'), ('riconoscibile-9')", {}),
}

async def refused(case):
    from mycelium_core.db import get_engine

    statement, values = CASES[case]
    async with get_engine().connect() as c:
        await c.execute(text(TABLE))
        await c.execute(text(statement) if isinstance(statement, str) else statement, values)

async def flushed_twice():
    from mycelium_core.db import get_engine
    from mycelium_core.models.user import User

    async with AsyncSession(get_engine()) as s:
        s.add(User(email="riconoscibile-10@example.test"))
        try:
            await s.flush()
        except Exception:
            log.exception("case flush")
        await s.execute(text("SELECT 1"))

async def two():
    # Not a TaskGroup: the first error of one cancels the other task.
    both = await asyncio.gather(refused("row"), refused("argument"), return_exceptions=True)
    raise ExceptionGroup("two", both)

async def step(*_):
    for case in CASES:
        try:
            await refused(case)
        except Exception:
            log.exception("case %s", case)
    try:
        await flushed_twice()
    except Exception:
        log.exception("case session")

    # As uvicorn logs the start of an application that failed: text already.
    for start in (refused("unique"), refused("argument"), refused("column type"), two()):
        try:
            await start
        except Exception:
            logging.getLogger("uvicorn.error").error(traceback.format_exc())
    try:
        await two()
    except* Exception:
        log.exception("case group")
    try:
        await refused("unique")
    except Exception as exc:
        kept = exc
        log.error(f"in the words of the line: {exc}")
        try:
            raise RuntimeError(f"raised over it: {exc}") from exc
        except RuntimeError:
            log.exception("case raised over")
        try:
            raise KeyError(str(exc))
        except KeyError:
            log.exception("case raised beside")
        try:
            both = [RuntimeError(f"one: {exc}"), ValueError("its own words")]
            raise ExceptionGroup("several", both)
        except* Exception:
            log.exception("case group over it")
    log.warning("case passed: %s", kept)
    log.warning("case passed in a list: %s", [kept])
    log.warning("case passed by name: %(error)r", {"error": kept})
    log.warning(kept)
    # An error nobody awaits, which asyncio logs with the repr of the task.
    lost = asyncio.ensure_future(refused("unique"))
    await asyncio.wait([lost])
    del lost
    gc.collect()
    # And one that ends the process.
    await refused("row")
"""

#: The start of each process, with the step after its log is set (the check of
#: the schema) replaced by one of the two above. The two served by uvicorn are
#: loaded by it, so its handlers are there.
_SERVED = """
import uvicorn
config = uvicorn.Config("{module}.main:app")
config.load()
import {module}.app as service
service.verify_schema_revision = step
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
service.verify_schema_revision = step
service.main()
""",
}


def _run(process: str, step: str) -> tuple[int, str]:
    """The exit code and the whole output of ``process`` taking ``step``."""
    # At DEBUG, the lowest level the setting takes: what any other level writes
    # is among what this one writes.
    done = subprocess.run(  # noqa: S603 (this interpreter, a text written above)
        [sys.executable, "-c", step + _STARTS[process]],
        env={**os.environ, "MYCELIUM_LOG_LEVEL": "DEBUG"},
        capture_output=True,
        text=True,
        timeout=900,  # for a hang; the API took 79 s to start on a loaded machine
        check=False,
    )
    return done.returncode, done.stdout + done.stderr


@pytest.mark.parametrize("process", sorted(_STARTS))
def test_a_process_logs_no_address_of_what_it_sends(process: str) -> None:
    code, out = _run(process, _SENDS)
    assert code == 0, out[-4000:]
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


@pytest.mark.parametrize("process", sorted(_STARTS))
def test_a_process_logs_no_value_the_database_refused(process: str) -> None:
    code, out = _run(process, _REFUSED)
    assert [line for line in out.splitlines() if _VALUE in line] == []
    assert code == 1, out[-4000:]  # the last error ended the process
    # Every case was logged, the last with nothing after it but its traceback.
    said = {name: out.split(f"case {name}\n", 1)[1].split("case ", 1)[0] for name in _CASES}
    # What failed is still there: the class, the SQLSTATE, the constraint, the
    # statement.
    for name, words in _CASES.items():
        assert [w for w in words if w not in said[name]] == [], said[name]
    for line in ("passed: ", "passed in a list: ", "passed by name: "):
        assert "SQLSTATE 23505, constraint probe_one_email" in out.split(f"case {line}", 1)[1]
    assert "Task exception was never retrieved" in out
    assert out.count("Traceback (most recent call last)") > len(_CASES)


_INSERT = "INSERT INTO probe (email"
_CASES = {
    "unique": ["UniqueViolationError", "SQLSTATE 23505", "constraint probe_one_email", _INSERT],
    "row": ["CheckViolationError", "SQLSTATE 23514", "constraint probe_small", _INSERT],
    "type": ["InvalidTextRepresentationError", "SQLSTATE 22P02", "SELECT CAST(CAST($1"],
    "argument": ["asyncpg.exceptions.DataError", "SELECT email FROM probe WHERE id = $1"],
    "batch": ["CheckViolationError", "constraint probe_small", _INSERT],
    "batch argument": ["asyncpg.exceptions.DataError", _INSERT],
    "column type": ["sqlalchemy.exc.StatementError: LookupError", "SELECT email FROM probe"],
    "literal": ["constraint probe_one_email", "INSERT INTO probe (email) VALUES (?), (?)"],
    "flush": ["sqlalchemy.exc.", "SQLSTATE", "INSERT INTO users"],
    "session": ["sqlalchemy.exc.PendingRollbackError"],
    "raised over": ["RuntimeError: raised over it: ", "constraint probe_one_email", _INSERT],
    "raised beside": ["KeyError: ", "constraint probe_one_email", _INSERT],
    "group": ["CheckViolationError", "constraint probe_small", "asyncpg.exceptions.DataError"],
    "group over it": ["RuntimeError: one: ", "ValueError: its own words"],
}


def test_no_copy_of_the_databases_words_is_left() -> None:
    refused = UniqueViolationError("duplicate key")
    refused.detail = f'Key (e)=(it\'s "{_VALUE}"\nand é {_VALUE}) already exists.'
    refused.add_note(f"a note with {_VALUE}")
    over = RuntimeError(f"over it: {refused}")
    refused.__cause__, over.__context__ = over, refused  # and a chain that turns on itself
    for error in (
        refused,
        over,
        ExceptionGroup("outer", [ExceptionGroup(f"inner {refused}", [over, refused])]),
        RuntimeError(KeyError(str(refused)), refused),
    ):
        record = logging.LogRecord(
            "n", logging.ERROR, "", 1, "%r %s", (error, {"k": [error]}), None
        )
        record.exc_info = (type(error), error, error.__traceback__)
        said = ValueFreeFormatter(logging.Formatter()).format(record)
        assert _VALUE not in said and "SQLSTATE 23505" in said, said


def test_an_error_that_is_not_the_databases_is_printed_as_python_does() -> None:
    try:
        try:
            raise ValueError("a cause\non two lines")
        except ValueError as cause:
            raise ExceptionGroup("several", [KeyError("k"), OSError(2, "gone")]) from cause
    except ExceptionGroup as raised:
        error = raised
    plain = "".join(traceback.format_exception(error)).rstrip("\n")
    record = logging.LogRecord("n", logging.ERROR, "", 1, "said", None, None)
    record.exc_info = (type(error), error, error.__traceback__)
    assert ValueFreeFormatter(logging.Formatter()).format(record) == f"said\n{plain}"
    assert record.exc_text is None and record.exc_info[1] is error  # for the other handlers


@pytest.mark.parametrize(
    ("statement", "kept"),
    [
        ("SELECT a FROM t WHERE b = $1 AND c1 = 12.5", "SELECT a FROM t WHERE b = $1 AND c1 = ?"),
        ("VALUES ('it''s', E'a\\'b', '')", "VALUES (?, ?, ?)"),
        ("UPDATE \"it's\" SET a = 'x' -- it's\nWHERE b", 'UPDATE "it\'s" SET a = ? ?\nWHERE b'),
        ("DO $x$ a 'b' $$ $x$; SELECT $$c$$ /* 'd */, 'e'", "DO ?; SELECT ? ?, ?"),
        ("SELECT 'never closed, 1", "SELECT ?"),
    ],
)
def test_a_statement_keeps_its_names_and_loses_its_literals(statement: str, kept: str) -> None:
    assert without_literals(statement) == kept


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
