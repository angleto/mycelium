"""``mycelium claude``: Claude Code under a terminal the launcher owns
(docs/adr/0119 section 5).

The launcher runs ``claude`` on a pty of its own and passes everything
through: the person's keystrokes to the session, the session's output to the
terminal, window resizes, signals, and at the end the session's exit status.
It is meant to be aliased as ``claude``. Without a terminal (``claude -p``
in a pipe) it is plain ``claude``: there is nothing to own.

What owning the terminal adds is one act, for the boundary rule: when the
session's own ``Stop`` hook has been told by the server to reset
(``session_boundary``), the hook hands the launcher an order for that
session and that turn, carrying the single-use token the server answered
with, and the launcher types ``/clear`` and Enter into the session once the
turn has ended, as the person would, in the same process.

The socket is reachable by every process of the person, the session's own
model included (its shell inherits :data:`ENV`), so the launcher takes no
order on its sender's word: before typing it redeems the order with the
server, which succeeds once, for a reset it decided at that session and
turn with that token, while the project is authorized and the session has
not gone on. That single use is the server's alone: the launcher keeps no
list of orders it took, since one with a token the server did not redeem
must not keep out the real order for the same turn. And what it compares
the person's Enters with is the turn's start as the server recorded it
with the decision, never a time in the order.

The hook keeps its connection open until it exits, so the launcher sees the
hook's exit as the end of the connection. From then on: the host's
registry, asked after that exit, lists the session as idle (another
``Stop`` hook may have kept the turn going, and a line the person queued
may start the next one), and the person's input line is empty, which the
launcher knows because every byte the person types passes through it; then
the order is redeemed; then the registry, asked again after the
redemption, must list the session idle and in the conversation the reset is
for, and ``/clear`` is typed at once; before its Enter the registry is
asked once more, and a session no longer idle gets the text erased and no
Enter. A line the person submitted after the turn began voids the order.
Otherwise it waits, up to the order's bound; a missed order is recorded
with the reason, and never retried. Keys typed while ``/clear`` is being
typed are held until its Enter, then passed on to the next conversation.

The new conversation's ``SessionStart`` hook tells the launcher, over the
same socket, whether the server accepted it as the successor. Once it has,
and that hook has exited, the launcher types :data:`SUCCESSOR_PROMPT` into
it under the same guards, so the successor starts working without waiting
for its person. Only for a clear the launcher typed itself: a ``/clear``
the person types is followed by nothing. A prompt it cannot type within the
bound is recorded with the reason, and not retried.

The session learns where its launcher is from ``MYCELIUM_LAUNCHER``: a
directory of its own (mode 0700, in the user's runtime directory) holding
the control socket the hooks connect to, and ``cleared.json``, which carries
a clear the launcher typed to the next ``SessionStart``.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import errno
import fcntl
import json
import os
import pty
import select
import shutil
import signal
import socket
import sys
import tempfile
import termios
import threading
import time
import tty
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agent_harness_adapters import discovery
from agent_harness_adapters.adapter import HostRegistryError
from agent_harness_adapters.vocabulary import HostId

ENV = "MYCELIUM_LAUNCHER"
SOCKET = "control.sock"
CLEARED = "cleared.json"

#: Between ``/clear`` and Enter: Claude Code's input completes slash
#: commands as they are typed, and Enter must find the command whole. What
#: the person types meanwhile is held, and passed on after the Enter.
_ENTER_AFTER_S = 0.3

#: What the launcher types into the successor of a reset, once the server
#: accepted it, to start its first turn. A literal: the handoff itself
#: reaches the conversation through its start context, never as typed text.
SUCCESSOR_PROMPT = "Continue from the handoff."

#: How long an order may wait, from its arrival to ``/clear`` typed (for
#: the hook to exit, the turn to end and the person's line to be empty), and
#: again, from the successor's start hook's exit, to its prompt typed.
CLEAR_WAIT_S = 30.0
#: How long, after ``/clear``, the launcher waits for the new conversation's
#: ``SessionStart`` to report the server's answer. Measured on Claude Code
#: 2.1.346: within a second.
SUCCESSOR_WAIT_S = 15.0
#: Between two questions to the registry while an order waits. ``claude
#: agents --json`` costs a process; it runs beside the proxy, never in its
#: way.
_IDLE_EVERY_S = 0.5
#: How long a hook waits for the launcher to take what it sent.
_HOOK_REPLY_S = 2.0
#: The resolution of the transcript's timestamps: a turn's first record is
#: stamped in milliseconds, truncated, after the Enter that submitted it.
_STAMP_S = 0.001
_FOCUS_REPORTS = (b"\x1b[I", b"\x1b[O")


class InputLine:
    """Whether the person's input line is empty, from the bytes they typed.

    Empty at the start, and again after an Enter with nothing typed after
    it. Anything else typed makes it not empty until the next Enter, even
    keys that leave no text (an arrow, a deletion): the launcher cannot see
    the line, only the keys, and a line it is not sure of is not empty. The
    terminal's focus reports are not the person typing. Enter is a carriage
    return not preceded by Escape (Option or Alt with Enter inserts a new
    line in Claude Code's input instead)."""

    def __init__(self) -> None:
        self.empty = True
        #: When the person last submitted a line (wall clock), or None.
        self.last_submit: float | None = None

    def feed(self, data: bytes) -> None:
        for report in _FOCUS_REPORTS:
            data = data.replace(report, b"")
        if not data:
            return
        submitted = data.rfind(b"\r")
        while submitted > 0 and data[submitted - 1 : submitted] == b"\x1b":
            submitted = data.rfind(b"\r", 0, submitted - 1)
        if submitted >= 0:
            self.empty = data[submitted + 1 :] == b""
            self.last_submit = time.time()
        else:
            self.empty = False


class _Query(threading.Thread):
    """One question to the host's registry: is ``pid`` idle, and in which
    conversation? Asked when a step needs it and answered once; only the
    step that asked reads it, so no answer given before a step began is
    ever typed on."""

    def __init__(self, pid: int) -> None:
        super().__init__(daemon=True)
        self.pid = pid
        self.begun = time.monotonic()
        self.answer: str | None = None
        self.host_ref = ""
        self.start()

    def run(self) -> None:
        answer: str
        try:
            live = [
                x for x in discovery.live_sessions(HostId.CLAUDE_CODE.value) if x.pid == self.pid
            ]
            answer = (live[0].status or "unknown") if live else "unlisted"
            self.host_ref = live[0].host_ref if live else ""
        except HostRegistryError as exc:
            answer = f"unreadable ({exc})"
        self.answer = answer


class _Redemption(threading.Thread):
    """The order redeemed with the server (``sessions.reset_redeem``):
    ``host_ref`` and ``turn_started`` when it succeeded, ``refused`` with
    the server's words when it did not."""

    def __init__(self, session_id: str, prompt_id: str, token: str) -> None:
        super().__init__(daemon=True)
        self.args_ = (session_id, prompt_id, token)
        self.done = False
        self.host_ref = ""
        self.turn_started = 0.0
        self.refused: str | None = None
        self.start()

    def run(self) -> None:
        session_id, prompt_id, token = self.args_
        try:
            from mycelium_cli import session_sync as sync

            if not token:
                raise ValueError("the order carries no token")
            self.host_ref, self.turn_started = sync.reset_redeem(
                session_id, prompt_id=prompt_id, token=token
            )
        except Exception as exc:  # any failure is a refusal: nothing is typed
            self.refused = f"{type(exc).__name__}: {exc}"
        self.done = True


class _Order:
    """One reset, from the ``Stop`` hook's order to the successor's first
    prompt.

    ``phase`` is ``turn_end`` (the ``Stop`` hook that sent the order has not
    exited), ``clear`` (waiting for the session idle and the line empty),
    ``redeem`` (asking the server), ``confirm`` (the registry asked after
    the redemption), ``successor`` (waiting for the new conversation's
    ``SessionStart`` to say what the server answered), ``start`` (accepted;
    waiting for that hook to exit) or ``prompt`` (typing
    :data:`SUCCESSOR_PROMPT`)."""

    def __init__(self, conn: socket.socket, req: dict[str, Any]) -> None:
        #: The hook this order waits on, while it runs: the ``Stop`` hook,
        #: then the successor's ``SessionStart`` hook.
        self.conn: socket.socket | None = conn
        self.session_id = str(req["session_id"])
        self.prompt_id = str(req["prompt_id"])
        self.token = str(req.get("token") or "")
        self.host_ref = str(req.get("host_ref") or "")
        self.cwd = str(req.get("cwd") or "")
        #: A line the person submits after this (wall clock) voids the
        #: order: from the turn's start the server recorded on, for the
        #: clear (known once redeemed); from the clear's Enter on, for the
        #: prompt.
        self.since: float | None = None
        #: The conversation the reset is for, as the server named it.
        self.expect_host = ""
        self.wait_s = float(req.get("wait_s") or CLEAR_WAIT_S)
        self.phase = "turn_end"
        self.deadline = time.monotonic() + self.wait_s
        #: While a text is typed: when its Enter is due, and what was typed.
        self.enter_at: float | None = None
        self.text = ""
        self.query: _Query | None = None
        self.next_query_at = 0.0
        self.redemption: _Redemption | None = None
        #: For the record: when the hook exited (monotonic), how often the
        #: registry was asked after it, what it said first and last, when
        #: the order was redeemed, and how old the registry's idle answer
        #: was when Enter went (from the start of that question).
        self.hook_exit: float | None = None
        self.hook_exit_at: float | None = None
        self.asked = 0
        self.first_answer: str | None = None
        self.last_answer: str | None = None
        self.redeemed_after_s: float | None = None
        self.idle_to_enter_s: float | None = None
        #: The new conversation's host session id, once accepted.
        self.successor_ref = ""

    def begin(self, phase: str, wait_s: float) -> None:
        self.phase = phase
        self.deadline = time.monotonic() + wait_s
        self.query = None
        self.next_query_at = 0.0
        self.asked = 0
        self.first_answer = self.last_answer = None
        # Each step's record carries its own timings: the prompt is never
        # redeemed, and must not carry the clear's redemption.
        self.redeemed_after_s = None
        self.idle_to_enter_s = None

    def timing(self) -> dict[str, Any]:
        after = time.monotonic() - self.hook_exit if self.hook_exit is not None else None
        return {
            "hook_exit_at": self.hook_exit_at,
            "after_hook_exit_s": round(after, 3) if after is not None else None,
            "redeemed_after_hook_exit_s": self.redeemed_after_s,
            "idle_to_enter_s": self.idle_to_enter_s,
            "registry_asked": self.asked,
            "registry_first": self.first_answer,
            "registry_last": self.last_answer,
        }

    def drop(self) -> None:
        if self.conn is not None:
            with contextlib.suppress(OSError):
                self.conn.close()
            self.conn = None


def _real_claude() -> str:
    found = shutil.which("claude")
    if found is None:
        raise SystemExit("mycelium claude: no `claude` on PATH")
    return found


def _exit_code(status: int) -> int:
    code = os.waitstatus_to_exitcode(status)
    return 128 - code if code < 0 else code


def _launcher_dir() -> Path:
    """A directory of this launcher's own, mode 0700, where sockets go: the
    user's runtime directory, else the system's temporary one. Not the state
    directory: a socket's path is limited to 107 bytes, and a state directory
    can be deeper than that (measured: a test's temporary state directory
    under xdist was)."""
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    base = runtime if runtime and os.path.isdir(runtime) else None
    return Path(tempfile.mkdtemp(prefix="mycelium-claude-", dir=base))


def _copy_winsize(master: int) -> None:
    with contextlib.suppress(OSError):
        size = fcntl.ioctl(sys.stdin.fileno(), termios.TIOCGWINSZ, b"\0" * 8)
        fcntl.ioctl(master, termios.TIOCSWINSZ, size)


def _answer(conn: socket.socket, answer: dict[str, Any], *, close: bool) -> None:
    with contextlib.suppress(OSError):
        conn.sendall(json.dumps(answer).encode() + b"\n")
    if close:
        conn.close()


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    real = _real_claude()
    if os.environ.get(ENV) or not (sys.stdin.isatty() and sys.stdout.isatty()):
        # Nested under a launcher already, or no terminal to own.
        os.execvp(real, [real, *args])  # noqa: S606  # the person's own claude, with their arguments
    d = _launcher_dir()
    sock_path = d / SOCKET
    with contextlib.suppress(FileNotFoundError):
        sock_path.unlink()
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(sock_path))
    listener.listen(4)
    try:
        return _run(real, args, d, listener)
    finally:
        listener.close()
        shutil.rmtree(d, ignore_errors=True)


