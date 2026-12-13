"""``mycelium claude``, the launcher that owns the session's terminal
(docs/adr/0119 section 5): it runs Claude Code under a pty of its own,
passes everything through, and, on the one-shot order of the session's own
``Stop`` hook, types ``/clear`` once that hook has exited, the registry
asked after that exit lists the session as idle, and the person's input
line is empty.

The launcher runs on a pty the test owns, with the stand-in ``claude`` of
launcher_harness.py. The hooks' side is the real client
(``launcher.order_clear``, ``launcher.report_start``); closing the
connection it returns is what the hook's exit does. The server is real
(reset_server.py): every order a test sends names a reset the server
decided, with its token, and the launcher redeems it over HTTP with the
CLI's configuration, as on a person's machine.

The launcher's tests were first observed failing (pytest exit 2, the
launcher did not exist) on 2026-12-12 on branch reset-boundary; the tests of
the order from the ``Stop`` hook were observed failing against the
launcher of 8234f05e (the relay's order: no ``turn_started``, no wait for
the hook's exit) before it was rewritten. The guards were then observed
failing against the mutation named beside them.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
from cli.tests.launcher_harness import FAKE_CLAUDE, Terminal
from cli.tests.reset_server import LiveServer, Person, Reset

from mycelium_cli import agent_host, launcher, reset_shadow

#: The server and the person each test's world redeems with.
_PEOPLE: dict[Path, tuple[LiveServer, Person]] = {}


@pytest.fixture
def world(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
    live: LiveServer,
) -> Path:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "claude"
    fake.write_text(FAKE_CLAUDE.replace("{python}", sys.executable), encoding="utf-8")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("MYCELIUM_STATE_DIR", str(tmp_path / "state"))
    # The launcher's socket directory goes here, not in the person's runtime
    # directory: short, because a socket path is limited to 107 bytes.
    runtime = tempfile.mkdtemp(prefix="myc-rt-", dir="/tmp")
    monkeypatch.setenv("XDG_RUNTIME_DIR", runtime)
    request.addfinalizer(lambda: shutil.rmtree(runtime, ignore_errors=True))
    monkeypatch.delenv("MYCELIUM_LAUNCHER", raising=False)
    (bin_dir / "agents.json").write_text("[]", encoding="utf-8")
    monkeypatch.setenv("MYCELIUM_CONFIG_DIR", str(tmp_path / "config"))
    _PEOPLE[bin_dir] = (live, live.person(tmp_path / "config"))
    request.addfinalizer(lambda: _PEOPLE.pop(bin_dir, None))
    return bin_dir


@pytest.fixture
def term(world: Path) -> Iterator[Terminal]:
    t = Terminal(world)
    yield t
    t.close()


def _listed(pid: int, status: str, conversation: str = "@conversation") -> list[dict[str, object]]:
    """The registry's entry for the session: by default in the conversation
    the test's current reset is for."""
    return [
        {
            "pid": pid,
            "cwd": "/w",
            "kind": "interactive",
            "sessionId": conversation,
            "status": status,
        }
    ]


def _registry(world: Path, pid: int, status: str, conversation: str = "@conversation") -> None:
    (world / "agents.json").write_text(
        json.dumps(_listed(pid, status, conversation)), encoding="utf-8"
    )


def _then(world: Path, *registries: list[dict[str, object]]) -> None:
    """The registry's next answers, one per question, before agents.json."""
    (world / "agents.seq.json").write_text(json.dumps(list(registries)), encoding="utf-8")


def _reset(term: Terminal, label: str, began: float | None = None) -> Reset:
    """The reset the label names, decided by the server on first use for a
    turn begun at ``began`` (default: when the terminal opened, before
    anything the test types)."""
    found = term.resets.get(label)
    if found is None:
        live, person = _PEOPLE[term.world]
        found = live.reset(
            person,
            host_ref=f"host-of-{label}-{uuid.uuid4().hex[:8]}",
            prompt_id=f"prompt-of-{label}",
            turn_started=dt.datetime.fromtimestamp(
                term.started if began is None else began, dt.UTC
            ),
        )
        term.resets[label] = found
    assert isinstance(found, Reset)
    return found


