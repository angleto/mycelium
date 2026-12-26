"""The person's session belongs to the shell it was unlocked in
(docs/adr/0084).

Driven through a real pty with an interactive ``sh``: what the person types
(plain, piped) is the shell's child and gets the session; a command one
process further down (``sh -c``, a harness's child) and one in a new session
do not. Then the refresh: a refresh token is single-use and the server
revokes the family when one comes twice, so two commands that refresh
together must refresh once.
"""

from __future__ import annotations

import base64
import contextlib
import datetime as dt
import json
import os
import re
import select
import shutil
import sys
import threading
import time
from collections.abc import Iterator
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from mycelium_cli import terminal
from mycelium_core.i18n import MessageCode

pytestmark = pytest.mark.skipif(
    not hasattr(os, "getsid") or shutil.which("sh") is None, reason="POSIX shells only"
)


def _jwt(exp: dt.datetime) -> str:
    def part(d: dict[str, object]) -> str:
        return base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")

    return f"{part({'alg': 'HS256'})}.{part({'exp': int(exp.timestamp())})}.sig"


def _later(**kw: float) -> dt.datetime:
    return dt.datetime.now(dt.UTC) + dt.timedelta(**kw)


_PROBE = """
import sys
from mycelium_cli import terminal as t
if sys.argv[1] == "save":
    t.save("p", t.Unlocked(token=sys.argv[2], refresh_token="r", deadline=sys.argv[3],
                           base_url="http://x", workspace_id="w", email="e"))
else:
    print(f"RESULT {sys.argv[2]} {t.current('p') is not None}", flush=True)
"""


def _in_a_terminal(lines: list[str], env: dict[str, str]) -> dict[str, bool]:
    import pty

    pid, fd = pty.fork()
    if pid == 0:  # the child: an interactive shell, as in a terminal pane
        os.environ.clear()
        os.environ.update(env)
        sh = shutil.which("sh") or "/bin/sh"
        os.execv(sh, [sh, "-i"])  # noqa: S606 -- the interactive shell is the subject
    out = b""
    try:
        for line in [*lines, "exit"]:
            os.write(fd, (line + "\n").encode())
            deadline = time.monotonic() + 10
            # Wait for each command to finish before typing the next one.
            while time.monotonic() < deadline:
                ready, _, _ = select.select([fd], [], [], 0.2)
                if not ready:
                    if line == "exit" or out.count(b"RESULT") >= sum(
                        "check" in x for x in lines[: lines.index(line) + 1]
                    ):
                        break
                    continue
                try:
                    chunk = os.read(fd, 65536)
                except OSError:
                    break
                if not chunk:
                    break
                out += chunk
    finally:
        with contextlib.suppress(ChildProcessError):
            os.waitpid(pid, 0)
    # A line can start with the prompt the shell printed before it.
    found = re.findall(r"RESULT (\w+) (True|False)", out.decode(errors="replace"))
    return {tag: value == "True" for tag, value in found}


def test_only_what_the_person_types_in_the_unlocked_shell_is_the_person(
    tmp_path: Path,
) -> None:
    script = tmp_path / "probe.py"
    script.write_text(_PROBE)
    py, probe = sys.executable, str(script)
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "MYCELIUM_CONFIG_DIR": str(tmp_path / "cfg"),
        "PS1": "$ ",
        "HOME": str(tmp_path),
    }
    run = f"{py} {probe}"
    results = _in_a_terminal(
        [
            f"{run} save {_jwt(_later(hours=1))} {_later(hours=12).isoformat()}",
            f"{run} check typed",
            f"{run} check piped | cat",
            f"sh -c '{run} check via_sh'",
            # A harness started from the shell, running a command as its child.
            f'{py} -c "import subprocess; subprocess.run([{py!r}, {probe!r}, {"check"!r}, '
            f'{"harness"!r}])"',
            f'{py} -c "import subprocess; subprocess.run([{py!r}, {probe!r}, {"check"!r}, '
            f'{"new_session"!r}], start_new_session=True)"',
        ],
        env,
    )
    assert results == {
        "typed": True,
        "piped": True,
        "via_sh": False,
        "harness": False,
        "new_session": False,
    }


def test_without_a_terminal_there_is_no_person() -> None:
    # pytest itself, under an agent or CI, has no controlling terminal.
    assert terminal.shell() is None or os.isatty(0)


class _SingleUseRefresh(BaseHTTPRequestHandler):
    valid: set[str]
    calls: list[str]

    def do_POST(self) -> None:
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        presented = body["refresh_token"]
        self.calls.append(presented)
        time.sleep(0.3)  # widen the window two unlocked commands would race in
        if presented not in self.valid:
            self.send_response(401)
            self.end_headers()
            return
        self.valid.discard(presented)
        fresh = f"r{len(self.calls)}"
        self.valid.add(fresh)
        payload = json.dumps({"token": _jwt(_later(hours=1)), "refresh_token": fresh}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, format: str, *args: object) -> None:
        pass