def _run(real: str, args: list[str], d: Path, listener: socket.socket) -> int:
    pid, master = pty.fork()
    if pid == 0:  # the session
        os.environ[ENV] = str(d)
        os.execvp(real, [real, *args])  # noqa: S606  # the person's own claude, with their arguments
    stdin = sys.stdin.fileno()
    stdout = sys.stdout.fileno()
    _copy_winsize(master)
    saved = termios.tcgetattr(stdin)
    resized = threading.Event()
    forwarded = (signal.SIGTERM, signal.SIGHUP, signal.SIGINT, signal.SIGQUIT)
    old_handlers = {s: signal.getsignal(s) for s in (*forwarded, signal.SIGWINCH)}
    signal.signal(signal.SIGWINCH, lambda *_: resized.set())
    for s in forwarded:
        signal.signal(s, lambda signum, _frame: _forward(pid, signum))
    line = InputLine()
    order: _Order | None = None
    clients: dict[int, tuple[socket.socket, bytes]] = {}
    held = b""
    status: int | None = None
    tty.setraw(stdin)
    try:
        while status is None:
            if resized.is_set():
                resized.clear()
                _copy_winsize(master)
            waited = order.conn.fileno() if order is not None and order.conn is not None else -1
            fds = [master, stdin, listener.fileno(), *clients]
            if waited >= 0:
                fds.append(waited)
            # While the registry or the server is being asked, look again
            # soon: what the answer allows is done as soon as it arrives.
            asking = order is not None and (order.query is not None or order.redemption is not None)
            try:
                readable, _, _ = select.select(fds, [], [], 0.01 if asking else 0.1)
            except InterruptedError:
                readable = []
            if master in readable:
                try:
                    data = os.read(master, 65536)
                except OSError as exc:
                    if exc.errno != errno.EIO:
                        raise
                    data = b""
                if data:
                    os.write(stdout, data)
            if stdin in readable:
                data = os.read(stdin, 65536)
                if not data:  # the terminal went away
                    _forward(pid, signal.SIGHUP)
                elif order is not None and order.enter_at is not None:
                    # A line is half typed: the person's keys wait for its
                    # Enter, and then go on.
                    held += data
                else:
                    line.feed(data)
                    os.write(master, data)
            if listener.fileno() in readable:
                conn, _ = listener.accept()
                clients[conn.fileno()] = (conn, b"")
            for fd in [f for f in clients if f in readable]:
                conn, buf = clients[fd]
                chunk = conn.recv(4096)
                buf += chunk
                if b"\n" in buf or not chunk:
                    del clients[fd]
                    order = _take(conn, buf, order)
                else:
                    clients[fd] = (conn, buf)
            if order is not None and waited in readable and order.conn is not None:
                if not order.conn.recv(4096):
                    _hook_exited(order)
            if order is not None:
                order = _advance(order, line, pid, master, d)
            if held and (order is None or order.enter_at is None):
                line.feed(held)
                os.write(master, held)
                held = b""
            done, st = os.waitpid(pid, os.WNOHANG)
            if done:
                status = st
        with contextlib.suppress(OSError):
            while select.select([master], [], [], 0.05)[0]:
                data = os.read(master, 65536)
                if not data:
                    break
                os.write(stdout, data)
    finally:
        termios.tcsetattr(stdin, termios.TCSADRAIN, saved)
        for s, h in old_handlers.items():
            signal.signal(s, h)
        if order is not None:
            _give_up(order, "the session ended first")
    return _exit_code(status)


