"""What the hooks send of a turn, and how the relay ends a session
(docs/adr/0079, amendment of 2026-12-08).

Pinned here: the prompt and the answer are sent at every turn, redacted
before they leave the machine; the CLI's limits are the server's; a relay
asks for closes and ends its process when given one, by SIGTERM, and by
force when the process ignores it, reporting delivered only once it is
gone. The server side is in core/tests/test_session_row.py.
"""

from __future__ import annotations

import datetime as dt
import io
import json
import os
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from mycelium_cli import agent_host, redact, session_hook, session_relay
from mycelium_cli import session_sync as sync


@pytest.fixture(autouse=True)
def _state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("MYCELIUM_STATE_DIR", str(tmp_path / "state"))
    return tmp_path / "state"


# ---------------------------------------------------------------------------
# Redaction
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "secret",
    [
        "mycelium_at_" + "A1b2C3d4E5f6G7h8I9j0kLmN",
        "sk-ant-api03-" + "abcdefghijklmnopqrstuvwx",
        "sk-proj-" + "abcdefghijklmnopqrstuvwx",
        "ghp_" + "a" * 36,
        "github_pat_" + "a" * 40,
        "glpat-" + "a" * 20,
        "xoxb-" + "1234567890-abcdef",
        "sk_live_" + "a" * 24,
        "AIza" + "a" * 35,
        "AKIA" + "ABCDEFGHIJKLMNOP",
        "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U",
    ],
)
def test_a_prefixed_credential_never_leaves_the_machine(secret: str) -> None:
    out = redact.redact(f"run it with {secret} please")
    assert secret not in out
    assert out == f"run it with {redact.MARK} please"


def test_assignments_bearer_urls_and_keys_are_redacted_and_their_names_kept() -> None:
    text = (
        "export MYCELIUM_TOKEN=abc123def456\n"
        'cfg = {"api_key": "s3cr3t-value"}\n'
        "curl -H 'Authorization: Bearer abcdefghijklmnopqrstuvwxyz'\n"
        "psql postgres://app:hunter2hunter2@db:5432/x\n"
        "-----BEGIN OPENSSH PRIVATE KEY-----\nb3BlbnNzaC1rZXk\n-----END OPENSSH PRIVATE KEY-----\n"
    )
    out = redact.redact(text)
    for gone in ("abc123def456", "s3cr3t-value", "abcdefghijklmnopqrstuvwxyz", "hunter2", "b3Blbn"):
        assert gone not in out
    assert "MYCELIUM_TOKEN=[redacted]" in out
    assert '"api_key": "[redacted]"' in out
    assert "postgres://app:[redacted]@db:5432/x" in out


@pytest.mark.parametrize(
    "prose",
    [
        "max_tokens: 4096 and sk-learn are fine",
        "The token budget is spent; the password field is empty.",
        "https://example.test/a?b=c",
        "Stato: consegnato il branch, la CI la lanci tu?",
        # What the configuration-style rule must not take: a count, a call,
        # a type, a URL, a function's name, a value made of letters only.
        "max_tokens: 100000",
        "secret_hash = HMAC-SHA256(pepper, raw)",
        "token = create_token(user)",
        "password: string;",
        'TOKEN_URL = "https://oauth2.example.test/token"',
        "the password: see the vault entry",
        "api_key: None",
    ],
)
def test_ordinary_text_is_left_alone(prose: str) -> None:
    assert redact.redact(prose) == prose


#: A value made up for these tests, built so no line holds it whole.
_V = "hunter2" + "hunter2"


@pytest.mark.parametrize(
    ("text", "kept"),
    [
        (f"password: {_V}", "password: [redacted]"),
        (f"  db_password: '{_V}'", "  db_password: '[redacted]'"),
        (f"aws_access_key_id = {_V}", "aws_access_key_id = [redacted]"),
        (f'token = "{_V}"', 'token = "[redacted]"'),
        (f"CLIENT_SECRET= {_V} # rotated", "CLIENT_SECRET= [redacted] # rotated"),
        ("Authorization: Basic " + "dXNlcjpo" + "dW50ZXIy", "Authorization: Basic [redacted]"),
        (
            '"Authorization": "Basic ' + "dXNlcjpo" + 'dW50ZXIy"',
            '"Authorization": "Basic [redacted]"',
        ),
    ],
)
def test_a_secret_in_a_configuration_file_keeps_its_name_and_loses_its_value(
    text: str, kept: str
) -> None:
    assert redact.redact(text) == kept