def test_two_commands_refreshing_together_refresh_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MYCELIUM_CONFIG_DIR", str(tmp_path))
    _SingleUseRefresh.valid = {"r0"}
    _SingleUseRefresh.calls = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), _SingleUseRefresh)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        stale = terminal.Unlocked(
            token=_jwt(_later(seconds=5)),  # inside the refresh margin
            refresh_token="r0",
            deadline=_later(hours=12).isoformat(),
            base_url=f"http://127.0.0.1:{server.server_port}",
            workspace_id="w",
            email="e",
        )
        path = terminal.directory() / "p.1.2.json"
        terminal._write(path, stale)
        got: list[str | None] = []
        # Each command read the file on its own: two copies, as two processes.
        copies = [replace(stale), replace(stale)]
        threads = [
            threading.Thread(target=lambda u=u: got.append(terminal.access(path, u)))
            for u in copies
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    finally:
        server.shutdown()
        server.server_close()
    assert _SingleUseRefresh.calls == ["r0"]
    assert got[0] is not None and got[0] == got[1]
    kept = json.loads(path.read_text())
    assert kept["refresh_token"] == "r1"
    assert kept["token"] == got[0]


class _OneSession(BaseHTTPRequestHandler):
    """The server's half of one session: one access token is good, one refresh token gives the
    next pair, and every other request is refused with ``refusal``, a renewal with ``ended``."""

    good: str
    pairs: dict[str, tuple[str, str]]
    refusal: str
    ended: tuple[int, dict[str, object]] = (401, {"code": MessageCode.AUTH_TOKEN_INVALID})
    asked: list[tuple[str, str, str]]

    def _serve(self) -> None:
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
        bearer = self.headers.get("Authorization", "").removeprefix("Bearer ")
        cls = type(self)
        if self.path == "/auth/refresh":
            pair = cls.pairs.pop(json.loads(body)["refresh_token"], None)
            if pair is not None:
                cls.good = pair[0]
            status, answer = (
                cls.ended if pair is None else (200, {"token": pair[0], "refresh_token": pair[1]})
            )
        else:
            cls.asked.append((self.command, bearer, body))
            status = 200 if bearer == cls.good else 401
            answer = {} if status == 200 else {"detail": {"code": cls.refusal, "message": "no"}}
        payload = json.dumps(answer).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    do_GET = do_POST = _serve

    def log_message(self, format: str, *args: object) -> None:
        pass


@contextlib.contextmanager
def _a_shell_unlocked_with(
    token: str, monkeypatch: pytest.MonkeyPatch, home: Path
) -> Iterator[Path]:
    from mycelium_cli.cmds import _common
    from mycelium_cli.config import Profile
    from mycelium_cli.credentials import Credential

    monkeypatch.setenv("MYCELIUM_CONFIG_DIR", str(home))
    monkeypatch.setattr(terminal, "shell", lambda: (1, 2))
    server = ThreadingHTTPServer(("127.0.0.1", 0), _OneSession)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_port}"
    agent = ("p", Profile(base_url=url), Credential(token="AGENT", workspace_id="w"))
    monkeypatch.setattr(_common, "active_profile", lambda: agent)
    path = terminal.directory() / "p.1.2.json"
    deadline = _later(hours=12).isoformat()
    terminal._write(path, terminal.Unlocked(token, "r0", deadline, url, "w", "e"))
    try:
        yield path
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize(
    "refusal",
    [
        MessageCode.AUTH_TOKEN_INVALID,
        MessageCode.AUTH_TOKEN_REVOKED,
        MessageCode.AUTH_TOKEN_NO_SUB,
    ],
)
def test_a_refused_token_is_renewed_and_the_command_sent_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, refusal: str
) -> None:
    """A token the server no longer takes, with most of its hour left. Seen failing before the
    renewal on a refusal: every command answered 401 until the token expired."""
    from mycelium_cli.cmds import _common

    old, new = _jwt(_later(minutes=30)), _jwt(_later(minutes=60))
    _OneSession.good, _OneSession.pairs = "none", {"r0": (new, "r1")}
    _OneSession.refusal, _OneSession.asked = refusal, []
    with _a_shell_unlocked_with(old, monkeypatch, tmp_path) as path, _common.client() as c:
        c.step_key = "k"
        assert c.post("/tasks", json={"title": "x"}).status_code == 200
        c.step_key = None
        assert c.get("/tasks").status_code == 200
        kept = json.loads(path.read_text())
    body = json.dumps({"title": "x"}, separators=(",", ":"))
    assert _OneSession.asked == [("POST", old, body), ("POST", new, body), ("GET", new, "")]
    assert (kept["token"], kept["refresh_token"]) == (new, "r1")


