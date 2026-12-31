"""``mycelium-hook --deliver``: the text first, nothing after it that can
wait, and a deliverer that breaks costs its text and nothing else
(docs/adr/0134, decisions 5 and 7).

The deliverer here is a small one of the test's, put where the hook looks for
one: a module of that name. What a real one decides is not the hook's."""

from __future__ import annotations

import contextlib
import fcntl
import http.server
import io
import itertools
import json
import os
import signal
import subprocess
import sys
import threading
import time
import types
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from typing import Any

import pytest

from agent_harness_adapters.adapter import DeliveringHost
from agent_harness_adapters.delivery import Event, EventKind, Output, OutputKind, Reader, ToolKind
from mycelium_cli import delivering, hook_state, reset_shadow, session_hook
from mycelium_cli import session_sync as sync

START, STEP = OutputKind.START_CONTEXT, OutputKind.STEP_CONTEXT
CALL, END = OutputKind.REFUSE_CALL, OutputKind.REFUSE_END
RECORDED = Path(__file__).parent / "recorded"


class Asked:
    """One run of the small deliverer. What happens to it goes in ``book``."""

    def __init__(self, book: list[Any], outputs: Sequence[Output], unopened: bool) -> None:
        self._book, self._outputs, self.unopened = book, outputs, unopened

    @property
    def outputs(self) -> Sequence[Output]:
        return self._outputs

    def written(self) -> None:
        self._book.append("written")


class Small:
    """A deliverer that says what it is told to say."""

    refusable = frozenset({ToolKind.SHELL})

    def __init__(self, book: list[Any]) -> None:
        self.book = book
        self.says: list[Output] = []
        self.unopened = False
        self.is_due = False
        self.instead: Callable[[], None] = lambda: None
        self.events: tuple[Event, ...] = ()

    def delivers(self) -> bool:
        return True

    def run(self, events: tuple[Event, ...], host: DeliveringHost, *, copy: int | None) -> Asked:
        self.book.append(("run", events[0].host_event, copy))
        self.events = events
        self.instead()
        return Asked(self.book, self.says, self.unopened)

    def opening(self, event: Event) -> Asked:
        self.book.append(("opening", event.reader))
        return Asked(self.book, (), False)

    def queue(self, reader: Reader, text: str, source: str) -> None:
        self.book.append(("queue", reader, text, source))

    def refresh_due(self) -> bool:
        return self.is_due

    def refresh(self) -> None:
        self.book.append("refresh")


class Out(io.StringIO):
    """The hook's standard output, which writes in the book when it is given
    to the host."""

    def __init__(self, book: list[Any]) -> None:
        super().__init__()
        self._book, self._given = book, 0

    def flush(self) -> None:
        if self.tell() > self._given:
            self._book.append("text out")
            self._given = self.tell()


@pytest.fixture(autouse=True)
def _home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MYCELIUM_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("MYCELIUM_CONFIG_DIR", str(tmp_path / "config"))


