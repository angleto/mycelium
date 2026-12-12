"""``mycelium claude``, the launcher that owns the session's terminal
(docs/adr/0119 section 5): it runs Claude Code under a pty of its own,
passes everything through, and types ``/clear`` for a reset only when the
turn has ended and the person's input line is empty.

The launcher runs on a pty the test owns, with the stand-in ``claude`` of
launcher_harness.py. The relay's side is the real client
(``launcher.order_clear``).

Each test was observed failing (pytest exit 2, the launcher did not exist)
before the launcher was written, on 2026-12-12 on branch reset-boundary; the
guards were then observed failing against the mutation named beside them.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest
from cli.tests.launcher_harness import FAKE_CLAUDE, Terminal

from mycelium_cli import launcher, reset_shadow, session_hook


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> Path:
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
    return bin_dir


@pytest.fixture
def term(world: Path) -> Iterator[Terminal]:
    t = Terminal(world)
    yield t
    t.close()


def _registry(world: Path, pid: int, status: str) -> None:
    (world / "agents.json").write_text(
        json.dumps(
            [{"pid": pid, "cwd": "/w", "kind": "interactive", "sessionId": "s", "status": status}]
        ),
        encoding="utf-8",
    )


def test_the_session_is_told_where_its_launcher_is(term: Terminal) -> None:
    d = term.launcher_dir()
    assert os.path.isdir(d)
    assert os.stat(d).st_mode & 0o777 == 0o700


def test_idle_and_an_empty_line_get_clear_typed(term: Terminal, world: Path) -> None:
    """Mutation: the launcher never writes ``/clear``."""
    _registry(world, term.child_pid, "idle")
    answer = launcher.order_clear(term.launcher_dir(), "sid-1", wait_s=5)
    assert answer == {"typed": True}
    term.read(0.5)
    assert "line /clear" in term.log()
    cleared = json.loads((Path(term.launcher_dir()) / "cleared.json").read_text(encoding="utf-8"))
    assert cleared["session_id"] == "sid-1"


def test_a_person_mid_typing_is_waited_for(term: Terminal, world: Path) -> None:
    """Mutation: the launcher ignores what the person typed."""
    _registry(world, term.child_pid, "idle")
    term.type(b"half a prom")
    answer = launcher.order_clear(term.launcher_dir(), "sid-1", wait_s=1.5)
    assert answer["typed"] is False
    assert "typing" in answer["reason"]
    term.read(0.3)
    assert "/clear" not in term.log()


def test_a_submitted_line_counts_as_empty_again(term: Terminal, world: Path) -> None:
    _registry(world, term.child_pid, "idle")
    term.type(b"hello\r")
    term.read(0.3)
    assert launcher.order_clear(term.launcher_dir(), "sid-1", wait_s=5) == {"typed": True}


def test_keys_typed_while_clear_is_typed_reach_the_next_conversation(
    term: Terminal, world: Path
) -> None:
    """A key the person types between ``/clear`` and its Enter is held by
    the launcher and passed on after the Enter: the command runs whole, and
    nothing the person typed is lost or submitted with it.

    Mutation: keys passed through while a clear is being typed; observed
    failing on 2026-12-12 (the session read ``/clearxyz``)."""
    _registry(world, term.child_pid, "idle")
    answers: list[dict[str, object]] = []
    t = threading.Thread(
        target=lambda: answers.append(launcher.order_clear(term.launcher_dir(), "sid-1", wait_s=5))
    )
    t.start()
    term.wait_for(b"/clear")  # the session's echo: typed, Enter not yet
    term.type(b"xyz")
    t.join(10)
    assert answers == [{"typed": True}]
    term.type(b"\r")
    term.read(0.5)
    lines = [x for x in term.log().splitlines() if x.startswith("line ")]
    assert lines == ["line /clear", "line xyz"]


def test_a_running_turn_is_waited_for(term: Terminal, world: Path) -> None:
    """Mutation: the launcher does not ask the registry whether the session is idle."""
    _registry(world, term.child_pid, "busy")
    answer = launcher.order_clear(term.launcher_dir(), "sid-1", wait_s=2.5)
    assert answer["typed"] is False
    assert "busy" in answer["reason"]
    assert "/clear" not in term.log()


def _accept(term: Terminal, monkeypatch: pytest.MonkeyPatch, *, accepted: bool) -> None:
    """What the new conversation's SessionStart hook does once the server
    answered the succession: the hook's own function, in the session's
    environment."""
    monkeypatch.setenv(launcher.ENV, term.launcher_dir())
    session_hook._tell_relay("sid-1", "new" if accepted else None, "host-new")


def _cleared(term: Terminal, world: Path, *, wait_s: float = 5) -> None:
    _registry(world, term.child_pid, "idle")
    assert launcher.order_clear(term.launcher_dir(), "sid-1", wait_s=wait_s) == {"typed": True}
    term.read(0.3)
    assert "line /clear" in term.log()


def _prompts(term: Terminal) -> list[str]:
    return [x for x in term.log().splitlines() if x == f"line {launcher.SUCCESSOR_PROMPT}"]


def _prompt_records(world: Path) -> list[dict[str, object]]:
    log = world.parent / "state" / "reset_shadow" / "log.jsonl"
    if not log.exists():
        return []
    rows = [json.loads(x) for x in log.read_text(encoding="utf-8").splitlines()]
    return [r for r in rows if r.get("event") == "successor_prompt"]


@pytest.fixture
def shadowed(world: Path) -> None:
    """The reset shadow records in the launcher's directory (its cwd)."""
    reset_shadow.allow(str(world.parent))
    reset_shadow.set_enabled(True)