def _forward(pid: int, signum: int) -> None:
    with contextlib.suppress(ProcessLookupError):
        os.kill(pid, signum)


def _take(conn: socket.socket, buf: bytes, order: _Order | None) -> _Order | None:
    """What a hook sent: an order to clear, from a ``Stop`` hook, or what
    the server answered a successor, from a ``SessionStart`` hook. The
    connection of the hook the order now waits on is kept; every other one
    is answered and closed. Nothing here is believed: an order is carried
    out only once the server redeems it."""
    try:
        req = json.loads(buf.split(b"\n", 1)[0] or b"{}")
        if not isinstance(req, dict):
            raise TypeError(req)
    except (ValueError, TypeError):
        _answer(conn, {"accepted": False, "reason": "not understood"}, close=True)
        return order
    if isinstance(req.get("clear"), dict):
        if order is not None:
            _answer(conn, {"accepted": False, "reason": "another clear is waiting"}, close=True)
            return order
        try:
            taken = _Order(conn, req["clear"])
        except (KeyError, ValueError, TypeError):
            _answer(conn, {"accepted": False, "reason": "not understood"}, close=True)
            return order
        _answer(conn, {"accepted": True}, close=False)
        return taken
    started = req.get("started")
    if not isinstance(started, dict):
        _answer(conn, {"accepted": False, "reason": "not understood"}, close=True)
        return order
    if order is None or order.phase != "successor" or started.get("previous") != order.session_id:
        _answer(conn, {"accepted": False, "reason": "no clear of this session waits"}, close=True)
        return order
    if not started.get("session_id"):
        # The server refused the succession; that hook records it.
        _answer(conn, {"accepted": True}, close=True)
        return None
    _answer(conn, {"accepted": True}, close=False)
    order.conn = conn
    order.successor_ref = str(started.get("host_ref") or "")
    order.phase = "start"
    return order