@pytest.mark.parametrize(
    "text",
    [
        # Letters only, or a quoted passphrase with spaces: not recognised.
        # Taking them would also take every message and label code assigns
        # to such names (the module's docstring has the measurement).
        "password: changeme",
        'password = "correct horse battery staple"',
    ],
)
def test_what_the_configuration_rule_leaves_is_known(text: str) -> None:
    assert redact.redact(text) == text


def test_a_long_answer_keeps_its_head_and_its_end() -> None:
    text = "STATUS\n" + "x" * 30_000 + "\nQUESTION?"
    out = session_hook.clip(text, 16_000, head=4_000)
    assert len(out) == 16_000
    assert out.startswith("STATUS") and out.endswith("QUESTION?")


# ---------------------------------------------------------------------------
# What the hook sends
# ---------------------------------------------------------------------------


def _run_hook(payload: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> int:
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    monkeypatch.setattr("sys.stdout", io.StringIO())
    return session_hook.main([])


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    monkeypatch.setattr(sync, "logged_in", lambda: True)
    monkeypatch.setattr(
        sync,
        "report",
        lambda _r, _c, a, b, **k: out.append({"attention": a, "blocked_on": b, **k}),
    )
    monkeypatch.setattr(sync, "reconcile", lambda **_k: False)
    return out


def test_every_prompt_is_sent_redacted_even_when_the_session_was_already_working(
    monkeypatch: pytest.MonkeyPatch, sent: list[dict[str, Any]]
) -> None:
    agent_host.save_state(agent_host.HookState("s-1", "sid", "working:"))
    _run_hook(
        {
            "hook_event_name": "UserPromptSubmit",
            "session_id": "s-1",
            "prompt": "deploy with GITHUB_TOKEN=ghp_" + "a" * 36,
        },
        monkeypatch,
    )
    assert sent == [
        {
            "attention": "working",
            "blocked_on": None,
            "agent": "claude_code",
            "prompt": "deploy with GITHUB_TOKEN=[redacted]",
        }
    ]


def test_the_answer_a_turn_ends_with_is_sent_with_your_turn(
    monkeypatch: pytest.MonkeyPatch, sent: list[dict[str, Any]]
) -> None:
    agent_host.save_state(agent_host.HookState("s-2", "sid", "your_turn:"))
    _run_hook(
        {
            "hook_event_name": "Stop",
            "session_id": "s-2",
            "last_assistant_message": "Stato: fatto.\n\nProcedo?",
        },
        monkeypatch,
    )
    assert sent == [
        {
            "attention": "your_turn",
            "blocked_on": None,
            "agent": "claude_code",
            "reply": "Stato: fatto.\n\nProcedo?",
        }
    ]


def test_a_stop_without_the_answer_sends_only_a_change_of_state(
    monkeypatch: pytest.MonkeyPatch, sent: list[dict[str, Any]]
) -> None:
    """An older host passes no answer: nothing new to say on a repeat."""
    agent_host.save_state(agent_host.HookState("s-3", "sid", "your_turn:"))
    _run_hook({"hook_event_name": "Stop", "session_id": "s-3"}, monkeypatch)
    assert sent == []


def test_a_prompt_and_its_answer_name_the_same_turn(
    monkeypatch: pytest.MonkeyPatch, sent: list[dict[str, Any]]
) -> None:
    """The payloads as Claude Code 2.1.340 passes them: ``prompt_id`` on
    ``UserPromptSubmit`` and the same value on the ``Stop`` of that turn.
    The server pairs the two by it, not by arrival."""
    agent_host.save_state(agent_host.HookState("s-4", "sid", "your_turn:"))
    pid = "69e7362a-dbd8-4381-8a49-96d0c0a3b3fc"
    _run_hook(
        {
            "hook_event_name": "UserPromptSubmit",
            "session_id": "s-4",
            "prompt_id": pid,
            "prompt": "tre",
        },
        monkeypatch,
    )
    _run_hook(
        {
            "hook_event_name": "Stop",
            "session_id": "s-4",
            "prompt_id": pid,
            "last_assistant_message": "fatto",
            "stop_hook_active": False,
        },
        monkeypatch,
    )
    assert [(m.get("prompt"), m.get("reply"), m.get("turn")) for m in sent] == [
        ("tre", None, pid),
        (None, "fatto", pid),
    ]


def test_the_turn_reaches_the_request(monkeypatch: pytest.MonkeyPatch) -> None:
    bodies: list[dict[str, Any]] = []

    class _Client:
        def __enter__(self) -> _Client:
            return self

        def __exit__(self, *_a: object) -> None:
            return None

        def post(self, _path: str, json: dict[str, Any]) -> httpx.Response:
            bodies.append(json)
            return httpx.Response(200, json={})

    agent_host.save_state(agent_host.HookState("s-5", "sid", "working:"))
    monkeypatch.setattr(sync, "client", lambda **_k: _Client())
    monkeypatch.setattr(sync, "get_json", lambda _r: {})
    sync.report("s-5", "/w", "your_turn", None, reply="fatto", turn="k1")
    assert bodies[0]["turn"] == "k1" and bodies[0]["reply"] == "fatto"


def test_the_cli_limits_are_the_servers() -> None:
    from mycelium_core.models import agent_session_exchange as server

    assert session_hook.MAX_PROMPT_CHARS == server.MAX_PROMPT_CHARS
    assert session_hook.MAX_REPLY_CHARS == server.MAX_REPLY_CHARS


# ---------------------------------------------------------------------------
# The relay ends its session
# ---------------------------------------------------------------------------


@pytest.fixture
def host() -> Iterator[subprocess.Popen[bytes]]:
    """A stand-in for the Claude Code process: a child that ends on
    SIGTERM, as the real one was measured to."""
    p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    yield p
    if p.poll() is None:
        p.kill()
    p.wait()


@pytest.fixture
def stubborn() -> Iterator[subprocess.Popen[bytes]]:
    """A process that ignores SIGTERM."""
    p = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import signal, sys, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
            "print('ready', flush=True); time.sleep(60)",
        ],
        stdout=subprocess.PIPE,
    )
    assert p.stdout is not None and p.stdout.readline().strip() == b"ready"
    yield p
    if p.poll() is None:
        p.kill()
    p.wait()
    p.stdout.close()


