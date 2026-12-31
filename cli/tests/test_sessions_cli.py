"""The CLI side of the sessions a person steers (docs/adr/0078).

What the CLI owns, and what these tests pin: reading the host's registry and
refusing a shape it does not know; naming a project the way a person does;
the hook saying nothing when nothing changed, never failing the session, and
handing the agent its key; the settings merge leaving other hooks alone; the
words a row is drawn with; a stale key not costing the shell its worker.
The server's behaviour is tested against Postgres in core/tests.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import io
import json
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

from agent_harness_adapters import discovery
from agent_harness_adapters.adapter import HostRegistryError
from agent_harness_adapters.hosts import claude_code as claude_host
from agent_harness_adapters.vocabulary import LiveSession, StartSource
from mycelium_cli import agent_host, launcher, reset_shadow, session_hook
from mycelium_cli import session_sync as sync
from mycelium_cli.cmds import session as session_cmd
from mycelium_cli.cmds import worker as worker_cmd
from mycelium_cli.main import app

runner = CliRunner()


@pytest.fixture(autouse=True)
def _state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("MYCELIUM_STATE_DIR", str(tmp_path / "state"))
    return tmp_path / "state"


# ---------------------------------------------------------------------------
# The registry
# ---------------------------------------------------------------------------


def _registry(*rows: dict[str, Any]) -> str:
    return json.dumps(list(rows))


def test_the_registry_is_read_with_its_waiting_reason() -> None:
    rows = claude_host.parse_registry(
        _registry(
            {
                "pid": 10,
                "cwd": "/w/humus",
                "kind": "interactive",
                "startedAt": 1,
                "sessionId": "s-1",
                "status": "waiting",
                "waitingFor": "permission prompt",
                "name": "humus-31",
            },
            # Not started yet: nothing to show, and nothing to key it by.
            {"cwd": "/w/x", "kind": "background", "startedAt": 2},
        )
    )
    assert [(r.host_ref, r.status, r.waiting_for, r.name) for r in rows] == [
        ("s-1", "waiting", "permission prompt", "humus-31")
    ]


@pytest.mark.parametrize(
    "raw",
    [
        "not json",
        json.dumps({"sessions": []}),
        _registry({"kind": "interactive"}),
        _registry({"cwd": "/w", "kind": "interactive", "sessionId": "s", "status": "sleeping"}),
    ],
)
def test_a_registry_shape_this_cli_does_not_know_is_an_error_naming_the_command(
    raw: str,
) -> None:
    with pytest.raises(HostRegistryError) as exc:
        claude_host.parse_registry(raw)
    assert "claude agents --json" in str(exc.value)


@pytest.mark.parametrize(
    ("status", "waiting_for", "expected"),
    [
        ("waiting", "permission prompt", ("blocked", "permission")),
        ("waiting", "sandbox request", ("blocked", "permission")),
        ("waiting", "input needed", ("blocked", "question")),
        ("waiting", "dialog open", ("blocked", "question")),
        ("idle", None, ("your_turn", None)),
        ("busy", None, ("working", None)),
    ],
)
def test_the_hosts_status_becomes_the_servers_attention(
    status: str, waiting_for: str | None, expected: tuple[str, str | None]
) -> None:
    live = LiveSession("s", 1, "/w", "interactive", status, waiting_for, None)  # type: ignore[arg-type]  # parametrized literal
    assert discovery.attention_of(live) == expected


def _git(*args: str, cwd: Path) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)  # noqa: S603, S607  # a literal git argv against a temporary repository


def test_a_project_is_named_after_its_repository_and_a_worktree_after_both(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "mycelium"
    repo.mkdir()
    _git("init", "-q", cwd=repo)
    _git(
        "-c",
        "user.email=t@e",
        "-c",
        "user.name=t",
        "commit",
        "-q",
        "--allow-empty",
        "-m",
        "x",
        cwd=repo,
    )
    _git("worktree", "add", "-q", str(tmp_path / "wt" / "sessions"), cwd=repo)
    (repo / "sub").mkdir()

    assert agent_host.project_name(str(repo / "sub")) == "mycelium"
    assert agent_host.project_name(str(tmp_path / "wt" / "sessions")) == "mycelium · sessions"
    plain = tmp_path / "notes"
    plain.mkdir()
    assert agent_host.project_name(str(plain)) == "notes"


# ---------------------------------------------------------------------------
# The hook
# ---------------------------------------------------------------------------


def _run_hook(
    payload: dict[str, Any], monkeypatch: pytest.MonkeyPatch, *args: str
) -> tuple[int, str]:
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    buf = io.StringIO()
    monkeypatch.setattr("sys.stdout", buf)
    code = session_hook.main(list(args))
    return code, buf.getvalue()


def _boom(*_a: Any, **_k: Any) -> None:
    raise AssertionError("the hook reached the server")


def test_a_tool_call_in_a_session_already_working_sends_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent_host.save_state(agent_host.HookState("s-1", "sid", "working:"))
    monkeypatch.setattr(sync, "report", _boom)
    monkeypatch.setattr(sync, "logged_in", lambda: True)

    code, _ = _run_hook({"hook_event_name": "PostToolUse", "session_id": "s-1"}, monkeypatch)

    assert code == 0


@pytest.mark.parametrize(
    ("event", "extra", "expected"),
    [
        ("UserPromptSubmit", {}, ("working", None)),
        ("PostToolUse", {}, ("working", None)),
        ("Notification", {"notification_type": "permission_prompt"}, ("blocked", "permission")),
        ("Notification", {"notification_type": "elicitation_dialog"}, ("blocked", "question")),
        ("Stop", {}, ("your_turn", None)),
    ],
)
def test_each_event_sends_what_it_means(
    monkeypatch: pytest.MonkeyPatch,
    event: str,
    extra: dict[str, Any],
    expected: tuple[str, str | None],
) -> None:
    sent: list[tuple[str, str | None]] = []
    monkeypatch.setattr(sync, "logged_in", lambda: True)
    monkeypatch.setattr(sync, "report", lambda _r, _c, a, b, **_k: sent.append((a, b)))
    monkeypatch.setattr(sync, "reconcile", lambda **_k: False)

    _run_hook({"hook_event_name": event, "session_id": "s-2", **extra}, monkeypatch)

    assert sent == [expected]


def test_a_state_that_cannot_be_read_is_logged_and_the_session_opened_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Seen failing on b1a072a4: the session was opened again as one no hook
    had seen, without a word, and the reset shadow recorded it as outside the
    experiment."""
    agent_host.save_state(agent_host.HookState("s-3", "sid", "working:", arm="B"))
    [path] = agent_host.sessions_dir().glob("*.json")
    path.write_text("{", encoding="utf-8")
    with pytest.raises(agent_host.HookStateError):
        reset_shadow._base("s-3", "/w")
    done: list[str] = []

    def _fake_open(host_ref: str, *_a: Any, **_k: Any) -> None:
        done.append("open")
        agent_host.save_state(agent_host.HookState(host_ref, "sid-new", "working:"))

    class _FakeResp:
        status_code = 200
        text = "{}"

        def raise_for_status(self) -> None:
            return None

    class _FakeClient:
        def __enter__(self) -> _FakeClient:
            return self

        def __exit__(self, *_a: object) -> None:
            return None

        def post(self, path: str, json: dict[str, Any]) -> _FakeResp:
            assert path == "/sessions/report" and json["session_id"] == "sid-new"
            done.append("report")
            return _FakeResp()

    monkeypatch.setattr(sync, "logged_in", lambda: True)
    monkeypatch.setattr(sync, "open_session", _fake_open)
    monkeypatch.setattr(sync, "client", lambda **_k: _FakeClient())

    code, _ = _run_hook({"hook_event_name": "PostToolUse", "session_id": "s-3"}, monkeypatch)

    assert (code, done) == (0, ["open", "report"])
    logged = agent_host.log_path().read_text(encoding="utf-8")
    assert f"state: {path} does not hold a session's state" in logged


