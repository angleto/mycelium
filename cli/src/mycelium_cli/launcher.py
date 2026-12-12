"""``mycelium claude``: Claude Code under a terminal the launcher owns
(docs/adr/0119 section 5).

The launcher runs ``claude`` on a pty of its own and passes everything
through: the person's keystrokes to the session, the session's output to the
terminal, window resizes, signals, and at the end the session's exit status.
It is meant to be aliased as ``claude``. Without a terminal (``claude -p``
in a pipe) it is plain ``claude``: there is nothing to own.

What owning the terminal adds is one act, for the boundary rule: when the
relay orders a reset, the launcher types ``/clear`` and Enter into the
session, as the person would, in the same process. It types only when the
host's registry lists the session as idle (its turn has ended) and the
person's input line is empty, which the launcher knows because every byte
the person types passes through it. Otherwise it waits, up to the bound the
order carries, and answers why it did not type. Keys typed while ``/clear``
is being typed are held until its Enter, then passed on to the next
conversation.

Once the server has accepted the new conversation as the successor, which
its ``SessionStart`` hook writes in the launcher's directory, the launcher
types :data:`SUCCESSOR_PROMPT` into it under the same guards, so the
successor starts working without waiting for its person. Only for a clear
the launcher typed itself: a ``/clear`` the person types is followed by
nothing. A prompt it cannot type within the order's bound is recorded in
the reset shadow with the reason, and not retried.

The session learns where its launcher is from ``MYCELIUM_LAUNCHER``: a
directory of its own (mode 0700, in the user's runtime directory) holding
the control socket the relay connects to, and the files that carry a clear
to the next ``SessionStart`` (``cleared.json``, written here) and its
outcome back to the relay (``succession.json``, written by that hook).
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
from pathlib import Path
from typing import Any

from mycelium_cli import agent_host

ENV = "MYCELIUM_LAUNCHER"
SOCKET = "control.sock"
CLEARED = "cleared.json"
SUCCESSION = "succession.json"

#: Between ``/clear`` and Enter: Claude Code's input completes slash
#: commands as they are typed, and Enter must find the command whole. What
#: the person types meanwhile is held, and passed on after the Enter.
_ENTER_AFTER_S = 0.3

#: What the launcher types into the successor of a reset, once the server
#: accepted it, to start its first turn. A literal: the handoff itself
#: reaches the conversation through its start context, never as typed text.
SUCCESSOR_PROMPT = "Continue from the handoff."

#: How long, after ``/clear``, the launcher waits for the new conversation's
#: ``SessionStart`` to report the server's answer: the relay's own bound
#: (``session_relay.RESET_START_WAIT_S``) and a margin.
_SUCCESSOR_WAIT_S = 20.0
#: How often the registry is asked whether the session is idle while an
#: order waits. ``claude agents --json`` costs a process; it runs beside the
#: proxy, never in its way.
_IDLE_EVERY_S = 1.0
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


class _Idle(threading.Thread):
    """Asks the host's registry whether ``pid`` is idle, every second while
    something waits on the answer; ``status`` is the last answer to the
    current request.

    An answer belongs to the request that asked for it. :meth:`begin` starts
    a request: it forgets the last answer, and an answer to a query that
    began before it is dropped, so no order or phase ever types on what the
    registry said before it began (a session idle then may be busy now)."""

    def __init__(self, pid: int) -> None:
        super().__init__(daemon=True)
        self.pid = pid
        self.status: str | None = None
        self.wanted = threading.Event()
        self._lock = threading.Lock()
        self._generation = 0

    def begin(self) -> None:
        with self._lock:
            self._generation += 1
            self.status = None
        self.wanted.set()

    def end(self) -> None:
        self.wanted.clear()

    def run(self) -> None:
        while True:
            self.wanted.wait()
            with self._lock:
                asked = self._generation
            answer: str
            try:
                live = [x for x in agent_host.live_sessions() if x.pid == self.pid]
                answer = (live[0].status or "unknown") if live else "unlisted"
            except agent_host.HostRegistryError as exc:
                answer = f"unreadable ({exc})"
            with self._lock:
                if asked == self._generation and self.wanted.is_set():
                    self.status = answer
            time.sleep(_IDLE_EVERY_S)


class _Order:
    """One reset, from the relay's order to the successor's first prompt.

    ``phase`` is ``clear`` (typing ``/clear``), ``successor`` (waiting for
    the new conversation's ``SessionStart`` to say what the server
    answered) or ``prompt`` (typing :data:`SUCCESSOR_PROMPT`)."""

    def __init__(
        self, conn: socket.socket, session_id: str, wait_s: float, since: float | None = None
    ) -> None:
        self.conn: socket.socket | None = conn
        self.session_id = session_id
        #: When the relay read which conversation the process is in (wall
        #: clock). A line the person submits from then on may have changed
        #: it (a /clear) or started a turn: the order no longer holds.
        self.since = time.time() if since is None else since
        self.wait_s = wait_s
        self.phase = "clear"
        self.deadline = time.monotonic() + wait_s
        self.enter_at: float | None = None
        #: The new conversation's host session id, once accepted.
        self.successor_ref = ""
        #: Whether this phase has asked the registry yet: its answer must be
        #: one given after the phase began.
        self.asked = False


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


def _reply(conn: socket.socket, answer: dict[str, Any]) -> None:
    with contextlib.suppress(OSError):
        conn.sendall(json.dumps(answer).encode() + b"\n")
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
    idle = _Idle(pid)
    idle.start()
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
            fds = [master, stdin, listener.fileno(), *clients]
            try:
                readable, _, _ = select.select(fds, [], [], 0.1)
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
                    # /clear is half typed: the person's keys wait for its
                    # Enter, and then go to the next conversation.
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
            if order is not None:
                order = _advance(order, line, idle, master, d)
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
        if order is not None and order.conn is not None:
            _reply(order.conn, {"typed": False, "reason": "the session ended first"})
    return _exit_code(status)


def _forward(pid: int, signum: int) -> None:
    with contextlib.suppress(ProcessLookupError):
        os.kill(pid, signum)


def _take(conn: socket.socket, buf: bytes, order: _Order | None) -> _Order | None:
    try:
        req = json.loads(buf.split(b"\n", 1)[0] or b"{}")
        session_id = str(req["clear"])
        wait_s = float(req.get("wait_s") or 30)
        since = float(req["since"]) if req.get("since") is not None else None
    except (ValueError, KeyError, TypeError):
        _reply(conn, {"typed": False, "reason": "the order was not understood"})
        return order
    if order is not None:
        _reply(conn, {"typed": False, "reason": "another clear is waiting"})
        return order
    return _Order(conn, session_id, wait_s, since)


def _advance(order: _Order, line: InputLine, idle: _Idle, master: int, d: Path) -> _Order | None:
    now = time.monotonic()
    if order.phase == "successor":
        return _await_successor(order, d, now)
    text = "/clear" if order.phase == "clear" else SUCCESSOR_PROMPT
    if order.enter_at is not None:
        if now < order.enter_at:
            return order
        os.write(master, b"\r")
        idle.end()
        order.enter_at = None
        if order.phase == "prompt":
            _note_prompt(order, typed=True, reason=None)
            return None
        (d / CLEARED).write_text(
            json.dumps({"session_id": order.session_id, "at": dt.datetime.now(dt.UTC).isoformat()}),
            encoding="utf-8",
        )
        if order.conn is not None:
            _reply(order.conn, {"typed": True})
            order.conn = None
        # From the clear's Enter on, a line the person submits is written to
        # the next conversation: it is theirs, and is not prompted over.
        order.since = time.time()
        order.phase = "successor"
        order.deadline = now + _SUCCESSOR_WAIT_S
        return order
    if line.last_submit is not None and line.last_submit >= order.since:
        idle.end()
        if order.phase == "prompt":
            _note_prompt(order, typed=False, reason="the person wrote to the successor first")
        elif order.conn is not None:
            _reply(
                order.conn,
                {
                    "typed": False,
                    "reason": "/clear was not typed: the person submitted a line after the "
                    "reset was ordered, so the conversation it names may be gone",
                },
            )
        return None
    if not order.asked:
        idle.begin()
        order.asked = True
    if line.empty and idle.status == "idle":
        os.write(master, text.encode())
        order.enter_at = now + _ENTER_AFTER_S
        return order
    if now >= order.deadline:
        idle.end()
        if not line.empty:
            why = "the person was typing"
        else:
            why = f"the session was not idle (the host listed it as {idle.status or 'unknown'})"
        if order.phase == "prompt":
            _note_prompt(order, typed=False, reason=why)
        elif order.conn is not None:
            _reply(order.conn, {"typed": False, "reason": f"/clear was not typed: {why}"})
        return None
    return order


def _await_successor(order: _Order, d: Path, now: float) -> _Order | None:
    """The new conversation's ``SessionStart`` hook writes what the server
    answered (``session_hook._tell_relay``). Only an accepted successor of
    this order's clear is prompted; a refusal, or nothing within
    :data:`_SUCCESSOR_WAIT_S`, ends the order: the relay records that
    failure, and there is no successor to prompt."""
    try:
        outcome = json.loads((d / SUCCESSION).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        outcome = None
    if isinstance(outcome, dict) and outcome.get("previous") == order.session_id:
        if not outcome.get("session_id"):
            return None
        order.phase = "prompt"
        order.asked = False
        order.successor_ref = str(outcome.get("host_ref") or "")
        order.deadline = now + order.wait_s
        return order
    return order if now < order.deadline else None


def _note_prompt(order: _Order, *, typed: bool, reason: str | None) -> None:
    """Record in the reset shadow whether the successor was prompted, and
    why not. A prompt not typed is not retried: the successor waits for its
    person, which the sessions page shows."""
    if not order.successor_ref:
        return
    try:
        from mycelium_cli import reset_shadow

        reset_shadow.note_successor_prompt(
            {"session_id": order.successor_ref, "cwd": os.getcwd()}, typed=typed, reason=reason
        )
    except Exception as exc:  # the shadow never costs the person their terminal
        sys.stderr.write(f"mycelium claude: reset shadow: {type(exc).__name__}: {exc}\r\n")


def order_clear(
    launcher_dir: str, session_id: str, *, wait_s: float, since: float | None = None
) -> dict[str, Any]:
    """Ask the launcher at ``launcher_dir`` to type ``/clear`` for
    ``session_id`` within ``wait_s``. ``since`` is when the caller read that
    ``session_id`` is the conversation the process is in (wall clock; now
    when omitted): a line the person submits from then on voids the order.
    Its answer: ``{"typed": True}`` or ``{"typed": False, "reason": ...}``."""
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(wait_s + 5)
    try:
        s.connect(str(Path(launcher_dir) / SOCKET))
        order = {"clear": session_id, "wait_s": wait_s, "since": since}
        s.sendall(json.dumps(order).encode() + b"\n")
        buf = b""
        while b"\n" not in buf:
            chunk = s.recv(4096)
            if not chunk:
                break
            buf += chunk
    except OSError as exc:
        return {"typed": False, "reason": f"the launcher could not be reached: {exc}"}
    finally:
        s.close()
    try:
        answer = json.loads(buf.split(b"\n", 1)[0])
    except ValueError:
        return {"typed": False, "reason": "the launcher gave no answer"}
    return answer if isinstance(answer, dict) else {"typed": False, "reason": "unreadable answer"}


if __name__ == "__main__":
    sys.exit(main())