class _Server:
    def __init__(self, message: dict[str, Any] | None) -> None:
        self.message = message
        self.claims: list[dict[str, Any]] = []
        self.outcomes: list[dict[str, Any]] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if request.url.path == "/sessions/messages/claim":
            self.claims.append(body)
            message, self.message = self.message, None
            return httpx.Response(200, json={"message": message})
        self.outcomes.append(body)
        return httpx.Response(200, json={})


def _relay(server: _Server, pid: int) -> session_relay.Relay:
    agent_host.save_state(agent_host.HookState("host-a", "sid-a", "working:"))
    inbox = session_relay.Inbox(socket_path="/nonexistent", token="t", host_pid=pid)
    session_relay.point(pid, "host-a")
    return session_relay.Relay(
        inbox, httpx.Client(transport=httpx.MockTransport(server.handle), base_url="http://t")
    )


def _reap(p: subprocess.Popen[bytes]) -> None:
    # A child the test owns stays a zombie, which signal 0 still finds,
    # until it is waited on; the real host is not the relay's child.
    deadline = time.monotonic() + 5
    while p.poll() is None and time.monotonic() < deadline:
        time.sleep(0.05)


def test_the_relay_asks_for_closes(host: subprocess.Popen[bytes]) -> None:
    server = _Server(None)
    _relay(server, host.pid).poll()
    assert server.claims == [{"session_id": "sid-a", "kinds": ["text", "close"]}]