def _hook_exited(order: _Order) -> None:
    """The hook the order waited on has exited. Only from now on is the
    registry asked whether the session is idle."""
    order.drop()
    order.hook_exit = time.monotonic()
    order.hook_exit_at = round(time.time(), 3)
    if order.phase == "turn_end":
        order.begin("clear", max(0.0, order.deadline - time.monotonic()))
    elif order.phase == "start":
        order.begin("prompt", order.wait_s)


def _ask(order: _Order, pid: int, now: float) -> _Query | None:
    """The registry's answer to a question asked during this step, once it
    has one; a question is put when none is pending, every
    :data:`_IDLE_EVERY_S`. Each answer is read once."""
    q = order.query
    if q is not None and q.answer is not None:
        order.query = None
        order.last_answer = q.answer
        if order.first_answer is None:
            order.first_answer = q.answer
        return q
    if q is None and now >= order.next_query_at:
        order.query = _Query(pid)
        order.asked += 1
        order.next_query_at = now + _IDLE_EVERY_S
    return None


def _type(order: _Order, master: int, text: str, now: float) -> _Order:
    os.write(master, text.encode())
    order.text = text
    order.enter_at = now + _ENTER_AFTER_S
    order.query = None
    order.next_query_at = order.enter_at
    return order


def _advance(order: _Order, line: InputLine, pid: int, master: int, d: Path) -> _Order | None:
    now = time.monotonic()
    if order.phase in ("turn_end", "successor", "start"):
        # A line the person submits meanwhile is read once the hook exits.
        if now < order.deadline:
            return order
        return _give_up(
            order,
            {
                "turn_end": "the Stop hook did not exit",
                "successor": "no new conversation reported to the launcher after /clear",
                "start": "the successor's SessionStart hook did not exit",
            }[order.phase],
        )
    if order.enter_at is not None:
        return _enter(order, line, pid, master, d, now)
    if order.phase == "redeem":
        r = order.redemption
        if r is None or not r.done:
            if now < order.deadline:
                return order
            return _give_up(order, "the server did not answer the redemption in time")
        order.redemption = None
        if r.refused is not None:
            return _give_up(order, f"the server did not redeem the order ({r.refused})")
        order.since = r.turn_started + _STAMP_S
        order.expect_host = r.host_ref
        if order.hook_exit is not None:
            order.redeemed_after_s = round(now - order.hook_exit, 3)
        # The next answer must come from a question asked after this.
        order.phase = "confirm"
        order.query = None
        order.next_query_at = 0.0
    if order.since is not None and line.last_submit is not None and line.last_submit > order.since:
        return _give_up(
            order,
            _SUBMITTED if order.phase != "prompt" else "the person wrote to the successor first",
        )
    q = _ask(order, pid, now)
    if order.phase == "confirm":
        if q is None:
            if now < order.deadline:
                return order
            return _give_up(order, "the registry did not answer after the redemption")
        if q.answer != "idle":
            return _give_up(
                order,
                f"the session was not idle right after the server redeemed the order "
                f"(the host listed it as {q.answer})",
            )
        if order.expect_host and q.host_ref != order.expect_host:
            return _give_up(order, "the session is in another conversation than the reset's")
        if not line.empty:
            return _give_up(order, "the person was typing")
        order.idle_to_enter_s = None
        return _type(order, master, "/clear", now)
    if q is not None and q.answer == "idle" and line.empty:
        if order.phase == "clear":
            order.phase = "redeem"
            order.redemption = _Redemption(order.session_id, order.prompt_id, order.token)
            return order
        return _type(order, master, SUCCESSOR_PROMPT, now)
    if now >= order.deadline:
        if not line.empty:
            why = "the person was typing"
        else:
            why = (
                f"the session was not idle (the host listed it as {order.last_answer or 'unknown'})"
            )
        return _give_up(order, why)
    return order