def test_a_session_ended_elsewhere_says_to_unlock_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After a password reset. The command does not go on as the agent, and the next one does."""
    from mycelium_cli.cmds import _common
    from mycelium_cli.http import AuthRequired

    old = _jwt(_later(minutes=30))
    _OneSession.good, _OneSession.pairs = "AGENT", {}
    _OneSession.refusal, _OneSession.asked = MessageCode.AUTH_TOKEN_REVOKED, []
    with _a_shell_unlocked_with(old, monkeypatch, tmp_path) as path:
        with _common.client() as c, pytest.raises(AuthRequired) as refused:
            c.post("/tasks", json={})
        assert refused.value.hint == "Run: mycelium auth unlock"
        assert [bearer for _, bearer, _ in _OneSession.asked] == [old]
        assert not path.exists()
        with _common.client() as c:
            assert c.get("/tasks").status_code == 200
    assert _OneSession.asked[-1][:2] == ("GET", "AGENT")


@pytest.mark.parametrize(
    "answer",
    [(502, {}), (429, {"code": MessageCode.AUTH_RATE_LIMITED}), (401, {}), (403, {})],
    ids=["restarting", "busy", "a proxy's 401", "a proxy's 403"],
)
def test_only_the_server_ends_the_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answer: tuple[int, dict[str, object]]
) -> None:
    """Seen failing on f9d274a0: any answer but 200 to the renewal forgot the session, and the
    commands typed after it acted with the agent token."""
    from mycelium_cli.cmds import _common

    old, new = _jwt(_later(minutes=30)), _jwt(_later(minutes=60))
    _OneSession.good, _OneSession.pairs = "none", {}
    _OneSession.refusal, _OneSession.asked = MessageCode.AUTH_TOKEN_INVALID, []
    monkeypatch.setattr(_OneSession, "ended", answer)
    with _a_shell_unlocked_with(old, monkeypatch, tmp_path):
        with _common.client() as c:
            assert c.get("/tasks").status_code == 401
        _OneSession.pairs = {"r0": (new, "r1")}
        with _common.client() as c:
            assert c.get("/tasks").status_code == 200
    assert [bearer for _, bearer, _ in _OneSession.asked] == [old, old, new]


def test_a_refusal_of_what_was_typed_is_not_sent_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A wrong password answers 401 too: sent twice it would count as two attempts."""
    from mycelium_cli.cmds import _common

    old = _jwt(_later(minutes=30))
    _OneSession.good, _OneSession.pairs = "none", {"r0": (_jwt(_later(minutes=60)), "r1")}
    _OneSession.refusal, _OneSession.asked = MessageCode.AUTH_INVALID_CREDENTIALS, []
    with _a_shell_unlocked_with(old, monkeypatch, tmp_path), _common.person_client() as c:
        assert c.post("/auth/mfa/disable", json={}).status_code == 401
    assert len(_OneSession.asked) == 1
    assert "r0" in _OneSession.pairs


def test_a_session_past_its_deadline_is_forgotten(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MYCELIUM_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(terminal, "shell", lambda: (1, 2))
    path = terminal.directory() / "p.1.2.json"
    terminal._write(
        path,
        terminal.Unlocked(
            token=_jwt(_later(hours=1)),
            refresh_token="r",
            deadline=_later(seconds=-1).isoformat(),
            base_url="http://x",
            workspace_id="w",
            email="e",
        ),
    )
    assert terminal.current("p") is None
    assert not path.exists()


def _unlocked_here(monkeypatch: pytest.MonkeyPatch, unlocked: bool) -> None:
    from mycelium_cli.cmds import _common
    from mycelium_cli.config import Profile
    from mycelium_cli.credentials import Credential

    monkeypatch.setattr(
        _common,
        "active_profile",
        lambda: ("p", Profile(base_url="http://x"), Credential(token="AGENT", workspace_id="w")),
    )
    u = terminal.Unlocked(
        token="PERSON",
        refresh_token="r",
        deadline=_later(hours=1).isoformat(),
        base_url="http://x",
        workspace_id="w",
        email="e",
    )
    monkeypatch.setattr(terminal, "current", lambda _p: (Path("unused"), u) if unlocked else None)
    monkeypatch.setattr(terminal, "access", lambda _path, found: found.token)


@pytest.mark.parametrize(("unlocked", "bearer"), [(True, "PERSON"), (False, "AGENT")])
def test_every_command_acts_as_whoever_this_shell_is(
    monkeypatch: pytest.MonkeyPatch, unlocked: bool, bearer: str
) -> None:
    from mycelium_cli.cmds import _common

    _unlocked_here(monkeypatch, unlocked)
    with _common.client() as c:
        assert c.headers["Authorization"] == f"Bearer {bearer}"
        assert c.headers["X-Workspace-Id"] == "w"


def test_an_unlocked_shell_is_not_asked_for_the_password(monkeypatch: pytest.MonkeyPatch) -> None:
    import typer

    from mycelium_cli.cmds import _common

    _unlocked_here(monkeypatch, True)

    def no_prompt(*_a: object, **_k: object) -> str:
        raise AssertionError("an unlocked shell asked for the password")

    monkeypatch.setattr(typer, "prompt", no_prompt)
    with _common.person_client() as c:
        assert c.headers["Authorization"] == "Bearer PERSON"