def _sid(term: Terminal, label: str) -> str:
    """The server's id of the session the label's reset ended, or the label
    itself when the test set no reset up under it."""
    found = term.resets.get(label)
    return found.session_id if isinstance(found, Reset) else label


def _order(
    term: Terminal,
    session_id: str = "sid-1",
    *,
    wait_s: float = 5,
    turn_started: float | None = None,
    began: float | None = None,
    token: str | None = None,
) -> launcher.Sent:
    """What the ``Stop`` hook sends once the server answered reset: the
    reset the label names, with its token; the connection stays open, as
    the hook's does until it exits. ``turn_started`` is a time a sender
    claims in the order, which the launcher must not read; ``began`` is
    when the server recorded the turn as begun."""
    reset = _reset(term, session_id, began)
    (term.world / "conversation").write_text(reset.host_ref, encoding="utf-8")
    if turn_started is None and token is None:
        return launcher.order_clear(
            term.launcher_dir(),
            session_id=reset.session_id,
            prompt_id=reset.prompt_id,
            token=reset.token,
            host_ref=reset.host_ref,
            cwd=str(term.world.parent),
            wait_s=wait_s,
        )
    return launcher._send(
        term.launcher_dir(),
        {
            "clear": {
                "session_id": reset.session_id,
                "prompt_id": reset.prompt_id,
                "token": reset.token if token is None else token,
                "turn_started": turn_started,
                "host_ref": reset.host_ref,
                "cwd": str(term.world.parent),
                "wait_s": wait_s,
            }
        },
    )


def _clears(term: Terminal) -> int:
    return term.log().splitlines().count("line /clear")


def _hook_log() -> str:
    p = agent_host.log_path()
    return p.read_text(encoding="utf-8") if p.exists() else ""


def _missed(seconds: float = 8.0) -> str:
    """The line the launcher logs for an order it gave up, once it has."""
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        for x in _hook_log().splitlines():
            if "/clear not typed" in x:
                return x
        time.sleep(0.1)
    raise AssertionError(f"no missed order logged: {_hook_log()!r}")


def test_the_session_is_told_where_its_launcher_is(term: Terminal) -> None:
    d = term.launcher_dir()
    assert os.path.isdir(d)
    assert os.stat(d).st_mode & 0o777 == 0o700


def test_clear_is_typed_once_the_hook_has_exited(term: Terminal, world: Path) -> None:
    """The order is taken at once and carried out only after the hook that
    sent it has exited: until then the turn has not ended.

    Mutations: the launcher never writes ``/clear``; the launcher types
    while the hook is still running (the ``turn_end`` phase skipped)."""
    _registry(world, term.child_pid, "idle")
    sent = _order(term)
    assert sent.answer == {"accepted": True}
    term.read(1.5)
    assert _clears(term) == 0
    sent.close()
    term.wait_for(b"/clear")
    term.read(0.6)
    assert _clears(term) == 1
    cleared = json.loads((Path(term.launcher_dir()) / "cleared.json").read_text(encoding="utf-8"))
    assert (cleared["session_id"], cleared["prompt_id"]) == (_sid(term, "sid-1"), "prompt-of-sid-1")


def test_the_registry_is_asked_only_after_the_hook_exited(term: Terminal, world: Path) -> None:
    """The session was idle while the hook ran (as the registry may say
    between a turn's end and another ``Stop`` hook keeping it going), and is
    busy once the hook exits: nothing is typed on the earlier answer.

    Mutation: the registry asked from the order's arrival on, its answer
    kept across the hook's exit."""
    _registry(world, term.child_pid, "idle")
    sent = _order(term, wait_s=4)
    term.read(1.5)
    _registry(world, term.child_pid, "busy")
    sent.close()
    assert "busy" in _missed()
    assert _clears(term) == 0