def _enter(
    order: _Order, line: InputLine, pid: int, master: int, d: Path, now: float
) -> _Order | None:
    """The text is typed; Enter goes once a registry question asked after
    it says the session is still idle. One that does not gets the text
    erased, and no Enter."""
    if order.enter_at is None or now < order.enter_at:
        return order
    q = _ask(order, pid, now)
    if q is None and now < order.deadline + _ENTER_AFTER_S + 2.0:
        return order
    if q is None or q.answer != "idle":
        q_answer = "unanswered" if q is None else q.answer
        os.write(master, b"\x7f" * len(order.text))
        order.enter_at = None
        return _give_up(
            order,
            f"the session stopped being idle while {order.text!r} was typed "
            f"(the host listed it as {q_answer}); the text was erased",
        )
    os.write(master, b"\r")
    order.idle_to_enter_s = round(time.monotonic() - q.begun, 3)
    order.enter_at = None
    if order.phase == "prompt":
        _note_prompt(order, typed=True, reason=None)
        return None
    (d / CLEARED).write_text(
        json.dumps(
            {
                "session_id": order.session_id,
                "prompt_id": order.prompt_id,
                "at": dt.datetime.now(dt.UTC).isoformat(),
            }
        ),
        encoding="utf-8",
    )
    _note_clear(order, typed=True, reason=None)
    # From the clear's Enter on, a line the person submits is written to
    # the next conversation: it is theirs, and is not prompted over.
    order.since = time.time()
    order.begin("successor", SUCCESSOR_WAIT_S)
    return order


