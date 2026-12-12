"""``mycelium claude``, the launcher that owns the session's terminal
(docs/adr/0118 section 5): it runs Claude Code under a pty of its own,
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
from collections.abc import Iterator
from pathlib import Path

import pytest
from cli.tests.launcher_harness import FAKE_CLAUDE, Terminal

from mycelium_cli import launcher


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