@pytest.mark.parametrize(
    ("sent_before", "expected"),
    [("your_turn:", ("your_turn", None)), ("blocked:permission", ("blocked", "permission"))],
)
def test_the_idle_notice_repeats_the_wait_and_says_the_person_is_away(
    monkeypatch: pytest.MonkeyPatch, sent_before: str, expected: tuple[str, str | None]
) -> None:
    """Claude Code's idle_prompt is not a new attention: it says the person
    has not typed since the wait this machine already reported."""
    agent_host.save_state(agent_host.HookState("s-idle", "sid", sent_before))
    sent: list[tuple[str, str | None, dict[str, Any]]] = []
    monkeypatch.setattr(sync, "logged_in", lambda: True)
    monkeypatch.setattr(sync, "report", lambda _r, _c, a, b, **k: sent.append((a, b, k)))

    _run_hook(
        {
            "hook_event_name": "Notification",
            "session_id": "s-idle",
            "notification_type": "idle_prompt",
        },
        monkeypatch,
    )

    assert sent == [(*expected, {"agent": "claude_code", "person_idle": True})]


@pytest.mark.parametrize("sent_before", [None, "working:"])
def test_the_idle_notice_invents_no_wait(
    monkeypatch: pytest.MonkeyPatch, sent_before: str | None
) -> None:
    if sent_before is not None:
        agent_host.save_state(agent_host.HookState("s-none", "sid", sent_before))
    monkeypatch.setattr(sync, "logged_in", lambda: True)
    monkeypatch.setattr(sync, "report", _boom)
    code, _ = _run_hook(
        {
            "hook_event_name": "Notification",
            "session_id": "s-none",
            "notification_type": "idle_prompt",
        },
        monkeypatch,
    )
    assert code == 0