def test_a_person_mid_typing_is_waited_for(term: Terminal, world: Path) -> None:
    """Mutation: the launcher ignores what the person typed."""
    _registry(world, term.child_pid, "idle")
    term.type(b"half a prom")
    term.read(0.2)
    _order(term, wait_s=1.5).close()
    assert "typing" in _missed()
    assert _clears(term) == 0


def test_a_line_submitted_before_the_turn_counts_as_empty_again(
    term: Terminal, world: Path
) -> None:
    _registry(world, term.child_pid, "idle")
    term.type(b"hello\r")
    term.read(0.3)
    # The Enter of "hello" began the turn: its first record follows it.
    _order(term, began=time.time()).close()
    term.wait_for(b"/clear")


def test_a_line_submitted_during_the_turn_voids_the_order(term: Terminal, world: Path) -> None:
    """A line the person submitted after the turn began (a /clear of their
    own, or a prompt queued for the next turn) means the order may name a
    conversation that has gone on: nothing is typed.

    Mutation: the launcher ignores the turn's start the server recorded;
    observed failing on 2026-12-12 (``/clear`` typed)."""
    _registry(world, term.child_pid, "idle")
    began = time.time()
    time.sleep(0.05)
    term.type(b"/clear\r")
    term.read(0.5)
    _order(term, wait_s=2, began=began).close()
    assert "submitted" in _missed()
    assert _clears(term) == 1  # the person's own


def test_keys_typed_while_clear_is_typed_reach_the_next_conversation(
    term: Terminal, world: Path
) -> None:
    """A key the person types between ``/clear`` and its Enter is held by
    the launcher and passed on after the Enter: the command runs whole, and
    nothing the person typed is lost or submitted with it.

    Mutation: keys passed through while a clear is being typed; observed
    failing on 2026-12-12 (the session read ``/clearxyz``)."""
    _registry(world, term.child_pid, "idle")
    _order(term).close()
    term.wait_for(b"/clear")  # the session's echo: typed, Enter not yet
    term.type(b"xyz")
    term.read(0.8)
    term.type(b"\r")
    term.read(0.5)
    lines = [x for x in term.log().splitlines() if x.startswith("line ")]
    assert lines == ["line /clear", "line xyz"]


def test_a_running_turn_is_waited_for(term: Terminal, world: Path) -> None:
    """Mutation: the launcher does not ask the registry whether the session is idle."""
    _registry(world, term.child_pid, "busy")
    _order(term, wait_s=2.5).close()
    assert "busy" in _missed()
    assert _clears(term) == 0


def test_a_turn_that_ends_after_the_hook_exited_is_cleared_once_idle(
    term: Terminal, world: Path
) -> None:
    """The session is still busy when the hook exits (another ``Stop`` hook
    kept the turn going) and idle a moment later: the order waits for it,
    and only then is redeemed and typed.

    Mutation: the order redeemed and confirmed without waiting for idle
    (given up on the first busy answer)."""
    _registry(world, term.child_pid, "busy")
    _order(term).close()
    term.read(1.2)
    assert _clears(term) == 0
    _registry(world, term.child_pid, "idle")
    term.wait_for(b"/clear")
    term.read(0.6)
    assert _clears(term) == 1


def test_a_hook_that_never_exits_bounds_the_order(term: Terminal, world: Path) -> None:
    """Mutation: the ``turn_end`` phase waits without a deadline."""
    _registry(world, term.child_pid, "idle")
    sent = _order(term, wait_s=1.5)
    try:
        assert "did not exit" in _missed()
    finally:
        sent.close()
    assert _clears(term) == 0


def _cleared(term: Terminal, world: Path, *, wait_s: float = 5) -> None:
    _registry(world, term.child_pid, "idle")
    _order(term, wait_s=wait_s).close()
    term.wait_for(b"/clear")
    term.read(0.6)
    assert _clears(term) == 1


def _start(term: Terminal, *, accepted: bool, previous: str = "sid-1") -> launcher.Sent:
    """What the new conversation's ``SessionStart`` hook sends once the
    server answered its succession; open until that hook exits."""
    return launcher.report_start(
        term.launcher_dir(),
        previous=_sid(term, previous),
        session_id="new" if accepted else None,
        host_ref="host-new",
    )