_SUBMITTED = (
    "the person submitted a line after the turn began, so the conversation the order names "
    "may have gone on"
)


def _give_up(order: _Order, reason: str) -> _Order | None:
    """End the order without typing, and record why. Not retried."""
    order.drop()
    if order.phase in ("turn_end", "clear", "redeem", "confirm"):
        _note_clear(order, typed=False, reason=reason)
    elif order.phase in ("start", "prompt"):
        _note_prompt(order, typed=False, reason=reason)
    else:
        _log(f"/clear typed for session {order.session_id}; {reason}")
    return None


def _log(message: str) -> None:
    from mycelium_cli import session_hook

    session_hook.log(f"mycelium claude: {message}")


def _note_clear(order: _Order, *, typed: bool, reason: str | None) -> None:
    """Record whether ``/clear`` was typed for the order, and why not, in
    the hooks' log and in the reset shadow."""
    if not typed:
        _log(f"/clear not typed for session {order.session_id}: {reason}")
    try:
        from mycelium_cli import reset_shadow

        reset_shadow.note_clear(
            {"session_id": order.host_ref, "cwd": order.cwd},
            ended_session=order.session_id,
            typed=typed,
            reason=reason,
            timing=order.timing(),
        )
    except Exception as exc:  # the shadow never costs the person their terminal
        _log(f"reset shadow: {type(exc).__name__}: {exc}")