@pytest.mark.parametrize("kind", ["auth_success", "quota_auto_resume_fired"])
def test_a_notification_that_is_not_a_prompt_says_nothing(
    monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    monkeypatch.setattr(sync, "report", _boom)
    _run_hook(
        {"hook_event_name": "Notification", "session_id": "s", "notification_type": kind},
        monkeypatch,
    )


def test_a_failure_is_logged_and_never_fails_the_session(
    monkeypatch: pytest.MonkeyPatch, _state: Path
) -> None:
    def down(*_a: Any, **_k: Any) -> None:
        raise httpx.ConnectError("unreachable")

    monkeypatch.setattr(sync, "logged_in", lambda: True)
    monkeypatch.setattr(sync, "report", down)

    code, out = _run_hook({"hook_event_name": "Stop", "session_id": "s-3"}, monkeypatch)

    assert code == 0
    assert out == ""
    assert "unreachable" in (_state / "hooks.log").read_text(encoding="utf-8")


def test_session_start_hands_the_agent_its_key_and_the_shell_its_variable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    env_file = tmp_path / "env"
    monkeypatch.setenv("CLAUDE_ENV_FILE", str(env_file))
    monkeypatch.setattr(sync, "logged_in", lambda: True)
    monkeypatch.setattr(
        sync,
        "open_session",
        lambda ref, cwd, **_k: ({"id": "sid", "project": "humus"}, "k3y-value", None),
    )
    monkeypatch.setattr(sync, "start_context", lambda sid: f"composed for {sid}")
    monkeypatch.setattr(session_hook, "_detached", lambda _mode: None)

    code, out = _run_hook(
        {"hook_event_name": "SessionStart", "session_id": "s-4", "cwd": "/w/humus"}, monkeypatch
    )

    assert code == 0
    ctx = json.loads(out)["hookSpecificOutput"]
    assert ctx["hookEventName"] == "SessionStart"
    assert "join_key='k3y-value'" in ctx["additionalContext"]
    assert "humus" in ctx["additionalContext"]
    assert ctx["additionalContext"].endswith("\n\ncomposed for sid")
    assert env_file.read_text(encoding="utf-8") == "export MYCELIUM_SESSION_KEY=k3y-value\n"


def test_a_start_context_that_cannot_be_read_leaves_the_key_and_says_how_to_ask(
    monkeypatch: pytest.MonkeyPatch, _state: Path
) -> None:
    """The session is open: its key reaches the agent, and the absence of the
    context is said, so it is not read as a project with nothing to do.

    Observed failing on 2026-12-19 with the exception let through
    ``_composed``: the hook printed nothing and the key was lost."""

    def down(_sid: str) -> str:
        raise httpx.ReadTimeout("slow")

    monkeypatch.setattr(sync, "logged_in", lambda: True)
    monkeypatch.setattr(
        sync,
        "open_session",
        lambda ref, cwd, **_k: ({"id": "sid", "project": "humus"}, "k3y-value", None),
    )
    monkeypatch.setattr(sync, "start_context", down)
    monkeypatch.setattr(session_hook, "_detached", lambda _mode: None)

    code, out = _run_hook(
        {"hook_event_name": "SessionStart", "session_id": "s-5", "cwd": "/w/humus"}, monkeypatch
    )

    assert code == 0
    context = json.loads(out)["hookSpecificOutput"]["additionalContext"]
    assert "join_key='k3y-value'" in context
    assert "could not be read" in context and "whoami(project=" in context
    assert "ReadTimeout" in (_state / "hooks.log").read_text(encoding="utf-8")


class _Start:
    """A session this machine has open, and what one start of it leaves:
    the requests, the processes the hook starts and the files it writes. The
    server is replaced at the transport and answers as it does for a session
    still open: the key it was shown, and the attention it had."""

    def __init__(self, tmp_path: Path, state_dir: Path) -> None:
        self.cwd = tmp_path / "humus"
        self.cwd.mkdir()
        self.shell = tmp_path / "shell-env"
        self.asked: list[tuple[str, dict[str, Any]]] = []
        self.launched: list[str] = []
        self._state_dir = state_dir
        agent_host.save_state(
            agent_host.HookState(
                "s-6", "sid", "working:", join_key="k3y", cwd=str(self.cwd), model="m-session"
            )
        )
        reset_shadow.allow(str(self.cwd))
        reset_shadow.set_enabled(True)
        self._before = self._files()

    def answer(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/sessions/open":
            body = json.loads(request.content)
            self.asked.append(("open", body))
            session = {
                "id": "sid",
                "project": body["project"],
                "attention": "working",
                "blocked_on": None,
            }
            return httpx.Response(200, json={"session": session, "join_key": body["join_key"]})
        assert request.url.path == "/sessions/start-context"
        self.asked.append(("start-context", dict(request.url.params)))
        return httpx.Response(200, json={"text": "This session holds task 1a2b3c4d. Go on."})

    def _files(self) -> dict[str, bytes]:
        found = {
            str(p.relative_to(self._state_dir)): p.read_bytes()
            for p in self._state_dir.rglob("*")
            if p.is_file()
        }
        if self.shell.exists():
            found["shell"] = self.shell.read_bytes()
        return found

    def written(self) -> list[str]:
        now = self._files()
        return sorted(
            k for k in now.keys() | self._before.keys() if now.get(k) != self._before.get(k)
        )


@pytest.fixture
def start(tmp_path: Path, _state: Path, monkeypatch: pytest.MonkeyPatch) -> _Start:
    seen = _Start(tmp_path, _state)

    @contextlib.contextmanager
    def client(**_k: Any) -> Iterator[httpx.Client]:
        transport = httpx.MockTransport(seen.answer)
        with httpx.Client(transport=transport, base_url="http://t") as c:
            yield c

    monkeypatch.setattr(sync, "logged_in", lambda: True)
    monkeypatch.setattr(sync, "profile_name", lambda: "default")
    monkeypatch.setattr(sync, "client", client)
    monkeypatch.setattr(session_hook, "_detached", lambda mode, **_k: seen.launched.append(mode))
    monkeypatch.delenv(launcher.ENV, raising=False)
    monkeypatch.delenv(reset_shadow.ENV_SWITCH, raising=False)
    monkeypatch.setenv("CLAUDE_ENV_FILE", str(seen.shell))
    monkeypatch.setenv("CLAUDE_CODE_MESSAGING_SOCKET", str(tmp_path / "inbox.sock"))
    monkeypatch.setenv("CLAUDE_CODE_MESSAGING_TOKEN", "t")
    monkeypatch.setenv("CLAUDE_PID", "4242")
    return seen


#: What Claude Code 2.1.358 sends when a subagent compacts: the keys of the
#: payload it sent three times out of three, with invented values. The session
#: is named by its own id, as when it starts itself.
_A_SUBAGENT_COMPACTS = {
    "hook_event_name": "SessionStart",
    "source": "compact",
    "session_id": "s-6",
    "transcript_path": "/t/s-6.jsonl",
    "prompt_id": "p-1",
    "agent_id": "a-1",
    "agent_type": "general-purpose",
    "model": "m-subagent",
}
_OF_THE_SUBAGENT = ("agent_id", "agent_type")


@pytest.mark.parametrize("source", [*(s.value for s in StartSource), "fork", None])
def test_a_subagents_start_is_not_a_start_of_its_session(
    source: str | None, start: _Start, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A subagent that compacted was handed the text composed for its
    session, with the session's tasks to go on with and its key; and the
    session was opened again, with the directory and the model of the payload.

    Seen failing on 95126e42, for every source: two requests (the opening and
    the start context), two processes, the text printed, and four files
    written (the session's state, the shell's variables, the relay's pointer,
    the reset shadow's log), and for a source the server does not know the
    hook's log too. Only ``compact`` was ever seen from a subagent; the rule
    does not rest on that."""
    payload = {**_A_SUBAGENT_COMPACTS, "source": source, "cwd": str(start.cwd)}
    if source is None:
        del payload["source"]

    code, out = _run_hook(payload, monkeypatch, "--with-relay")

    assert code == 0
    assert {
        "asked": [name for name, _ in start.asked],
        "launched": start.launched,
        "written": start.written(),
        "printed": out,
    } == {"asked": [], "launched": [], "written": [], "printed": ""}


@pytest.mark.parametrize(
    ("source", "said"),
    [
        *((s.value, s.value) for s in StartSource),
        # A cause the server does not know is left unsaid.
        ("fork", None),
    ],
)
def test_a_start_of_the_session_itself_opens_it_and_tells_its_agent(
    source: str, said: str | None, start: _Start, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same payload without the subagent's two keys, for each cause."""
    own = {k: v for k, v in _A_SUBAGENT_COMPACTS.items() if k not in _OF_THE_SUBAGENT}
    payload = {**own, "source": source, "cwd": str(start.cwd), "model": "m-new"}

    code, out = _run_hook(payload, monkeypatch, "--with-relay")

    assert code == 0
    told = json.loads(out)["hookSpecificOutput"]["additionalContext"]
    assert "join_key='k3y'" in told
    assert told.endswith("\n\nThis session holds task 1a2b3c4d. Go on.")
    [(first, body), (second, asked)] = start.asked
    assert (first, second, asked) == ("open", "start-context", {"session_id": "sid"})
    assert (body["host_ref"], body["project"], body["model"]) == ("s-6", "humus", "m-new")
    assert (body.get("start"), body["join_key"]) == (said, "k3y")
    assert body["accepts_messages"] is True and body["person_prompts_reported"] is True
    assert start.launched == ["--relay", "--reconcile"]
    assert start.shell.read_text(encoding="utf-8") == "export MYCELIUM_SESSION_KEY=k3y\n"
    assert start.written() == [
        *(["hooks.log"] if said is None else []),
        "relay/4242.session",
        "reset_shadow/log.jsonl",
        "sessions/s-6.json",
        "shell",
    ]


def test_a_session_run_as_a_named_agent_starts_as_any_other(
    start: _Start, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``claude --agent <name>`` sends ``agent_type`` with the session's own
    start: what tells a subagent is its id."""
    own = {k: v for k, v in _A_SUBAGENT_COMPACTS.items() if k != "agent_id"}

    _, out = _run_hook({**own, "source": "startup", "cwd": str(start.cwd)}, monkeypatch)

    assert [name for name, _ in start.asked] == ["open", "start-context"]
    assert "join_key='k3y'" in out


@pytest.mark.parametrize(
    ("event", "shown", "expected"),
    [
        (
            {"hook_event_name": "Notification", "notification_type": "permission_prompt"},
            "working:",
            ("blocked", "permission"),
        ),
        ({"hook_event_name": "PostToolUse"}, "blocked:permission", ("working", None)),
    ],
)
def test_a_subagents_permission_and_its_next_call_still_reach_the_session(
    event: dict[str, Any],
    shown: str,
    expected: tuple[str, str | None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A subagent's start is not the session's; its wait for a permission is,
    since the same person answers it, and so is the call that follows the
    answer: without it the row would stay blocked until the subagent ends.
    Seen failing with every event of a subagent left out."""
    sent: list[tuple[str, str | None]] = []
    monkeypatch.setattr(sync, "logged_in", lambda: True)
    monkeypatch.setattr(sync, "report", lambda _r, _c, a, b, **_k: sent.append((a, b)))
    agent_host.save_state(agent_host.HookState("s-7", "sid", shown))

    _run_hook(
        {**event, "session_id": "s-7", "agent_id": "a-1", "agent_type": "general-purpose"},
        monkeypatch,
    )

    assert sent == [expected]


def test_without_a_login_the_hook_is_silent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sync, "logged_in", lambda: False)
    monkeypatch.setattr(sync, "open_session", _boom)
    code, out = _run_hook({"hook_event_name": "SessionStart", "session_id": "s"}, monkeypatch)
    assert (code, out) == (0, "")


# ---------------------------------------------------------------------------
# install-hooks
# ---------------------------------------------------------------------------


def test_the_merge_adds_the_hook_once_and_leaves_other_hooks_alone() -> None:
    theirs = {"type": "command", "command": "python3 ~/.claude/handbook/gate.py", "timeout": 5}
    settings: dict[str, Any] = {
        "model": "x",
        "hooks": {"SessionStart": [{"hooks": [theirs]}]},
    }

    added = session_cmd.merge_hooks(settings, "/usr/local/bin/mycelium-hook")
    again = session_cmd.merge_hooks(settings, "/usr/local/bin/mycelium-hook")

    assert set(added) == set(session_cmd.hooks_block("mycelium-hook"))
    assert again == []
    assert settings["model"] == "x"
    assert settings["hooks"]["SessionStart"][0]["hooks"] == [theirs]
    start = settings["hooks"]["SessionStart"][1]["hooks"][0]
    assert "async" not in start  # it injects the key, which an async hook cannot
    assert settings["hooks"]["PostToolUse"][0]["hooks"][0]["async"] is True


def test_every_event_a_handler_reads_is_installed() -> None:
    from mycelium_cli import reset_shadow

    installed = set(session_cmd.hooks_block("mycelium-hook"))
    read = discovery.get_host("claude_code").hook_events

    assert read <= installed, read - installed
    assert reset_shadow.EVENTS <= installed, reset_shadow.EVENTS - installed


def test_apply_keeps_a_copy_and_refuses_a_file_it_cannot_read(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    path.write_text('{"hooks": {}}', encoding="utf-8")
    r = runner.invoke(app, ["session", "install-hooks", "--apply", "--settings", str(path)])
    assert r.exit_code == 0, r.output
    assert "PostToolUse" in json.loads(path.read_text(encoding="utf-8"))["hooks"]
    assert len(list(tmp_path.glob("settings.json.bak-*"))) == 1

    path.write_text("{not json", encoding="utf-8")
    r = runner.invoke(app, ["session", "install-hooks", "--apply", "--settings", str(path)])
    assert r.exit_code != 0
    assert path.read_text(encoding="utf-8") == "{not json"


# ---------------------------------------------------------------------------
# Words
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("seconds", "words"), [(5, "5 s"), (125, "2 min"), (3 * 3600 + 900, "3 h"), (2 * 86400, "2 d")]
)
def test_durations_are_said_at_a_glance(seconds: float, words: str) -> None:
    assert session_cmd.duration(seconds) == words


def test_a_row_says_what_the_person_would_do_about_it() -> None:
    now = dt.datetime(2026, 11, 26, 18, 0, tzinfo=dt.UTC)
    since = (now - dt.timedelta(minutes=12)).isoformat()
    heard = (now - dt.timedelta(minutes=25)).isoformat()

    def row(**kw: Any) -> dict[str, Any]:
        return {"attention_since": since, "heard_at": heard, "group": "asks_you", **kw}

    words = session_cmd.state_words
    assert words(row(attention="blocked", blocked_on="permission"), now) == (
        "waiting for a permission · 12 min"
    )
    assert words(row(attention="blocked", blocked_on="question"), now) == (
        "waiting for an answer · 12 min"
    )
    assert words(row(attention="your_turn"), now) == "finished, your turn · 12 min"
    assert words(row(attention="working", group="working"), now) == "working · 12 min"
    assert words(row(attention="working", group="quiet"), now) == "no news for 25 min"
    assert words(
        {"attention": None, "attention_since": None, "heard_at": heard, "group": "working"}, now
    ) == ("not reporting · seen 25 min ago")


def test_a_successor_no_prompt_reached_says_it_waits_for_one() -> None:
    """As the web page does (docs/adr/0119 section 6): the launcher could not
    type the prompt that starts a reset's successor, so it waits for the
    person; it did not finish anything. Observed failing before the CLI read
    ``successor_waiting`` ("finished, your turn · 12 min")."""
    now = dt.datetime(2026, 11, 26, 18, 0, tzinfo=dt.UTC)
    since = (now - dt.timedelta(minutes=12)).isoformat()
    row = {
        "attention": "your_turn",
        "attention_since": since,
        "heard_at": since,
        "group": "asks_you",
        "successor_waiting": True,
    }
    assert session_cmd.state_words(row, now) == "successor waiting for a prompt · 12 min"
    assert session_cmd.state_words({**row, "successor_waiting": False}, now) == (
        "finished, your turn · 12 min"
    )


# ---------------------------------------------------------------------------
# The shell's worker
# ---------------------------------------------------------------------------


def test_a_stale_session_key_does_not_cost_the_shell_its_worker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import contextlib

    calls: list[Any] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        calls.append(body)
        if "join_key" in body:
            return httpx.Response(404, json={"code": "session.join_key_unknown", "detail": "stale"})
        return httpx.Response(200, json={"id": "77777777-7777-7777-7777-777777777777"})

    @contextlib.contextmanager
    def stub(**_k: Any) -> Any:  # ``client(as_worker=False)``: opening names no worker
        with httpx.Client(transport=httpx.MockTransport(handler), base_url="http://t") as c:
            yield c

    monkeypatch.setenv(worker_cmd.SESSION_KEY_VAR, "old-key")
    monkeypatch.setattr(worker_cmd, "client", stub)

    r = runner.invoke(app, ["worker", "open"])

    assert r.exit_code == 0, r.output
    assert calls == [{"join_key": "old-key"}, {}]
    assert "export MYCELIUM_WORKER=77777777-7777-7777-7777-777777777777" in r.stdout


def test_reconcile_forgets_only_what_the_server_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    """A session that has just started may not be in the registry yet; its
    state file holds the agent's join key and must survive. Observed failing
    end to end on 2026-11-26 when unlisted files were dropped: the next
    reopening issued a new key and the agent's was refused as stale."""
    import contextlib

    agent_host.save_state(agent_host.HookState("new", "sid-new", "your_turn:", join_key="k"))
    agent_host.save_state(agent_host.HookState("dead", "sid-dead", "working:", join_key="j"))

    def handler(request: httpx.Request) -> httpx.Response:
        assert json.loads(request.content)["alive"] == []
        return httpx.Response(200, json={"confirmed": [], "closed": ["sid-dead"]})

    @contextlib.contextmanager
    def stub(**_k: Any) -> Any:
        with httpx.Client(transport=httpx.MockTransport(handler), base_url="http://t") as c:
            yield c

    monkeypatch.setattr(sync, "client", stub)

    assert sync.reconcile(force=True, live=[]) is True

    assert set(agent_host.all_states()) == {"new"}


def test_the_command_the_web_page_tells_a_person_to_run_exists() -> None:
    """The empty sessions page shows a command to copy. If the CLI renamed it,
    the page would hand out a command that fails, and nothing else would
    notice: read it from the page's source and run it."""
    import re
    import shlex

    page = Path(__file__).resolve().parents[2] / "web" / "src" / "routes" / "SessionsRoute.tsx"
    m = re.search(r"INSTALL_COMMAND = '([^']+)'", page.read_text(encoding="utf-8"))
    assert m is not None, "the page no longer declares INSTALL_COMMAND"
    argv = shlex.split(m.group(1))
    assert argv[0] == "mycelium"
    # Without NO_COLOR and TERM=dumb, Rich colours the help wherever it
    # detects a colour terminal, GitHub Actions included, and writes
    # ``--apply`` as ``-`` and ``-apply`` in separate escape sequences, so
    # the substring check below fails on a command that exists.
    r = runner.invoke(app, [*argv[1:], "--help"], env={"NO_COLOR": "1", "TERM": "dumb"})
    assert r.exit_code == 0, r.output
    for flag in (a for a in argv[1:] if a.startswith("--")):
        assert flag in r.output