def _prompts(term: Terminal) -> list[str]:
    return [x for x in term.log().splitlines() if x == f"line {launcher.SUCCESSOR_PROMPT}"]


def _records(world: Path, event: str) -> list[dict[str, object]]:
    log = world.parent / "state" / "reset_shadow" / "log.jsonl"
    if not log.exists():
        return []
    rows = [json.loads(x) for x in log.read_text(encoding="utf-8").splitlines()]
    return [r for r in rows if r.get("event") == event]


@pytest.fixture
def shadowed(world: Path) -> None:
    """The reset shadow records in the launcher's directory (its cwd)."""
    reset_shadow.allow(str(world.parent))
    reset_shadow.set_enabled(True)


def test_the_clear_is_recorded_with_its_timing(term: Terminal, world: Path, shadowed: None) -> None:
    _cleared(term, world)
    [record] = _records(world, "clear")
    assert (record["typed"], record["ended_session"], record["registry_first"]) == (
        True,
        _sid(term, "sid-1"),
        "idle",
    )
    # Before the redemption, after it, and before the Enter.
    assert record["registry_asked"] == 3
    assert isinstance(record["after_hook_exit_s"], float)
    assert isinstance(record["redeemed_after_hook_exit_s"], float)
    assert isinstance(record["idle_to_enter_s"], float)


def test_the_successor_is_prompted_once_its_start_hook_has_exited(
    term: Terminal, world: Path, shadowed: None
) -> None:
    """The new conversation starts working on its own: the launcher types
    the fixed prompt under the guards of /clear, once the hook that
    reported the server's answer has exited.

    Mutations: the launcher's order ends once /clear is typed (no prompt);
    the prompt typed while that hook still runs."""
    _cleared(term, world)
    start = _start(term, accepted=True)
    assert start.answer == {"accepted": True}
    term.read(1.5)
    assert _prompts(term) == []
    start.close()
    term.wait_for(launcher.SUCCESSOR_PROMPT.encode(), seconds=10)
    term.read(0.6)
    assert _prompts(term) == [f"line {launcher.SUCCESSOR_PROMPT}"]
    [record] = _records(world, "successor_prompt")
    assert (record["session"], record["typed"]) == ("host-new", True)
    # The prompt is not redeemed: the clear's redemption time is not its own
    # (seen 0.274 s on the prompt's record in the end-to-end run of
    # 2026-12-13, observed failing here without the reset in _Order.begin).
    assert record["redeemed_after_hook_exit_s"] is None
    assert isinstance(record["idle_to_enter_s"], float)


def test_no_prompt_after_a_clear_the_person_typed(term: Terminal, world: Path) -> None:
    """Mutation: the launcher takes a start report with no order waiting."""
    _registry(world, term.child_pid, "idle")
    term.type(b"/clear\r")
    term.read(0.3)
    start = _start(term, accepted=True)
    start.close()
    assert start.answer["accepted"] is False
    term.read(2.0)
    assert _prompts(term) == []


def test_the_prompt_waits_while_the_person_types(
    term: Terminal, world: Path, shadowed: None
) -> None:
    """Not typed within the order's bound: recorded with the reason, not
    retried.

    Mutation: the empty-line guard dropped for the prompt."""
    _cleared(term, world, wait_s=1.5)
    term.type(b"my own")
    _start(term, accepted=True).close()
    end = time.monotonic() + 10
    while not _records(world, "successor_prompt") and time.monotonic() < end:
        term.read(0.3)
    assert _prompts(term) == []
    [record] = _records(world, "successor_prompt")
    assert record["typed"] is False
    assert "typing" in str(record["reason"])
    term.type(b"\r")
    term.read(0.5)
    assert "line my own" in term.log()


def test_no_prompt_when_the_successor_was_not_accepted(
    term: Terminal, world: Path, shadowed: None
) -> None:
    """Mutation: the launcher prompts on any start report, accepted or
    refused."""
    _cleared(term, world)
    _start(term, accepted=False).close()
    term.read(2.0)
    assert _prompts(term) == []
    assert _records(world, "successor_prompt") == []