def test_a_close_ends_the_process_and_is_reported_once_it_is_gone(
    host: subprocess.Popen[bytes], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(session_relay, "alive", lambda pid: host.poll() is None)
    server = _Server({"id": "m-1", "kind": "close", "text": ""})

    _relay(server, host.pid).poll()

    _reap(host)
    assert host.returncode == -15  # SIGTERM, as an exit typed in the session
    assert server.outcomes == [{"message_id": "m-1", "delivered": True, "failure": None}]


def test_a_process_that_ignores_the_close_is_ended_by_force(
    stubborn: subprocess.Popen[bytes], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(session_relay, "alive", lambda pid: stubborn.poll() is None)
    monkeypatch.setattr(session_relay, "CLOSE_GRACE_S", 0.5)
    server = _Server({"id": "m-2", "kind": "close", "text": ""})

    _relay(server, stubborn.pid).poll()

    _reap(stubborn)
    assert stubborn.returncode == -9
    assert server.outcomes == [{"message_id": "m-2", "delivered": True, "failure": None}]


def test_a_process_that_cannot_be_ended_is_reported_as_a_failure(
    host: subprocess.Popen[bytes], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The server closes a session only on delivered: a relay that could
    not end it must say so, or the page would drop a session still running."""
    monkeypatch.setattr(session_relay, "alive", lambda pid: True)
    monkeypatch.setattr(session_relay, "CLOSE_GRACE_S", 0.2)
    monkeypatch.setattr(session_relay, "_KILL_WAIT_S", 0.2)
    monkeypatch.setattr(os, "kill", lambda pid, sig: None)
    server = _Server({"id": "m-3", "kind": "close", "text": ""})

    _relay(server, host.pid).poll()

    [outcome] = server.outcomes
    assert outcome["delivered"] is False
    assert "still running" in outcome["failure"]


# ---------------------------------------------------------------------------
# The terminal view
# ---------------------------------------------------------------------------


def test_the_terminal_view_draws_every_group_the_server_sends() -> None:
    from mycelium_cli.cmds import session as session_cmd
    from mycelium_core.services.agent_sessions import GROUPS

    assert session_cmd.GROUPS == GROUPS


def test_the_terminal_view_names_what_a_session_delivered_with_its_state() -> None:
    from mycelium_cli.cmds import session as session_cmd

    row = {
        "touched": [{"task_id": "t1", "title": "Fix the sweep", "state": "verify"}],
        "touched_more": 2,
        "held": [
            {"task_id": "t1", "title": "Fix the sweep"},
            {"task_id": "t2", "title": "Write the ADR"},
        ],
    }
    now = dt.datetime(2026, 12, 13, 12, 0, tzinfo=dt.UTC)
    assert session_cmd.tasks_words(row, now) == "Fix the sweep (verify), Write the ADR, +2"


def test_the_terminal_view_says_how_long_a_stale_hold_went_without_a_write() -> None:
    from mycelium_cli.cmds import session as session_cmd

    now = dt.datetime(2026, 12, 13, 12, 0, tzinfo=dt.UTC)
    row = {
        "touched": [{"task_id": "t1", "title": "Fix the sweep", "state": "in_progress"}],
        "held": [
            {
                "task_id": "t1",
                "title": "Fix the sweep",
                "stale": True,
                "idle_since": "2026-12-13T11:20:00Z",
            },
            {
                "task_id": "t2",
                "title": "Write the ADR",
                "stale": True,
                "idle_since": "2026-12-13T11:18:00Z",
            },
            {
                "task_id": "t3",
                "title": "Fresh",
                "stale": False,
                "idle_since": "2026-12-13T11:59:00Z",
            },
        ],
    }
    assert session_cmd.tasks_words(row, now) == (
        "Fix the sweep (in_progress, nothing written 40 min), "
        "Write the ADR (held, nothing written 42 min), Fresh"
    )
