"""Adversarial verification of the launcher's order, second round (task
ae1d48d1, docs/adr/0119 section 5).

Three tests stated a property the launcher did not have at 57bfd301,
measured, and were marked ``xfail(strict=True)`` until it held: an order
no server decided types nothing, a replayed order is not typed twice, and
a line the person submitted voids an order whatever time the order
claims. The others pin a property it had, against the mutation named.
"""

from __future__ import annotations

import json
import socket
import time
import uuid
from pathlib import Path

from cli.tests.launcher_harness import Terminal
from cli.tests.test_launcher import _clears, _missed, _order, _registry, _sid, term, world

from mycelium_cli import launcher

__all__ = ["term", "world"]


def _raw(term: Terminal, message: dict[str, object]) -> dict[str, object]:
    """What any process of the person can send: it connects to the socket
    named in ``MYCELIUM_LAUNCHER`` (the session's own shell has it), sends
    one line and hangs up, which the launcher reads as the hook's exit."""
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(2)
    s.connect(str(Path(term.launcher_dir()) / launcher.SOCKET))
    s.sendall(json.dumps(message).encode() + b"\n")
    answer = json.loads(s.recv(4096).split(b"\n", 1)[0])
    s.close()
    return answer


def test_an_order_no_server_decided_types_nothing(term: Terminal, world: Path) -> None:
    _registry(world, term.child_pid, "idle")
    answer = _raw(
        term,
        {
            "clear": {
                "session_id": str(uuid.uuid4()),
                "prompt_id": "never-decided",
                "turn_started": time.time(),
            }
        },
    )
    assert answer == {"accepted": True}
    term.read(2.5)
    assert _clears(term) == 0


def test_a_replayed_order_is_not_typed_twice(term: Terminal, world: Path) -> None:
    _registry(world, term.child_pid, "idle")
    first = _order(term, "sid-r", turn_started=time.time() - 5)
    first.close()
    term.wait_for(b"/clear")
    term.read(0.6)
    assert _clears(term) == 1
    # The successor is refused by the server: the order ends.
    launcher.report_start(
        term.launcher_dir(), previous=_sid(term, "sid-r"), session_id=None, host_ref="h2"
    ).close()
    term.read(0.5)
    again = _order(term, "sid-r", turn_started=time.time() - 5)
    again.close()
    term.read(2.5)
    assert _clears(term) == 1


def test_a_line_the_person_submitted_voids_an_order_whatever_its_stamp(
    term: Terminal, world: Path
) -> None:
    _registry(world, term.child_pid, "idle")
    term.type(b"go on please\r")
    term.read(0.3)
    sent = _order(term, turn_started=time.time() + 3600)
    sent.close()
    term.read(2.5)
    assert _clears(term) == 0


def test_a_line_submitted_after_the_hook_exited_voids_the_order(
    term: Terminal, world: Path
) -> None:
    """The person submits between the Stop hook's exit and the registry's
    idle answer. Mutation: the submitted-since check removed from
    ``_advance``."""
    _registry(world, term.child_pid, "busy")
    sent = _order(term, turn_started=time.time() - 2, wait_s=4)
    sent.close()
    term.read(0.8)
    term.type(b"next prompt\r")
    term.read(0.3)
    _registry(world, term.child_pid, "idle")
    assert "submitted" in _missed()
    assert _clears(term) == 0


def test_a_start_report_for_another_session_does_not_advance_the_order(
    term: Terminal, world: Path
) -> None:
    """A SessionStart report naming another previous session is refused."""
    _registry(world, term.child_pid, "idle")
    sent = _order(term, "sid-a", turn_started=time.time() - 5)
    sent.close()
    term.wait_for(b"/clear")
    other = launcher.report_start(
        term.launcher_dir(), previous="sid-b", session_id="succ", host_ref="h"
    )
    assert other.answer.get("accepted") is False
    other.close()