def test_another_sessions_start_is_not_prompted(term: Terminal, world: Path) -> None:
    """A start naming another session is not this order's: no prompt, and
    the order keeps waiting until its own start arrives.

    Mutation: ``_take`` takes any start report (the ``previous`` check
    replaced with ``True``)."""
    _cleared(term, world)
    stale = _start(term, accepted=True, previous="sid-earlier")
    stale.close()
    assert stale.answer["accepted"] is False
    term.read(1.5)
    assert _prompts(term) == []
    _start(term, accepted=True).close()
    term.wait_for(launcher.SUCCESSOR_PROMPT.encode(), seconds=10)
    term.read(0.6)
    assert _prompts(term) == [f"line {launcher.SUCCESSOR_PROMPT}"]


def test_the_successor_the_person_wrote_to_first_is_not_prompted(
    term: Terminal, world: Path, shadowed: None
) -> None:
    """Mutation: the prompt phase ignores the person's submit."""
    _cleared(term, world)
    term.type(b"my own prompt\r")
    term.read(0.3)
    _start(term, accepted=True).close()
    end = time.monotonic() + 10
    while not _records(world, "successor_prompt") and time.monotonic() < end:
        term.read(0.3)
    assert _prompts(term) == []
    [record] = _records(world, "successor_prompt")
    assert record["typed"] is False and "wrote" in str(record["reason"])


def test_the_person_quitting_passes_the_exit_status_through(term: Terminal) -> None:
    term.type(b"quit 3\r")
    assert term.proc.wait(timeout=10) == 3


def test_without_a_terminal_the_launcher_is_plain_claude(world: Path) -> None:
    """Piped, as in ``claude -p``: no pty, no launcher, the status passed."""
    r = subprocess.run(  # this interpreter and this module, literal arguments
        [sys.executable, "-m", "mycelium_cli.launcher"],
        input="quit 4\n",
        text=True,
        capture_output=True,
        check=False,
    )
    assert r.returncode == 4
    assert "env \n" in (world / "child.log").read_text(encoding="utf-8")


def test_a_second_order_does_not_trust_an_idle_answer_from_the_first(
    term: Terminal, world: Path
) -> None:
    """Adversarial verification of task ae1d48d1: the registry said idle
    during an earlier order; the session has since started a turn (busy) and
    the person's line is empty again (they submitted it). A new order must
    ask the registry again before typing, not type on the earlier answer."""
    _cleared(term, world)
    # End the first order: the server refused its successor.
    _start(term, accepted=False).close()
    term.read(1.0)
    # A turn is now running: the person submitted a prompt.
    _registry(world, term.child_pid, "busy")
    term.type(b"a new prompt\r")
    term.read(1.0)
    _order(term, "sid-2", wait_s=2.5).close()
    assert "busy" in _missed()
    assert _clears(term) == 1


def test_a_new_line_inside_a_draft_is_not_a_submit(term: Terminal, world: Path) -> None:
    """Adversarial verification of task ae1d48d1: Option/Alt+Enter (ESC CR)
    inserts a new line in the draft; the line is not empty.

    Mutation: the ESC-before-CR check of ``InputLine.feed`` dropped (survived)."""
    _registry(world, term.child_pid, "idle")
    term.type(b"first line\x1b\r")
    term.read(0.3)
    _order(term, wait_s=1.5).close()
    assert "typing" in _missed()


def test_another_order_is_refused_while_one_waits(term: Terminal, world: Path) -> None:
    """Adversarial verification of task ae1d48d1: while the first order
    waits for its successor, another order is refused, not typed.

    Mutation: the ``another clear is waiting`` guard of ``_take`` dropped
    (survived)."""
    _cleared(term, world)
    second = _order(term, "sid-2", wait_s=2)
    second.close()
    assert second.answer["accepted"] is False
    assert "another clear" in second.answer["reason"]
    term.read(2.5)
    assert _clears(term) == 1


