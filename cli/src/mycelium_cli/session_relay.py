"""The relay that writes a person's messages into the Claude Code session
they were sent to (docs/adr/0079).

The server holds the messages and knows no host. This module is the Claude
Code side: a process started by ``SessionStart`` that asks the server every
:data:`POLL_S` seconds for the next message of its session, writes it into
the session's inbox socket, and says what happened. Delivery is at most
once: a message is claimed before it is written and never written again,
because an instruction carried out twice cannot be undone.

One relay per Claude Code process, not per session. ``/clear`` and
``/resume`` give the process a new session id and fire ``SessionStart``
again in it; a relay per session would leave one more behind at each. So the
relay locks a file named after the process and reads, at every poll, which
session the process is in now: the hook writes it there before starting a
relay, and a relay that finds the lock taken exits, leaving the one already
running to read the new session at its next poll.

Everything the relay needs comes from the hook's environment, measured on
Claude Code 2.1.332: ``CLAUDE_CODE_MESSAGING_SOCKET``,
``CLAUDE_CODE_MESSAGING_TOKEN`` and ``CLAUDE_PID``, the process the hook is
a child of. The token stays in this process's memory; it is never written to
a file or sent to the server.

A message may also ask the relay to end its session (docs/adr/0079,
amendment of 2026-12-08). Writing ``/exit`` into the inbox does not do it:
measured on Claude Code 2.1.340, the text reaches the model as a message
from another session, and the model declines to end a session a peer asked
it to end. What does: ``SIGTERM`` to the Claude Code process, measured on
the same version to end it within four seconds and to run its
``SessionEnd`` hook, which closes the session on the server as an exit
typed in the terminal would. If the process is still there after
:data:`CLOSE_GRACE_S`, its tmux pane is killed, and then the process.

A message of kind ``reset`` (docs/adr/0119) is the boundary rule's, and
nothing is ended for it: the relay asks the session's launcher
(``mycelium claude``, :mod:`mycelium_cli.launcher`) to type ``/clear`` into
it, which starts a new conversation in the same process, and waits for that
conversation's ``SessionStart`` to say whether the server accepted it as the
successor (:func:`reset`). A session not started under the launcher is
refused the reset.

The relay exits at the first poll that finds that process gone. A dead
process's pid is not taken again within one poll: on the machine this was
measured on, pids advanced by about a hundred a second against a
``pid_max`` of 4 194 304, so a pid comes back after hours, not seconds.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import signal
import socket
import subprocess
import tempfile
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from mycelium_cli import agent_host, launcher, session_hook
from mycelium_cli.cmds._common import client, get_json
from mycelium_cli.config import state_dir
from mycelium_cli.session_sync import HOOK_TIMEOUT_S

#: How often the relay asks for a message: the longest a message waits once
#: it is written on the page. Ten sessions make two requests a second, each
#: an indexed read (docs/adr/0079, section 3).
POLL_S = 5.0

#: A socket that does not take two short lines in this long is not a session
#: that will.
_WRITE_TIMEOUT_S = 5.0

#: The longest failure the server stores.
_FAILURE_CHARS = 300

#: What this relay carries out, said at every claim. ``close`` is in it:
#: a relay that leaves it out is never handed one by the server.
KINDS = ("text", "close", "reset")

#: How long the launcher may wait to type ``/clear``: for the turn the
#: reset follows to end (its ``Stop`` hook is still running when the reset is
#: claimed), and for the person's input line to be empty. A reset not typed
#: by then is not done, with the reason.
RESET_TYPE_WAIT_S = 30.0

#: How long, once ``/clear`` is typed, the new conversation's
#: ``SessionStart`` has to say the server accepted it as the successor.
#: Measured on Claude Code 2.1.346: within a second.
RESET_START_WAIT_S = 15.0

#: How long a process asked to end with SIGTERM is given before its pane is
#: killed. Measured: Claude Code 2.1.340 ended in under four seconds, hooks
#: included; ``SessionEnd`` waits on the server for at most four more.
CLOSE_GRACE_S = 10.0

#: After the pane, and again after SIGKILL, how long to wait for the
#: process to be gone.
_KILL_WAIT_S = 3.0


@dataclass(frozen=True, slots=True)
class Inbox:
    """The way into one Claude Code process."""

    socket_path: str
    token: str
    host_pid: int
    #: The tmux pane the session runs in, when it runs in one: what is
    #: killed when the process does not end on its own.
    tmux_pane: str | None = None

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> Inbox | None:
        """None when the process offers no way in: a host older than the
        inbox, a bare ``-p`` session, which binds no socket."""
        path = env.get("CLAUDE_CODE_MESSAGING_SOCKET") or ""
        token = env.get("CLAUDE_CODE_MESSAGING_TOKEN") or ""
        pid = env.get("CLAUDE_PID") or ""
        if not (path and token and pid.isdigit()):
            return None
        pane = env.get("TMUX_PANE") or ""
        return cls(
            socket_path=path,
            token=token,
            host_pid=int(pid),
            tmux_pane=pane if pane.startswith("%") else None,
        )


def frames(token: str, text: str) -> bytes:
    """What the relay writes: an auth line, then the message as a user turn,
    one JSON object per line. The second line's shape is not on Claude
    Code's public page; the armed end-to-end test is what notices if it
    changes (docs/adr/0079, what this does not cover)."""
    auth = {"type": "auth", "token": token}
    message = {"type": "user", "message": {"role": "user", "content": text}}
    return (json.dumps(auth) + "\n" + json.dumps(message) + "\n").encode()


def write(inbox: Inbox, text: str) -> str | None:
    """Write one message into the session. The failure, or None when the
    socket took it; it answers nothing either way, so None is not proof that
    the session read it."""
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(_WRITE_TIMEOUT_S)
            s.connect(inbox.socket_path)
            s.sendall(frames(inbox.token, text))
    except OSError as exc:
        return f"the session's inbox refused the message: {type(exc).__name__}: {exc}"[
            :_FAILURE_CHARS
        ]
    return None


def _gone_within(pid: int, seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if not alive(pid):
            return True
        time.sleep(0.2)
    return not alive(pid)


def end(inbox: Inbox, *, grace_s: float = CLOSE_GRACE_S) -> str | None:
    """End the session's process, as an exit typed in it would, for a
    person's close. The failure, or None once the process is gone.

    SIGTERM first: the host exits as it does on an exit typed in it, and
    runs its ``SessionEnd`` hook. A process still there after ``grace_s``
    loses its tmux pane, when it runs in one, which also closes the window
    when it was the only pane; then SIGKILL. The relay is not in the
    process's group (it was started in a session of its own), so none of
    this reaches it."""
    pid = inbox.host_pid
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return None
    except PermissionError as exc:
        return f"the session's process could not be signalled: {exc}"[:_FAILURE_CHARS]
    if _gone_within(pid, grace_s):
        return None
    if inbox.tmux_pane:
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            subprocess.run(  # noqa: S603  # tmux by name, a pane id read from the host's own environment and checked to start with %
                ["tmux", "kill-pane", "-t", inbox.tmux_pane],  # noqa: S607  # tmux is found on PATH as the person's shell finds it
                check=False,
                timeout=_KILL_WAIT_S,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        if _gone_within(pid, _KILL_WAIT_S):
            return None
    with contextlib.suppress(ProcessLookupError):
        os.kill(pid, signal.SIGKILL)
    if _gone_within(pid, _KILL_WAIT_S):
        return None
    return "the session's process is still running after SIGTERM and SIGKILL"


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # it exists; it is not ours to signal
    return True


def reset(
    inbox: Inbox,
    *,
    session_id: str,
    since: float | None = None,
    launcher_dir: str | None,
    type_wait_s: float | None = None,
    start_wait_s: float | None = None,
) -> str | None:
    """Carry out a reset: the launcher types ``/clear``, and the new
    conversation's ``SessionStart`` opens it as the successor. The failure,
    or None once the server has accepted the successor.

    ``session_id`` is the session the reset was claimed for, read once by
    the caller at ``since``: a conversation that started after it (the
    person's own /clear) is not the one the reset names, and the launcher
    refuses an order the person has submitted a line after.

    Nothing is ended here. A reset the launcher could not type leaves the
    session as it was. One typed whose successor did not open within
    ``start_wait_s`` is reported failed: the server then accepts no
    successor for it, and the conversation, cleared or not, goes on as an
    ordinary session."""
    if not launcher_dir or not os.path.isdir(launcher_dir):
        return (
            "the session was not started with `mycelium claude`, so nothing can type /clear into it"
        )
    succession = Path(launcher_dir) / launcher.SUCCESSION
    with contextlib.suppress(FileNotFoundError):
        succession.unlink()
    answer = launcher.order_clear(
        launcher_dir,
        session_id,
        wait_s=RESET_TYPE_WAIT_S if type_wait_s is None else type_wait_s,
        since=since,
    )
    if answer.get("typed") is not True:
        return str(answer.get("reason") or "/clear was not typed")[:_FAILURE_CHARS]
    deadline = time.monotonic() + (RESET_START_WAIT_S if start_wait_s is None else start_wait_s)
    while time.monotonic() < deadline:
        try:
            outcome = json.loads(succession.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            time.sleep(0.2)
            continue
        if outcome.get("previous") != session_id:
            time.sleep(0.2)
            continue
        if outcome.get("refused"):
            return f"the new conversation was not accepted: {outcome['refused']}"[:_FAILURE_CHARS]
        return None
    return (
        "/clear was typed but no new conversation opened as the successor within "
        f"{int(RESET_START_WAIT_S if start_wait_s is None else start_wait_s)} s"
    )


# ---------------------------------------------------------------------------
# Which session the process is in
# ---------------------------------------------------------------------------


def _dir() -> Path:
    return state_dir() / "relay"


def _pointer(host_pid: int) -> Path:
    return _dir() / f"{host_pid}.session"


def _lock(host_pid: int) -> Path:
    return _dir() / f"{host_pid}.lock"


def point(host_pid: int, host_ref: str) -> None:
    """Say which session the process is in now. Atomic: the relay reads it
    at every poll."""
    d = _dir()
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".tmp-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(host_ref)
        os.replace(tmp, _pointer(host_pid))
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _current_ref(host_pid: int) -> str | None:
    """The host's id of the session the process is in, or None."""
    try:
        return _pointer(host_pid).read_text(encoding="utf-8").strip() or None
    except OSError:
        return None


def _current_session(host_pid: int) -> str | None:
    """The Mycelium session id of the session the process is in, or None
    when its hooks have not opened one."""
    ref = _current_ref(host_pid)
    state = agent_host.load_state(ref) if ref else None
    return state.session_id if state else None


# ---------------------------------------------------------------------------
# The loop
# ---------------------------------------------------------------------------


class Relay:
    """One poll at a time, so that a test drives it without a clock."""

    def __init__(self, inbox: Inbox, client: httpx.Client) -> None:
        self.inbox = inbox
        self.client = client
        #: An outcome the server did not take (it was unreachable). Sent
        #: again before anything else is claimed: without it, a message the
        #: session received would read as "may not have arrived".
        self.unsent: dict[str, Any] | None = None

    def poll(self) -> None:
        if self.unsent is not None:
            self._settle(self.unsent)
        # Read once: the reset below acts on the session claimed for, and on
        # nothing the person submitted after this moment.
        seen_at = time.time()
        session_id = _current_session(self.inbox.host_pid)
        if session_id is None:
            return
        resp = self.client.post(
            "/sessions/messages/claim", json={"session_id": session_id, "kinds": list(KINDS)}
        )
        if resp.status_code == 404:
            # Closed by the server while the process lives (three silent
            # days); the session's next hook reopens it. Not a reason to exit.
            return
        message = get_json(resp)["message"]
        if message is None:
            return
        if message.get("kind") == "close":
            failure = end(self.inbox, grace_s=CLOSE_GRACE_S)
        elif message.get("kind") == "reset":
            failure = reset(
                self.inbox,
                session_id=session_id,
                since=seen_at,
                launcher_dir=os.environ.get(launcher.ENV),
            )
        else:
            failure = write(self.inbox, str(message["text"]))
        self._settle(
            {"message_id": message["id"], "delivered": failure is None, "failure": failure}
        )

    def _settle(self, outcome: dict[str, Any]) -> None:
        self.unsent = outcome
        get_json(self.client.post("/sessions/messages/outcome", json=outcome))
        self.unsent = None


def run(inbox: Inbox) -> None:
    """Serve the process until it is gone. Returns at once when another
    relay already serves it."""
    _dir().mkdir(parents=True, exist_ok=True, mode=0o700)
    lock_path = _lock(inbox.host_pid)
    with lock_path.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        last_error = ""
        try:
            with client(timeout=HOOK_TIMEOUT_S) as c:
                relay = Relay(inbox, c)
                while alive(inbox.host_pid):
                    try:
                        relay.poll()
                        last_error = ""
                    except Exception as exc:  # a server that is down is waited out, not fatal
                        error = f"relay: {type(exc).__name__}: {exc}"
                        if error != last_error:  # one line per outage, not one per poll
                            session_hook.log(error)
                        last_error = error
                    time.sleep(POLL_S)
        finally:
            for p in (_pointer(inbox.host_pid), lock_path):
                with contextlib.suppress(OSError):
                    p.unlink()
