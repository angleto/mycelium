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

A message of kind ``reset`` (docs/adr/0118) is the boundary rule's: the
relay checks that the session is idle in the host's registry and runs in
tmux, ends it with the same :func:`end` a person's close uses, and starts a
fresh session in the same pane (:func:`restart`), which opens as the
successor of this one.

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
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from mycelium_cli import agent_host, session_hook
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

#: How long a reset waits for the host to list its session as idle. The
#: reset is queued by the ``Stop`` hook of the turn it follows, which may
#: still be running when the relay claims it; a session still not idle after
#: this long is busy, and the reset fails rather than cut a turn.
RESET_IDLE_WAIT_S = 10.0

#: What the fresh session is asked first. A literal: nothing from the server
#: or the transcript reaches the command line. What to take back and where
#: the handoff is reach it through its start context (``session_hook``).
RESTART_PROMPT = (
    "Mycelium restarted this session at a successful boundary of the previous one "
    "(mycelium docs/adr/0118). Follow this session's Mycelium context: open your worker, "
    "take the task back, read the handoff, and ask the person the question it records."
)

#: The variables the fresh session's shell is given (docs/adr/0118 section 6).
ENV_SUCCEEDS = "MYCELIUM_RESET_SUCCEEDS"
_ENV_PROMPT = "MYCELIUM_RESET_PROMPT"

#: What the pane runs: the person's shell, interactive so it finds ``claude``
#: where the person's own shell does, starting the session and then staying
#: as the shell the pane had. Literal: the prompt and the predecessor travel
#: as environment variables (``-e``), never as shell syntax.
_RESTART_SCRIPT = f'claude "${_ENV_PROMPT}"; unset {ENV_SUCCEEDS} {_ENV_PROMPT}; exec "$SHELL"'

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


def end(
    inbox: Inbox,
    *,
    grace_s: float = CLOSE_GRACE_S,
    replace: Callable[[], str | None] | None = None,
) -> str | None:
    """End the session's process, as an exit typed in it would. The
    failure, or None once the process is gone.

    SIGTERM first: the host exits as it does on an exit typed in it, and
    runs its ``SessionEnd`` hook. The relay is not in the process's group
    (it was started in a session of its own), so none of this reaches it.

    For a close, a process still there after ``grace_s`` loses its tmux
    pane, which also closes the window when it was the only pane; then
    SIGKILL.

    For a reset, ``replace`` starts the fresh session in the pane, and the
    pane is never killed: a killed pane has nowhere for the fresh session to
    start. ``respawn-pane -k`` itself ends whatever is still running in the
    pane, the old session included if it ignored SIGTERM. When ``replace``
    fails, its failure is the answer and nothing more is done: the old
    session, if it is still there, goes on rather than leave an empty
    window. When it succeeds and the old process is still there, SIGKILL is
    the last resort."""
    pid = inbox.host_pid
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    except PermissionError as exc:
        return f"the session's process could not be signalled: {exc}"[:_FAILURE_CHARS]
    gone = _gone_within(pid, grace_s)
    if replace is not None:
        failure = replace()
        if failure is not None:
            return failure
        if gone or _gone_within(pid, _KILL_WAIT_S):
            return None
    elif gone:
        return None
    elif inbox.tmux_pane:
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


def _idle(host_pid: int, wait_s: float) -> str | None:
    """None once the host lists the process's session as ``idle``, else why
    not. ``busy`` and ``waiting`` (a permission, a question) are a session
    in use; a registry that cannot be read is no answer to act on."""
    deadline = time.monotonic() + wait_s
    while True:
        try:
            live = [x for x in agent_host.live_sessions() if x.pid == host_pid]
        except agent_host.HostRegistryError as exc:
            return f"the host's registry could not be read: {exc}"[:_FAILURE_CHARS]
        status = live[0].status if live else None
        if status == "idle":
            return None
        if time.monotonic() >= deadline:
            return (
                "the session is not idle, so it was not reset: "
                + (f"the host lists it as {status}" if live else "the host does not list it")
            )[:_FAILURE_CHARS]
        time.sleep(0.5)