def test_an_order_taken_while_the_launcher_is_busy_is_still_answered(
    term: Terminal, world: Path
) -> None:
    """Two hooks at once (a ``Stop`` and a stray start report): each is
    answered, neither blocks the other."""
    _registry(world, term.child_pid, "idle")
    starts: list[launcher.Sent] = []
    t = threading.Thread(target=lambda: starts.append(_start(term, accepted=True)))
    t.start()
    sent = _order(term)
    t.join(5)
    for x in starts:
        x.close()
    assert sent.answer == {"accepted": True}
    assert starts and starts[0].answer["accepted"] is False
    sent.close()
    term.wait_for(b"/clear")


# ---------------------------------------------------------------------------
# The order is the server's: redeemed once, for the conversation it names
# ---------------------------------------------------------------------------


def test_an_order_the_server_does_not_redeem_types_nothing(term: Terminal, world: Path) -> None:
    """A real session and turn with a token the server did not hand out:
    the redemption is refused and nothing is typed, the session idle and
    the line empty notwithstanding.

    Mutation: the redemption's refusal ignored."""
    _registry(world, term.child_pid, "idle")
    sent = _order(term, token="not-the-servers")
    assert sent.answer == {"accepted": True}
    sent.close()
    assert "did not redeem" in _missed()
    assert _clears(term) == 0


def test_an_order_the_server_refused_does_not_keep_out_the_real_one(
    term: Terminal, world: Path
) -> None:
    """An order naming the real session and turn with a token the server did
    not hand out is refused at its redemption; the real order for that turn,
    arriving after it, is still carried out. Single use is the server's
    (test_a_replayed_order_is_not_typed_twice): a launcher that also kept
    the turns it took orders for would have the made-up order void the real
    one.

    Mutation: the launcher refuses an order for a session and turn it took
    an order for before. Observed failing against round 3's first draft,
    which kept such a list (2026-12-13), and passing without it."""
    _registry(world, term.child_pid, "idle")
    first = _order(term, token="not-the-servers")
    assert first.answer == {"accepted": True}
    first.close()
    assert "did not redeem" in _missed()
    again = _order(term)
    assert again.answer == {"accepted": True}
    again.close()
    term.wait_for(b"/clear")
    term.read(0.6)
    assert _clears(term) == 1


def test_an_order_for_another_conversation_is_not_typed(term: Terminal, world: Path) -> None:
    """The session is in another conversation than the one the reset is
    for (the person cleared it, or the order names another session of
    theirs): nothing is typed.

    Mutation: the conversation the server named not compared."""
    _registry(world, term.child_pid, "idle", conversation="somebody-else")
    _order(term).close()
    assert "another conversation" in _missed()
    assert _clears(term) == 0


def test_a_session_busy_right_after_the_redemption_is_not_cleared(
    term: Terminal, world: Path
) -> None:
    """Idle before the redemption, busy at the question asked after it (a
    turn began without a keystroke): nothing is typed, and the order is not
    tried again.

    Mutation: the answer after the redemption not read (typed on the one
    before it)."""
    _registry(world, term.child_pid, "busy")
    _then(world, _listed(term.child_pid, "idle"), _listed(term.child_pid, "busy"))
    _order(term).close()
    assert "right after the server redeemed" in _missed()
    term.read(1.0)
    assert _clears(term) == 0


def test_a_session_busy_before_the_enter_gets_the_text_erased(term: Terminal, world: Path) -> None:
    """Idle before and after the redemption, busy by the time Enter is due:
    ``/clear`` is erased and no Enter is sent.

    Mutation: Enter sent without the question before it."""
    _registry(world, term.child_pid, "busy")
    _then(
        world,
        _listed(term.child_pid, "idle"),
        _listed(term.child_pid, "idle"),
        _listed(term.child_pid, "busy"),
    )
    _order(term).close()
    assert "erased" in _missed()
    term.type(b"\r")
    term.read(0.6)
    assert _clears(term) == 0
    assert "line \x7f" not in term.log()