def test_the_successor_is_prompted_once_the_server_accepted_it(
    term: Terminal, world: Path, monkeypatch: pytest.MonkeyPatch, shadowed: None
) -> None:
    """The new conversation starts working on its own: the launcher types
    the fixed prompt under the guards of /clear.

    Mutation: the launcher's order ends once /clear is typed; observed
    failing on 2026-12-12 (no prompt)."""
    _cleared(term, world)
    _accept(term, monkeypatch, accepted=True)
    term.wait_for(launcher.SUCCESSOR_PROMPT.encode(), seconds=10)
    term.read(0.6)
    assert _prompts(term) == [f"line {launcher.SUCCESSOR_PROMPT}"]
    [record] = _prompt_records(world)
    assert (record["session"], record["typed"]) == ("host-new", True)


def test_no_prompt_after_a_clear_the_person_typed(
    term: Terminal, world: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mutation: the launcher reads the succession file whether or not it
    typed the clear itself."""
    _registry(world, term.child_pid, "idle")
    term.type(b"/clear\r")
    term.read(0.3)
    _accept(term, monkeypatch, accepted=True)
    term.read(2.0)
    assert _prompts(term) == []


def test_the_prompt_waits_while_the_person_types(
    term: Terminal, world: Path, monkeypatch: pytest.MonkeyPatch, shadowed: None
) -> None:
    """Not typed within the bound: recorded with the reason, not retried.

    Mutation: the empty-line guard dropped for the prompt."""
    _cleared(term, world, wait_s=1.5)
    term.type(b"my own")
    _accept(term, monkeypatch, accepted=True)
    term.read(3.0)
    assert _prompts(term) == []
    [record] = _prompt_records(world)
    assert record["typed"] is False
    assert "typing" in str(record["reason"])
    term.type(b"\r")
    term.read(0.5)
    assert "line my own" in term.log()


def test_no_prompt_when_the_successor_was_not_accepted(
    term: Terminal, world: Path, monkeypatch: pytest.MonkeyPatch, shadowed: None
) -> None:
    """Mutation: the launcher prompts on any succession record, accepted or
    refused."""
    _cleared(term, world)
    _accept(term, monkeypatch, accepted=False)
    term.read(2.0)
    assert _prompts(term) == []
    assert _prompt_records(world) == []


def test_another_orders_succession_is_not_prompted(
    term: Terminal, world: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An outcome naming another session (a stale file from an earlier order)
    is not this order's: no prompt, and the order keeps waiting until its own
    outcome arrives.

    Mutation: ``_await_successor`` takes any outcome (the ``previous`` check
    replaced with ``True``); observed failing on 2026-12-12."""
    _cleared(term, world)
    monkeypatch.setenv(launcher.ENV, term.launcher_dir())
    session_hook._tell_relay("sid-earlier", "stale", "host-stale")
    term.read(2.0)
    assert _prompts(term) == []
    session_hook._tell_relay("sid-1", "new", "host-new")
    term.wait_for(launcher.SUCCESSOR_PROMPT.encode(), seconds=10)
    term.read(0.6)
    assert _prompts(term) == [f"line {launcher.SUCCESSOR_PROMPT}"]


def test_a_line_submitted_after_the_order_was_claimed_voids_it(term: Terminal, world: Path) -> None:
    """A /clear (or any line) the person submits after the relay looked at the
    session means the order may name a conversation that is gone: the
    launcher does not type.

    Mutation: the launcher ignores ``since``; observed failing on
    2026-12-12 (``{'typed': True}``)."""
    _registry(world, term.child_pid, "idle")
    since = time.time()
    time.sleep(0.05)
    term.type(b"/clear\r")
    term.read(0.5)
    answer = launcher.order_clear(term.launcher_dir(), "sid-1", wait_s=2, since=since)
    assert answer["typed"] is False, answer
    assert "submitted" in answer["reason"]
    assert [x for x in term.log().splitlines() if x == "line /clear"] == ["line /clear"]


def test_the_successor_the_person_wrote_to_first_is_not_prompted(
    term: Terminal, world: Path, monkeypatch: pytest.MonkeyPatch, shadowed: None
) -> None:
    """Mutation: the prompt phase ignores the person's submit."""
    _registry(world, term.child_pid, "busy")
    _registry(world, term.child_pid, "idle")
    assert launcher.order_clear(term.launcher_dir(), "sid-1", wait_s=2) == {"typed": True}
    term.read(0.5)
    term.type(b"my own prompt\r")
    term.read(0.3)
    _accept(term, monkeypatch, accepted=True)
    term.read(3.0)
    assert _prompts(term) == []
    [record] = _prompt_records(world)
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
    term: Terminal, world: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Adversarial verification of task ae1d48d1: the registry said idle
    during an earlier order; the session has since started a turn (busy) and
    the person's line is empty again (they submitted it). A new order must
    ask the registry again before typing, not type on the earlier answer."""
    _registry(world, term.child_pid, "idle")
    assert launcher.order_clear(term.launcher_dir(), "sid-1", wait_s=5) == {"typed": True}
    # End the first order: the server refused its successor.
    monkeypatch.setenv(launcher.ENV, term.launcher_dir())
    session_hook._tell_relay("sid-1", None, "")
    term.read(1.0)
    # A turn is now running: the person submitted a prompt.
    _registry(world, term.child_pid, "busy")
    term.type(b"a new prompt\r")
    term.read(2.5)
    answer = launcher.order_clear(term.launcher_dir(), "sid-2", wait_s=2.5)
    term.read(0.5)
    assert answer["typed"] is False, answer
    assert [x for x in term.log().splitlines() if x == "line /clear"] == ["line /clear"]


def test_a_new_line_inside_a_draft_is_not_a_submit(term: Terminal, world: Path) -> None:
    """Adversarial verification of task ae1d48d1: Option/Alt+Enter (ESC CR)
    inserts a new line in the draft; the line is not empty.

    Mutation: the ESC-before-CR check of ``InputLine.feed`` dropped (survived)."""
    _registry(world, term.child_pid, "idle")
    term.type(b"first line\x1b\r")
    term.read(0.3)
    answer = launcher.order_clear(term.launcher_dir(), "sid-1", wait_s=1.5)
    assert answer["typed"] is False
    assert "typing" in answer["reason"]


def test_another_order_is_refused_while_one_waits(term: Terminal, world: Path) -> None:
    """Adversarial verification of task ae1d48d1: while the first order
    waits for its successor, another order is refused, not typed.

    Mutation: the ``another clear is waiting`` guard of ``_take`` dropped
    (survived)."""
    _registry(world, term.child_pid, "idle")
    assert launcher.order_clear(term.launcher_dir(), "sid-1", wait_s=5) == {"typed": True}
    answer = launcher.order_clear(term.launcher_dir(), "sid-2", wait_s=2)
    assert answer["typed"] is False
    assert "another clear" in answer["reason"]