def _note_prompt(order: _Order, *, typed: bool, reason: str | None) -> None:
    """Record whether the successor was prompted, and why not. A prompt not
    typed is not retried: the successor waits for its person, which the
    sessions page shows."""
    if not typed:
        _log(f"the successor of session {order.session_id} was not prompted: {reason}")
    if not order.successor_ref:
        return
    try:
        from mycelium_cli import reset_shadow

        reset_shadow.note_successor_prompt(
            {"session_id": order.successor_ref, "cwd": order.cwd or os.getcwd()},
            typed=typed,
            reason=reason,
            timing=order.timing(),
        )
    except Exception as exc:  # the shadow never costs the person their terminal
        _log(f"reset shadow: {type(exc).__name__}: {exc}")


# ---------------------------------------------------------------------------
# The hooks' side
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class Sent:
    """What a hook sent its launcher: the launcher's answer, and the
    connection, open when the launcher kept it. The hook keeps it open until
    it exits: the launcher reads its end as the hook's exit."""

    answer: dict[str, Any]
    conn: socket.socket | None

    def close(self) -> None:
        if self.conn is not None:
            with contextlib.suppress(OSError):
                self.conn.close()
            self.conn = None


def _send(launcher_dir: str, message: dict[str, Any]) -> Sent:
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(_HOOK_REPLY_S)
    buf = b""
    try:
        s.connect(str(Path(launcher_dir) / SOCKET))
        s.sendall(json.dumps(message).encode() + b"\n")
        while b"\n" not in buf:
            chunk = s.recv(4096)
            if not chunk:
                break
            buf += chunk
    except OSError as exc:
        s.close()
        return Sent(
            {"accepted": False, "reason": f"the launcher could not be reached: {exc}"}, None
        )
    try:
        answer = json.loads(buf.split(b"\n", 1)[0])
    except ValueError:
        answer = None
    if not isinstance(answer, dict):
        s.close()
        return Sent({"accepted": False, "reason": "the launcher gave no answer"}, None)
    return Sent(answer, s)


def order_clear(
    launcher_dir: str,
    *,
    session_id: str,
    prompt_id: str,
    token: str,
    host_ref: str = "",
    cwd: str = "",
    wait_s: float | None = None,
) -> Sent:
    """From a ``Stop`` hook the server told to reset: order the launcher at
    ``launcher_dir`` to type ``/clear`` once this turn (``prompt_id`` of the
    Mycelium session ``session_id``) has ended, within ``wait_s``, with the
    single-use ``token`` the server answered the reset with, which the
    launcher redeems before typing. The answer says whether the order was
    taken; whether it was carried out is recorded by the launcher."""
    return _send(
        launcher_dir,
        {
            "clear": {
                "session_id": session_id,
                "prompt_id": prompt_id,
                "token": token,
                "host_ref": host_ref,
                "cwd": cwd,
                "wait_s": CLEAR_WAIT_S if wait_s is None else wait_s,
            }
        },
    )


def report_start(
    launcher_dir: str, *, previous: str, session_id: str | None, host_ref: str
) -> Sent:
    """From the ``SessionStart`` of a conversation the launcher's ``/clear``
    started: what the server answered its succession of ``previous``
    (``session_id`` None: refused)."""
    return _send(
        launcher_dir,
        {"started": {"previous": previous, "session_id": session_id, "host_ref": host_ref}},
    )


if __name__ == "__main__":
    sys.exit(main())