@pytest.fixture
def book(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """What the hook did, in order; a process it started is in it, not run."""
    done: list[Any] = []

    def started(*modes: str, host: str | None = None, payload: Any = None) -> None:
        del host
        done.append(("process", modes, payload))

    monkeypatch.setattr(session_hook, "_detached", started)
    monkeypatch.setattr(sync, "logged_in", lambda: True)
    monkeypatch.setattr(sync, "start_context", lambda _sid: "what the hub says")
    return done


@pytest.fixture
def small(book: list[Any], monkeypatch: pytest.MonkeyPatch) -> Small:
    deliverer = Small(book)
    module = types.ModuleType(delivering.MODULE)
    module.__dict__[delivering.NAME] = deliverer
    monkeypatch.setitem(sys.modules, delivering.MODULE, module)
    return deliverer


def _hook(
    monkeypatch: pytest.MonkeyPatch, book: list[Any], payload: Any, *options: str, host: str = ""
) -> dict[str, Any] | None:
    """One run of the hook: its answer to the host."""
    out = Out(book)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    monkeypatch.setattr(sys, "stdout", out)
    assert session_hook.main([*(["--host", host] if host else []), *options]) == 0
    return json.loads(out.getvalue()) if out.getvalue() else None


def _working(ref: str = "s", **more: Any) -> None:
    hook_state.save_state(hook_state.HookState(ref, "sid", "working:", **more))


def _said() -> str:
    log = hook_state.log_path()
    return log.read_text(encoding="utf-8") if log.exists() else ""


def _batch(*tools: str, **more: Any) -> dict[str, Any]:
    calls = [
        {"tool_name": t, "tool_input": {}, "tool_use_id": f"c{i}"} for i, t in enumerate(tools)
    ]
    return {"hook_event_name": "PostToolBatch", "session_id": "s", "tool_calls": calls, **more}


# ---------------------------------------------------------------------------
# The order of one process
# ---------------------------------------------------------------------------


def test_the_text_is_out_before_anything_else_is_done(
    small: Small, book: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    small.says = [Output(STEP, "a method")]
    small.is_due = small.unopened = True
    payload = _batch("Read")
    answer = _hook(monkeypatch, book, payload, "--deliver")
    assert answer is not None
    assert answer["hookSpecificOutput"]["additionalContext"] == "a method"
    assert book == [
        ("run", "PostToolBatch", None),
        "text out",
        "written",
        ("process", (session_hook.OBSERVE, session_hook.REOPEN), payload),
        ("process", (session_hook.REFRESH,), None),
    ]


def test_an_event_with_nothing_to_say_and_nothing_to_report_starts_no_process(
    small: Small, book: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    _working()
    assert _hook(monkeypatch, book, _batch("Read"), "--deliver") is None
    assert book == [("run", "PostToolBatch", None), "written"]


def test_without_a_deliverer_the_hook_observes(
    book: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    payload = {"hook_event_name": "UserPromptSubmit", "session_id": "s", "prompt": "Go on"}
    assert _hook(monkeypatch, book, payload, "--deliver") is None
    assert book == [("process", (session_hook.OBSERVE,), payload)]
    assert _said() == ""


def test_whether_to_ask_the_hub_is_asked_of_one_that_has_nothing_to_say(
    small: Small, book: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Or a machine connected before its first release never hears of it."""
    _working()
    small.is_due = True
    _hook(monkeypatch, book, _batch("Read"), "--deliver")
    assert book[-1] == ("process", (session_hook.REFRESH,), None)
    _hook(monkeypatch, book, {}, session_hook.REFRESH)
    assert book[-1] == "refresh"


def test_a_turn_that_is_told_to_go_on_is_not_reported_as_the_persons(
    small: Small, book: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    _working()
    payload = {"hook_event_name": "Stop", "session_id": "s", "last_assistant_message": "Done."}
    small.says = [Output(END, "The tests have not run")]
    answer = _hook(monkeypatch, book, payload, "--deliver")
    assert answer is not None
    assert answer["decision"] == "block"
    assert [b for b in book if b[0] == "process"] == []
    small.says = []
    _hook(monkeypatch, book, payload, "--deliver")
    assert book[-1] == ("process", (session_hook.OBSERVE,), payload)


def test_a_host_that_does_not_name_its_event_is_told_it_by_the_entry(
    small: Small, book: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    payload = {"conversationId": "s", "toolCall": {"name": "run_command", "args": {}}}
    for name, kind in (
        ("PreToolUse", EventKind.CALL_ASKED),
        ("PostToolUse", EventKind.CALLS_SETTLED),
    ):
        _hook(monkeypatch, book, payload, "--event", name, "--deliver", host="agy")
        assert [e.kind for e in small.events] == [kind]
        # And so is the process that reports it.
        assert book[-1][2]["hook_event_name"] == name


# ---------------------------------------------------------------------------
# A deliverer that breaks
# ---------------------------------------------------------------------------


def _raise(exc: BaseException) -> Callable[[], None]:
    def instead() -> None:
        raise exc

    return instead


@pytest.mark.parametrize(
    "fault", [ValueError("odd"), SystemExit(2), OSError(28, "No space left on device")]
)
def test_a_fault_costs_the_text_and_not_the_report(
    fault: BaseException, small: Small, book: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    small.instead = _raise(fault)
    assert _hook(monkeypatch, book, _batch("Read"), "--deliver") is None
    assert [b if isinstance(b, str) else b[0] for b in book] == ["run", "process"]
    assert type(fault).__name__ in _said()


def test_one_that_does_not_load_is_said_and_the_session_is_observed(
    book: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    class Broken:
        def find_spec(self, name: str, *_a: Any) -> None:
            if name == delivering.MODULE:
                raise ModuleNotFoundError("No module named 'gone'", name="gone")

    monkeypatch.delitem(sys.modules, delivering.MODULE, raising=False)
    monkeypatch.setattr(sys, "meta_path", [Broken(), *sys.meta_path])
    assert _hook(monkeypatch, book, _batch("Read"), "--deliver") is None
    assert [b[0] for b in book] == ["process"]
    assert "No module named 'gone'" in _said()


@pytest.mark.parametrize(
    "outputs",
    [
        [Output(STEP, "one"), Output(STEP, "two")],
        [Output(END, "not at this event")],
        [Output(STEP, "")],
        [Output(STEP, "x" * 10_001)],
    ],
    ids=["two of a kind", "not carried", "empty", "too long"],
)
def test_an_answer_the_host_would_not_take_as_meant_is_not_given(
    outputs: list[Output], small: Small, book: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    small.says = outputs
    assert _hook(monkeypatch, book, _batch("Read"), "--deliver") is None
    assert "written" not in book
    assert "OutputError" in _said()


def test_one_that_waits_is_stopped_even_where_it_catches_everything(
    small: Small, book: list[Any], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """It waits for a lock another process holds, inside an ``except
    Exception``: the wait the ledger can have."""
    monkeypatch.setattr(delivering, "STOP_AFTER_S", 0.2)
    lock = tmp_path / "lock"

    def wait() -> None:
        try:
            with lock.open("w") as mine:
                fcntl.flock(mine, fcntl.LOCK_EX)
        except Exception:
            book.append("caught")

    small.instead, small.says = wait, [Output(STEP, "never out")]
    with lock.open("w") as theirs:
        fcntl.flock(theirs, fcntl.LOCK_EX)
        began = time.monotonic()
        assert _hook(monkeypatch, book, _batch("Read"), "--deliver") is None
        assert time.monotonic() - began < 5
    assert [b if isinstance(b, str) else b[0] for b in book] == ["run", "process"]
    assert "DelivererTimeout: stopped after 0.2 s" in _said()


def test_one_that_was_quick_is_not_stopped_later(
    small: Small, book: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(delivering, "STOP_AFTER_S", 0.1)
    _hook(monkeypatch, book, _batch("Read"), "--deliver")
    time.sleep(0.2)
    assert _said() == ""


# ---------------------------------------------------------------------------
# A start
# ---------------------------------------------------------------------------

BEGIN = {"hook_event_name": "SessionStart", "session_id": "s", "cwd": "/w/x", "source": "startup"}


@pytest.fixture
def server(book: list[Any], monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    def opened(ref: str, _cwd: str, **_k: Any) -> tuple[dict[str, Any], str, None]:
        book.append("open")
        _working(ref, join_key="the-key")
        return {"id": "sid", "project": "x"}, "the-key", None

    monkeypatch.setattr(sync, "open_session", opened)
    return book


@pytest.mark.parametrize("copy", ["1", "2", "12"])
def test_a_numbered_copy_of_a_start_hands_over_and_does_nothing_else(
    copy: str, small: Small, server: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    small.is_due = small.unopened = True
    small.says = [Output(START, "owed")]
    answer = _hook(monkeypatch, server, BEGIN, "--deliver", copy)
    assert answer is not None
    assert answer["hookSpecificOutput"]["additionalContext"] == "owed"
    assert server == [("run", "SessionStart", int(copy)), "text out", "written"]


def test_the_copy_that_opens_takes_nothing_from_the_queue(
    small: Small, server: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    small.says = [Output(START, "owed")]
    answer = _hook(monkeypatch, server, BEGIN, "--deliver")
    assert answer is not None
    text = answer["hookSpecificOutput"]["additionalContext"]
    assert "join_key='the-key'" in text
    assert "what the hub says" in text
    assert server == [
        ("opening", Reader("s")),
        "open",
        "text out",
        "written",
        ("process", ("--reconcile",), None),
    ]


def test_an_opening_that_fails_is_left_for_the_next_event(
    small: Small, server: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    def down(*_a: Any, **_k: Any) -> None:
        raise ConnectionError("no route")

    monkeypatch.setattr(sync, "open_session", down)
    assert _hook(monkeypatch, server, BEGIN, "--deliver") is None
    assert server == [("opening", Reader("s"))]


def test_a_machine_that_is_not_logged_in_has_no_opening_to_make_good(
    small: Small, server: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sync, "logged_in", lambda: False)
    _hook(monkeypatch, server, BEGIN, "--deliver")
    assert server == [("opening", Reader("s")), "written"]


def test_a_subagent_that_compacts_opens_nothing(
    small: Small, server: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    payload = {**BEGIN, "source": "compact", "agent_id": "a1"}
    assert _hook(monkeypatch, server, payload, "--deliver") is None
    assert server == []


def test_a_start_the_shadow_records_is_recorded_by_a_process_nobody_waits_for(
    small: Small, server: list[Any], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    reset_shadow.allow(str(tmp_path))
    reset_shadow.set_enabled(True)
    payload = {**BEGIN, "cwd": str(tmp_path)}
    _hook(monkeypatch, server, payload, "--deliver")
    assert server[-1] == ("process", (session_hook.SHADOW,), payload)
    assert reset_shadow.read_log() == []
    before = list(server)
    _hook(monkeypatch, server, payload, session_hook.SHADOW)
    assert [json.loads(r)["event"] for r in reset_shadow.read_log()] == ["session_start"]
    assert server == before  # and it opened nothing


@pytest.mark.parametrize("known", [True, False])
def test_the_text_of_an_opening_that_was_stopped_is_owed_and_the_session_opened_once(
    known: bool, small: Small, server: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    if known:
        _working(join_key="the-key")
    monkeypatch.setattr(sync, "report", lambda *_a, **_k: None)
    _hook(monkeypatch, server, _batch("Read", cwd="/w/x"), session_hook.REOPEN)
    assert [b for b in server if b == "open"] == ([] if known else ["open"])
    kind, reader, text, source = server[-1]
    assert (kind, reader, source) == ("queue", Reader("s"), delivering.START_SOURCE)
    assert "join_key='the-key'" in text
    assert "what the hub says" in text
    # The shell of a session that is running cannot be given the key.
    assert "In a shell, export it as MYCELIUM_SESSION_KEY" in text
    assert "joins on its own" not in text


# ---------------------------------------------------------------------------
# Whether there is anything to report
# ---------------------------------------------------------------------------


def _events_of_each_host() -> Iterator[tuple[str, dict[str, Any]]]:
    recorded = (RECORDED / "claude_code_2_1_358_payloads.jsonl").read_text(encoding="utf-8")
    for line in recorded.splitlines():
        yield "claude_code", json.loads(line)
    s = {"session_id": "s", "cwd": "/w/x"}
    for kind in ("permission_prompt", "idle_prompt", "other"):
        yield "claude_code", {**s, "hook_event_name": "Notification", "notification_type": kind}
    for name, extra in (
        ("UserPromptSubmit", {"prompt": "Go"}),
        ("PostToolUse", {"model": "m2"}),
        ("PermissionRequest", {}),
        ("Stop", {"last_assistant_message": "Done."}),
        ("Stop", {}),
        ("SessionEnd", {}),
    ):
        yield "codex", {**s, "hook_event_name": name, **extra}
        yield "claude_code", {**s, "hook_event_name": name, **extra}
    for name, extra in (
        ("BeforeAgent", {"prompt": "Go"}),
        ("AfterTool", {}),
        ("Notification", {"notification_type": "ToolPermission"}),
        ("AfterAgent", {}),
    ):
        yield "gemini_cli", {**s, "hook_event_name": name, **extra}
    a = {"conversationId": "s", "rootConversationId": "s", "cwd": "/w/x"}
    for extra in (
        {"hookEventName": "PreInvocation", "invocationNum": 0, "lastUserInput": "Go"},
        {"hookEventName": "PreInvocation", "invocationNum": 1, "lastUserInput": "Go"},
        {"hookEventName": "PostToolUse", "toolCall": {"name": "read_file", "args": {}}},
        {"hookEventName": "Stop", "terminationReason": "NO_TOOL_CALL", "fullyIdle": True},
        {"hookEventName": "Stop", "terminationReason": "NO_TOOL_CALL", "fullyIdle": False},
        {"hookEventName": "PostToolUse", "conversationId": "sub"},
    ):
        yield "agy", {**a, **extra}


def test_a_process_is_started_for_an_event_exactly_when_it_would_do_something(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The hook that delivers asks a question, and the process it starts acts:
    a yes too many is a process for nothing at every such event, a no too many
    a session that shows as working while it waits."""
    did: list[str] = []

    def does(what: str) -> Callable[..., int]:
        def call(*_a: Any, host: str | None = None, **_k: Any) -> int:
            if what != "reconcile" or hook_state.reconcile_due(str(host)):
                did.append(what)
            return 0

        return call

    monkeypatch.setattr(sync, "logged_in", lambda: True)
    for what in ("open_session", "report", "close", "reconcile"):
        monkeypatch.setattr(sync, what, does(what))
    monkeypatch.setattr(session_hook, "_start", does("start"))
    seen = {True: 0, False: 0}
    states = [None, "working:", "your_turn:", "blocked:permission", ""]
    for (host, payload), sent, stamped in itertools.product(
        _events_of_each_host(), states, (True, False)
    ):
        ref = str(payload.get("session_id") or payload.get("conversationId"))
        for old in hook_state.state_refs():
            hook_state.drop_state(old)
        if sent is not None:
            hook_state.save_state(hook_state.HookState(ref, "sid", sent, agent=host, model="m1"))
        stamp = Path(hook_state.reconcile_stamp(host))
        stamp.parent.mkdir(parents=True, exist_ok=True)
        stamp.touch() if stamped else stamp.unlink(missing_ok=True)
        adapter = session_hook.discovery.get_host(host)
        due = session_hook._due(session_hook._look(payload, adapter))
        did.clear()
        session_hook.handle(payload, host=host)
        assert due == bool(did), (host, payload, sent, stamped, did)
        seen[due] += 1
    assert min(seen.values()) > 50, seen


def test_an_event_the_shadow_records_is_one_to_report(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A step on a machine that delivers is one event for all of its calls."""
    _working()
    adapter = session_hook.discovery.get_host("claude_code")
    payload = _batch("Agent", "Read", "Agent", cwd=str(tmp_path))
    assert not session_hook._due(session_hook._look(payload, adapter))
    reset_shadow.allow(str(tmp_path))
    reset_shadow.set_enabled(True)
    assert session_hook._due(session_hook._look(payload, adapter))
    monkeypatch.setattr(sync, "report", lambda *_a, **_k: None)
    session_hook.handle(payload)
    assert [json.loads(r)["event"] for r in reset_shadow.read_log()] == ["delegated", "delegated"]


# ---------------------------------------------------------------------------
# Options
# ---------------------------------------------------------------------------


def test_options_it_does_not_know_beside_deliver_open_nothing(
    small: Small, server: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A copy of a start written by a later release. Observed, as any other
    entry with an option unknown here is, each copy would open the session and
    void the key of the one before."""
    assert _hook(monkeypatch, server, BEGIN, "--deliver", "1", "--later") is None
    assert server == []
    assert "not options of mycelium-hook" in _said()


def test_options_it_does_not_know_alone_are_observed_as_before(
    server: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _hook(monkeypatch, server, BEGIN, "--later") is not None
    assert "open" in server


# ---------------------------------------------------------------------------
# Real processes
# ---------------------------------------------------------------------------

#: Read by every interpreter that has its directory on the path: the small
#: deliverer, where the hook looks for one.
_PLANT = f"""
import sys, types
class Run:
    unopened = False
    def __init__(self, outputs): self.outputs = outputs
    def written(self): pass
class Small:
    def refresh_due(self): return False
    def run(self, events, host, *, copy):
        from agent_harness_adapters.delivery import Output, OutputKind
        return Run([Output(OutputKind.STEP_CONTEXT, "a method")])
module = types.ModuleType({delivering.MODULE!r})
module.{delivering.NAME} = Small()
sys.modules[module.__name__] = module
"""


@contextlib.contextmanager
def _hub(home: Path, answer: Callable[[str, Any], dict[str, Any]]) -> Iterator[dict[str, str]]:
    """A hub on loopback that answers what ``answer`` says of a path and a
    body, and the environment of a process that is logged in to it."""

    class Hub(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = json.loads(self.rfile.read(int(self.headers["content-length"])))
            data = json.dumps(answer(self.path, body)).encode()
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *_a: Any) -> None:
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Hub)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    config = home / "config"
    config.mkdir()
    (config / "config.toml").write_text(
        f'[profiles.default]\nbase_url = "http://127.0.0.1:{srv.server_port}/api"\n'
        'workspace_id = "w"\n'
    )
    (config / "credentials.toml").write_text('[credentials.default]\ntoken = "recorder"\n')
    (config / "credentials.toml").chmod(0o600)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("MYCELIUM_", "CLAUDE"))}
    try:
        yield env | {
            "HOME": str(home),
            "MYCELIUM_STATE_DIR": str(home / "state"),
            "MYCELIUM_CONFIG_DIR": str(config),
        }
    finally:
        srv.shutdown()
        srv.server_close()


def test_the_host_has_the_text_and_the_end_of_the_process_while_the_report_waits(
    tmp_path: Path,
) -> None:
    """The server holds its answer until the hook has been seen to end, and
    its streams to be closed: with one of them in the process that reports,
    the host would wait for it. A payload over what a pipe holds."""
    got: list[Any] = []
    arrived, ended = threading.Event(), threading.Event()

    def slow(path: str, body: Any) -> dict[str, Any]:
        arrived.set()
        got.append((path, body, ended.wait(90)))
        return {"ok": True}

    plant = tmp_path / "plant"
    plant.mkdir()
    (plant / "sitecustomize.py").write_text(_PLANT)
    hook_state.save_state(hook_state.HookState("s", "sid", "your_turn:", profile="default"))
    payload = _batch("Read", cwd=str(tmp_path), padding="x" * 300_000)
    with _hub(tmp_path, slow) as env:
        path = os.pathsep.join(p for p in (str(plant), os.environ.get("PYTHONPATH")) if p)
        hook = subprocess.Popen(
            [sys.executable, "-P", "-m", "mycelium_cli.session_hook", "--deliver"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env | {"PYTHONPATH": path},
            start_new_session=True,
        )
        try:
            said, erred = hook.communicate(json.dumps(payload), timeout=80)
            assert got == []  # the report is still waiting, or has not begun
            assert (hook.returncode, erred) == (0, "")
            # A host may end what is left of a hook with it.
            with contextlib.suppress(ProcessLookupError):
                os.killpg(hook.pid, signal.SIGKILL)
            answer = json.loads(said)
            assert answer["hookSpecificOutput"]["additionalContext"] == "a method"
            assert arrived.wait(80), _said()
            ended.set()
            until = time.monotonic() + 80
            while time.monotonic() < until:
                state = hook_state.load_state("s")
                if state is not None and state.sent == "working:":
                    break
                time.sleep(0.05)
        finally:
            ended.set()
    assert [(path, body["attention"], waited) for path, body, waited in got] == [
        ("/api/sessions/report", "working", True)
    ]
    assert state is not None
    assert state.sent == "working:"
    assert _said() == ""
    # What the payload was handed over in has no name left.
    assert sorted(p.name for p in (tmp_path / "state").iterdir()) == ["sessions"]


#: A process of a session nothing has opened, up to where it asks for it.
_OPENS = """
import sys
from mycelium_cli import session_sync
print("here", flush=True)
sys.stdin.readline()
print(session_sync.opened("s", "/w/x").join_key, flush=True)
"""


def test_processes_that_find_a_session_unopened_together_open_it_once(tmp_path: Path) -> None:
    """Each opening that does not present the key voids the one before it, and
    the agent may have been told that one. The server answers the first when
    a second has come, or has had two seconds to."""
    keys: list[str] = []
    another = threading.Event()

    def answer(_path: str, body: Any) -> dict[str, Any]:
        keys.append(body["join_key"] or f"key-{len(keys)}")
        another.set() if len(keys) > 1 else another.wait(2)
        session = {"id": "sid", "attention": "your_turn", "blocked_on": None}
        return {"session": session, "join_key": keys[-1]}

    with _hub(tmp_path, answer) as env:
        both = [
            subprocess.Popen(  # noqa: S603  # this interpreter, on a text written here
                [sys.executable, "-P", "-c", _OPENS],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                text=True,
                env=env,
            )
            for _ in range(2)
        ]
        for p in both:
            assert p.stdout is not None
            assert p.stdout.readline() == "here\n"
        for p in both:
            assert p.stdin is not None
            p.stdin.write("\n")
            p.stdin.flush()
        assert [p.communicate(timeout=80)[0] for p in both] == ["key-0\n", "key-0\n"]
    assert keys == ["key-0"]
    assert _said() == ""


def test_a_process_that_was_suspended_does_not_keep_a_session_unopened(
    tmp_path: Path, server: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sync, "HOOK_TIMEOUT_S", 0.1)
    hold = (
        "import sys; from mycelium_cli import session_sync as s\n"
        "with s._alone('s'): print('held', flush=True); sys.stdin.read()"
    )
    env = os.environ | {"MYCELIUM_STATE_DIR": str(tmp_path / "state")}
    other = subprocess.Popen(  # noqa: S603  # this interpreter, on a text written here
        [sys.executable, "-P", "-c", hold],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        env=env,
    )
    try:
        assert other.stdout is not None
        assert other.stdout.readline() == "held\n"
        assert sync.opened("s", "/w/x").join_key == "the-key"
        assert server == ["open"]
        assert "session s without its lock" in _said()
    finally:
        other.communicate("")


# ---------------------------------------------------------------------------
# What is worth a process
# ---------------------------------------------------------------------------


def test_a_model_that_changed_is_told_and_one_that_did_not_is_not(
    small: Small, book: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    _working(agent="codex", model="m1")
    payload = {"hook_event_name": "PostToolUse", "session_id": "s", "tool_name": "Read"}
    _hook(monkeypatch, book, {**payload, "model": "m1"}, "--deliver", host="codex")
    assert [b for b in book if b[0] == "process"] == []
    _hook(monkeypatch, book, {**payload, "model": "m2"}, "--deliver", host="codex")
    assert [b[1] for b in book if b[0] == "process"] == [(session_hook.OBSERVE,)]


def test_a_turn_that_ends_asks_which_sessions_live_once_a_minute(
    small: Small, book: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    hook_state.save_state(hook_state.HookState("s", "sid", "your_turn:"))
    stop = {"hook_event_name": "Stop", "session_id": "s"}
    stamp = Path(hook_state.reconcile_stamp("claude_code"))
    _hook(monkeypatch, book, stop, "--deliver")
    assert [b[1] for b in book if b[0] == "process"] == [(session_hook.OBSERVE,)]
    stamp.touch()
    book.clear()
    _hook(monkeypatch, book, stop, "--deliver")
    assert [b for b in book if b[0] == "process"] == []