def _shell() -> str:
    shell = os.environ.get("SHELL") or ""
    return shell if shell.startswith("/") else "/bin/sh"


def restart_argv(pane: str, cwd: str, previous_session_id: str) -> list[str]:
    """The tmux command that starts the fresh session in ``pane``.

    ``respawn-pane -k`` ends what is left in the pane: the shell the old
    session ran from, and the old session itself if SIGTERM did not end it
    (:func:`end`, the one close path, decides when). Every value not written
    here is an argument or an environment variable, never shell syntax."""
    return [
        "tmux",
        "respawn-pane",
        "-k",
        "-t",
        pane,
        "-c",
        cwd,
        "-e",
        f"{ENV_SUCCEEDS}={previous_session_id}",
        "-e",
        f"{_ENV_PROMPT}={RESTART_PROMPT}",
        _shell(),
        "-ic",
        _RESTART_SCRIPT,
    ]


def _tmux(argv: list[str], what: str) -> str | None:
    """Run one tmux command. Its failure, naming ``what``, or None."""
    try:
        r = subprocess.run(  # noqa: S603  # argv list, no shell: tmux by name, a pane id checked to start with %, and values passed as arguments
            ["tmux", *argv],  # noqa: S607  # tmux is found on PATH as the person's shell finds it
            check=False,
            timeout=_KILL_WAIT_S,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return f"tmux could not {what}: {exc}"[:_FAILURE_CHARS]
    if r.returncode != 0:
        return f"tmux could not {what}: {r.stderr.strip()}"[:_FAILURE_CHARS]
    return None


def hold_pane(pane: str) -> str | None:
    """Keep the pane when its process exits (``remain-on-exit``), so a
    session started as the pane's own command, with no shell around it,
    leaves a pane for the fresh one. Undone by :func:`restart`."""
    return _tmux(["set-option", "-p", "-t", pane, "remain-on-exit", "on"], "hold the pane")


def restart(pane: str, cwd: str, previous_session_id: str) -> str | None:
    """Start the fresh session in the pane, then let the pane go back to
    its own ``remain-on-exit``. The failure, or None."""
    failure = _tmux(restart_argv(pane, cwd, previous_session_id)[1:], "start the fresh session")
    _tmux(["set-option", "-p", "-u", "-t", pane, "remain-on-exit"], "release the pane")
    return failure


def reset(inbox: Inbox, *, idle_wait_s: float | None = None) -> str | None:
    """Carry out a reset: refuse a session not in tmux or not idle, end it
    through :func:`end` with the fresh session started in its pane. The
    failure, or None once the fresh session has been started and the old
    process is gone. A reset is reported delivered only then: the server
    closes the session on a delivered reset, and lets a successor open only
    after one."""
    ref = _current_ref(inbox.host_pid)
    state = agent_host.load_state(ref) if ref else None
    if state is None or not state.cwd:
        return "the session's directory is not known on this machine, so it was not reset"
    pane = inbox.tmux_pane
    if not pane:
        return "the session is not in tmux, so a fresh one has no window to start in"
    not_idle = _idle(inbox.host_pid, RESET_IDLE_WAIT_S if idle_wait_s is None else idle_wait_s)
    if not_idle is not None:
        return not_idle
    cwd, previous = state.cwd, state.session_id
    held = hold_pane(pane)
    if held is not None:
        return held
    failure = end(inbox, grace_s=CLOSE_GRACE_S, replace=lambda: restart(pane, cwd, previous))
    if failure is not None:
        session_hook.log(f"relay: reset of {previous}: {failure}")
        return failure
    # Ended on purpose, not lost: nothing for a restore to offer
    # (docs/adr/0080). The old session stays resumable by its id.
    agent_host.drop_state(state.host_ref)
    return None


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
            failure = reset(self.inbox)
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
