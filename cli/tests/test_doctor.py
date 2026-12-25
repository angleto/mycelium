"""``mycelium doctor``: each check tells a broken state from a healthy one,
says what to do about it, and does not pass when it could not look.

The server's side is a transport that answers what the routes answer; one
test runs the checks against the real API, so the shapes assumed here are
the ones it serves. The hosts are the real adapters over a settings file and
a ``claude`` executable the test owns, and a relay is known by a real lock.

Seen failing, 23 December 2026: on 062028bc ``install-hooks --apply`` left a
hook whose executable was gone as it was and said the hooks were already
there; ``auth status`` said "reachable: yes", exit 0, of a revoked token, and
ended in a ``ConnectError`` traceback when no server answered. Seventeen
faults put one at a time in the code these tests read (each condition of
``doctor.py``, the relay's lock, the repair of a hook) were each caught.

An independent check found on 24 December 2026 what those let through. Its
tests are here under names of their own: the ones that say "Seen failing on
05d75ab6" are its findings and were run on that commit; the others passed
there, and each was seen failing on a fault planted in the code. A second
check, of b1a072a4 on the same day, found what the corrections left: "Seen
failing on b1a072a4" are its findings and their siblings, run on that commit.
"""

from __future__ import annotations

import datetime as dt
import fcntl
import json
import os
import shlex
import stat
import subprocess
import threading
import time
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest
from cli.tests.reset_server import LiveServer
from typer.testing import CliRunner

from agent_harness_adapters import discovery
from agent_harness_adapters.adapter import AgentHostAdapter
from mycelium_cli import agent_host, session_hook, session_relay
from mycelium_cli import http as cli_http
from mycelium_cli.cmds import doctor
from mycelium_cli.cmds import session as session_cmd
from mycelium_cli.cmds.doctor import Check, Status
from mycelium_cli.credentials import Credential
from mycelium_cli.main import app

runner = CliRunner()
NOW = dt.datetime(2026, 12, 23, 12, 0, tzinfo=dt.UTC)
CRED = Credential(token="mycelium_at_the-secret", email="p@example.org")

Answer = Callable[[httpx.Request], httpx.Response]


def _executable(path: Path, body: str = "exit 0") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


@pytest.fixture(autouse=True)
def machine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A machine of its own: a home, a state directory, and a PATH holding
    Claude Code and this CLI's hook, and nothing else."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("MYCELIUM_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("MYCELIUM_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("PATH", str(tmp_path / "bin"))
    monkeypatch.setenv("COLUMNS", "200")
    _executable(tmp_path / "bin" / "mycelium-hook")
    _registry(tmp_path)
    return tmp_path


def _registry(home: Path, *rows: dict[str, Any]) -> None:
    listing = home / "registry.json"
    listing.write_text(json.dumps(rows), encoding="utf-8")
    _executable(home / "bin" / "claude", f'while read -r l; do echo "$l"; done < {listing}')
    listing.write_text(json.dumps(rows) + "\n", encoding="utf-8")


def _client(answer: Answer) -> httpx.Client:
    return httpx.Client(base_url="https://hub.test/api", transport=httpx.MockTransport(answer))


def _json(body: Any, status: int = 200) -> Answer:
    return lambda _r: httpx.Response(status, json=body)


def _as(answer: Answer, status: int) -> Answer:
    return lambda r: httpx.Response(status, content=answer(r).content)


def _down(_r: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("connection refused")


def _page(_r: httpx.Request) -> httpx.Response:
    return httpx.Response(200, html="<!doctype html><title>Mycelium</title>")


def _said(check: Check, status: Status, *words: str) -> None:
    assert check.status is status, check
    for w in words:
        assert w in f"{check.message} {check.fix}", check
    # What does not pass says what to do.
    assert check.status is Status.PASS or check.fix


# ---------------------------------------------------------------------------
# The server, the credential, the versions
# ---------------------------------------------------------------------------


def test_a_server_that_is_ready_passes_and_every_other_answer_fails() -> None:
    _said(doctor.check_server(_client(_json({"status": "ready"}))), Status.PASS, "hub.test")
    _said(
        doctor.check_server(
            _client(_json({"status": "not-ready", "dependency": "database"}, status=503))
        ),
        Status.FAIL,
        "503",
        "database",
    )
    _said(doctor.check_server(_client(_down)), Status.FAIL, "ConnectError", "base_url")
    # The web app answers its page at an address that is not the API's.
    _said(doctor.check_server(_client(_page)), Status.FAIL, "/api")
    _said(doctor.check_server(_client(_json({"status": "ok"}))), Status.FAIL, "/api")


def _self(expires_at: str | None = None) -> Answer:
    return _json(
        {
            "workspace": {"id": "w", "name": "Personal", "role": "member"},
            "identity": {},
            "token": {"prefix": "mycelium_at_x", "expires_at": expires_at},
        }
    )


def test_the_credential_is_the_servers_answer_never_the_file_alone() -> None:
    _said(
        doctor.check_credential(_client(_self()), CRED, NOW),
        Status.PASS,
        "p@example.org",
        "Personal",
        "member",
    )
    refused = _json({"code": "auth.token_invalid", "detail": "revoked"}, status=401)
    _said(doctor.check_credential(_client(refused), CRED, NOW), Status.FAIL, "auth login")
    outside = _json({"code": "org.not_a_member", "detail": "not a member"}, status=403)
    _said(
        doctor.check_credential(_client(outside), CRED, NOW),
        Status.FAIL,
        "not a member",
        "pick a workspace",
    )
    unnamed = _json({"detail": [{"loc": ["header", "x-workspace-id"], "msg": "Field required"}]})
    _said(doctor.check_credential(_client(_as(unnamed, 422)), CRED, NOW), Status.FAIL, "auth login")


@pytest.mark.parametrize("status", [404, 429, 500, 502, 503])
def test_a_server_that_errs_says_nothing_of_the_credential(status: int) -> None:
    """Seen failing on 05d75ab6: it failed the credential and said to log in
    again and pick a workspace."""
    check = doctor.check_credential(_client(_json({"detail": "x"}, status)), CRED, NOW)
    _said(check, Status.WARN, "not checked", str(status))
    assert "auth login" not in str(check.fix)


def test_an_answer_that_names_no_workspace_does_not_pass() -> None:
    """Seen failing on 05d75ab6: "works in workspace None as None"."""
    for body in ({"status": "ready"}, {"workspace": None}, {"workspace": "w"}):
        _said(doctor.check_credential(_client(_json(body)), CRED, NOW), Status.WARN, "not checked")


def test_a_token_about_to_end_is_said_before_it_does() -> None:
    soon = (NOW + dt.timedelta(days=2)).isoformat()
    later = (NOW + dt.timedelta(days=60)).isoformat()
    _said(doctor.check_credential(_client(_self(soon)), CRED, NOW), Status.WARN, "2026-12-25")
    _said(doctor.check_credential(_client(_self(later)), CRED, NOW), Status.PASS)


def test_what_a_silent_server_leaves_unknown_does_not_pass() -> None:
    _said(doctor.check_credential(_client(_down), CRED, NOW), Status.WARN, "not checked")
    _said(doctor.check_version(_client(_down), "2.6.16"), Status.WARN, "not checked")

    def slow(_r: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow")

    _said(doctor.check_credential(_client(slow), CRED, NOW), Status.WARN, "not checked")


def test_a_server_that_does_not_answer_is_told_by_the_kind_of_the_failure() -> None:
    """The names tell a refused connection from a name that does not resolve;
    the text is not printed, because it can quote the request."""

    def refused(_r: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("to 10.0.0.1") from ConnectionRefusedError(111, "refused")

    check = doctor.check_server(_client(refused))
    _said(check, Status.FAIL, "ConnectError, ConnectionRefusedError", "base_url")
    assert "10.0.0.1" not in check.message


@pytest.mark.parametrize(
    ("status", "step"), [(301, "base_url"), (401, "base_url"), (404, "base_url"), (429, "wait")]
)
def test_the_fix_of_a_server_that_refuses_fits_the_answer(status: int, step: str) -> None:
    """Seen failing on 05d75ab6, the first three: a wrong address was to be
    waited out, and a proxy that wants a login was Mycelium's."""
    _said(doctor.check_server(_client(_json({}, status))), Status.FAIL, str(status), step)


@pytest.mark.parametrize(
    ("cli", "server", "status", "word"),
    [
        ("2.6.16", "2.6.16", Status.PASS, "2.6.16"),
        ("2.6.5", "2.6.16", Status.WARN, "older"),
        ("2.6.9", "2.6.10", Status.WARN, "older"),  # as numbers, not as text
        ("2.6.16.dev3+gabc", "2.6.16", Status.WARN, "older"),
        ("2.6.17", "2.6.16", Status.WARN, "newer"),
        ("2.10.0", "2.9.4", Status.WARN, "newer"),
        ("0.0.0+dev", "2.6.16", Status.WARN, "development"),
        ("2.6.16", "dev", Status.WARN, "development"),
    ],
)
def test_the_versions_are_compared_as_releases(
    cli: str, server: str, status: Status, word: str
) -> None:
    check = doctor.check_version(_client(_json({"version": server})), cli)
    _said(check, status, word)


# ---------------------------------------------------------------------------
# The hooks
# ---------------------------------------------------------------------------


def _claude() -> AgentHostAdapter:
    return discovery.get_host("claude_code")


def _hooks() -> Check:
    return doctor.check_hooks(_claude(), session_cmd.hook_command())


def _install(*args: str) -> str:
    r = runner.invoke(app, ["session", "install-hooks", "--apply", *args])
    assert r.exit_code == 0, r.output
    return r.output


def _settings(home: Path) -> Path:
    return home / ".claude" / "settings.json"


def test_the_hooks_pass_only_after_what_the_fix_says(machine: Path) -> None:
    _said(_hooks(), Status.WARN, "none in", "install-hooks --apply")
    _install()
    _said(_hooks(), Status.PASS, "current")
    # An event a newer release reads, missing from what an older one wrote.
    doc = json.loads(_settings(machine).read_text(encoding="utf-8"))
    del doc["hooks"]["PreCompact"]
    _settings(machine).write_text(json.dumps(doc), encoding="utf-8")
    before = _settings(machine).read_bytes()
    _said(_hooks(), Status.WARN, "PreCompact", "install-hooks --apply")
    assert _settings(machine).read_bytes() == before  # asked on a copy
    _install()
    _said(_hooks(), Status.PASS)


def test_a_hook_whose_executable_is_gone_fails_and_the_fix_repairs_it(machine: Path) -> None:
    old = _executable(machine / "old" / "bin" / "mycelium-hook")
    settings: dict[str, Any] = {}
    session_cmd.merge_hooks(settings, str(old), relay=True)
    theirs = {"hooks": [{"type": "command", "command": "/gone/other-tool"}]}
    settings["hooks"]["Stop"].append(theirs)
    _settings(machine).parent.mkdir()
    _settings(machine).write_text(json.dumps(settings), encoding="utf-8")
    # Another installation that works is the person's choice: said, not moved.
    _said(_hooks(), Status.WARN, "another installation")
    assert "nothing changed" in _install()

    old.unlink()
    _said(_hooks(), Status.FAIL, str(old), "install-hooks --apply")
    _install()
    _said(_hooks(), Status.PASS)
    doc = json.loads(_settings(machine).read_text(encoding="utf-8"))
    current = str(machine / "bin" / "mycelium-hook")
    assert doc["hooks"]["SessionStart"][0]["hooks"][0]["command"] == f"{current} --with-relay"
    assert {h["command"] for h in session_cmd.our_hooks(doc["hooks"]["Stop"])} == {
        current,
        f"{current} --boundary",
    }
    assert theirs in doc["hooks"]["Stop"]


def _write(home: Path, command: str, **top: Any) -> None:
    """Every entry of ours running ``command`` as the person wrote it."""
    block = session_cmd.wanted_hooks(_claude(), "@@")
    text = json.dumps({"hooks": block} | top).replace('"@@', json.dumps(command)[:-1])
    _settings(home).parent.mkdir(exist_ok=True)
    _settings(home).write_text(text, encoding="utf-8")


def _read(home: Path) -> dict[str, Any]:
    document = json.loads(_settings(home).read_text(encoding="utf-8"))
    assert isinstance(document, dict)
    return document


def _add_to_stop(home: Path, command: str) -> dict[str, Any]:
    """One more entry on ``Stop``, as the person wrote it."""
    theirs = {"hooks": [{"type": "command", "command": command}]}
    document = _read(home)
    document["hooks"]["Stop"].append(theirs)
    _settings(home).write_text(json.dumps(document), encoding="utf-8")
    return theirs


def _commands(home: Path) -> list[str]:
    events = _read(home)["hooks"].values()
    return [h["command"] for entries in events for h in session_cmd.our_hooks(entries)]


@pytest.mark.parametrize("directory", ["my apps", "it's", 'a "b"', "$HOME", "back\\slash", "a;b"])
def test_the_hooks_run_and_stay_as_they_are_wherever_the_cli_is(
    directory: str, machine: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Seen failing on 05d75ab6: a path with a space was written without
    quotes, and each apply put the path once more inside itself."""
    hook = _executable(machine / directory / "mycelium-hook", 'echo "ran $*"')
    _executable(machine / directory / "claude")
    monkeypatch.setenv("PATH", str(hook.parent))
    _install("--relay")
    first = _settings(machine).read_bytes()
    for command in _commands(machine):
        r = subprocess.run(["/bin/sh", "-c", command], capture_output=True, text=True, check=False)  # noqa: S603  # what this test installed
        assert r.stdout == f"ran {' '.join(shlex.split(command)[1:])}\n"
    _said(_hooks(), Status.PASS)
    for _ in range(2):
        assert "nothing changed" in _install()
        assert _settings(machine).read_bytes() == first
    assert len(list(_settings(machine).parent.glob("settings.json.bak-*"))) == 0


def test_the_path_written_does_not_depend_on_where_install_hooks_runs(
    machine: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PATH may name a directory relative to this one, which is not the
    session's. Seen failing on 05d75ab6."""
    monkeypatch.chdir(machine)
    monkeypatch.setenv("PATH", "bin")
    _install()
    assert shlex.split(_commands(machine)[0]) == [str(machine / "bin" / "mycelium-hook")]


def test_a_path_an_earlier_release_wrote_without_quotes_is_repaired(
    machine: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Seen failing on 05d75ab6."""
    hook = _executable(machine / "my apps" / "mycelium-hook")
    monkeypatch.setenv("PATH", str(hook.parent))
    _write(machine, str(hook))
    _said(_hooks(), Status.FAIL, "no shell finds", "install-hooks --apply")
    _install()
    _said(_hooks(), Status.PASS)
    assert {tuple(shlex.split(c)) for c in _commands(machine)} == {
        (str(hook),),
        (str(hook), "--boundary"),
    }


@pytest.mark.parametrize("written", [r"/old\ dir/mycelium-hook", '"$HOME"/old/mycelium-hook'])
def test_a_deleted_executable_is_repaired_however_it_is_quoted(written: str, machine: Path) -> None:
    """Seen failing on 05d75ab6: every apply said it wrote the hook, left the
    command as it was and one more copy of the file."""
    _write(machine, written)
    _said(_hooks(), Status.FAIL, "old", "install-hooks --apply")
    _install()
    _said(_hooks(), Status.PASS)
    assert "nothing changed" in _install()


@pytest.mark.parametrize(
    "command",
    [
        "/gone/mycelium-hook.sh",
        "sh -c '/gone/mycelium-hook --boundary; true'",
        "'/gone/mycelium-hook",
        "DEBUG=1 /gone/mycelium-hook",
    ],
)
def test_a_hook_whose_form_is_not_read_is_left_alone_and_does_not_pass(
    command: str, machine: Path
) -> None:
    """Seen failing on 05d75ab6: "current"."""
    _install()
    theirs = _add_to_stop(machine, command)
    before = _settings(machine).read_bytes()
    _said(_hooks(), Status.WARN, "not checked on Stop", "take it out")
    said = _install()
    assert "nothing changed" in said
    assert "Left as they are: hooks on Stop" in said
    assert _settings(machine).read_bytes() == before
    assert theirs in _read(machine)["hooks"]["Stop"]


@pytest.mark.parametrize(
    "command",
    [
        "sh -c 'mycelium-hook --boundary'",
        "mycelium-hook --boundary; true",
        "mycelium-hook --boundary>/dev/null",
    ],
)
def test_no_second_boundary_hook_is_added_beside_a_persons_own(command: str, machine: Path) -> None:
    """A flag that touches a quote or an operator is no word between spaces.
    Seen failing on b1a072a4: the boundary hook was added again."""
    settings: dict[str, Any] = {}
    session_cmd.merge_hooks(settings, str(machine / "bin" / "mycelium-hook"))
    stop = settings["hooks"]["Stop"]
    [ours] = [h for h in session_cmd.our_hooks(stop) if "--boundary" in h["command"]]
    ours["command"] = command
    _settings(machine).parent.mkdir()
    _settings(machine).write_text(json.dumps(settings), encoding="utf-8")
    said = " ".join(_install().split())
    assert "not added a second time" in said
    assert len([c for c in _commands(machine) if "--boundary" in c]) == 1


def test_nothing_is_added_on_an_event_whose_hook_does_not_say_what_it_runs(machine: Path) -> None:
    """The script may run both of ours. Seen failing on b1a072a4: the boundary
    hook was added beside it."""
    settings = {"hooks": {"Stop": [{"hooks": [{"command": "~/bin/my-mycelium-hook.sh"}]}]}}
    session_cmd.merge_hooks(settings, str(machine / "bin" / "mycelium-hook"))
    assert len(settings["hooks"]["Stop"]) == 1
    assert "UserPromptSubmit" in settings["hooks"]


def test_no_second_hook_is_added_beside_one_run_without_a_shell(machine: Path) -> None:
    """A host runs an entry with ``args`` without a shell, and what names us
    may be there. Seen failing on b1a072a4: a second hook was added, and
    doctor passed."""
    theirs = {"type": "command", "command": "sh", "args": ["-c", "mycelium-hook"]}
    settings = {"hooks": {"SessionStart": [{"hooks": [theirs]}]}}
    session_cmd.merge_hooks(settings, str(machine / "bin" / "mycelium-hook"))
    assert settings["hooks"]["SessionStart"] == [{"hooks": [theirs]}]
    _settings(machine).parent.mkdir()
    _settings(machine).write_text(json.dumps(settings), encoding="utf-8")
    _said(_hooks(), Status.WARN, "not checked on SessionStart")


def test_turning_the_relay_on_and_off_keeps_the_other_options(machine: Path) -> None:
    executable = str(machine / "bin" / "mycelium-hook")
    entry = {"type": "command", "command": f"{executable} --host claude_code"}
    settings = {"hooks": {"SessionStart": [{"hooks": [entry]}]}}
    session_cmd.merge_hooks(settings, executable, relay=True)
    assert entry["command"] == f"{executable} --host claude_code --with-relay"
    session_cmd.merge_hooks(settings, executable, relay=False)
    assert entry["command"] == f"{executable} --host claude_code"


def test_a_deleted_executable_is_repaired_on_an_event_this_cli_does_not_install(
    machine: Path,
) -> None:
    executable = str(machine / "bin" / "mycelium-hook")
    entry = {"type": "command", "command": "/gone/mycelium-hook"}
    settings = {"hooks": {"AnEventNoLongerRead": [{"hooks": [entry]}]}}
    assert "AnEventNoLongerRead" in session_cmd.merge_hooks(settings, executable)
    assert entry["command"] == executable


def test_hooks_of_a_host_that_is_not_on_this_path_are_not_checked(machine: Path) -> None:
    """Seen failing on b1a072a4: "no agent host on this machine", passed, of
    hooks whose executable was gone."""
    _write(machine, "/gone/mycelium-hook")
    (machine / "bin" / "claude").unlink()
    checks = {c.name: c for c in doctor.examine()}
    assert "hooks" not in checks
    _said(checks["hooks: Claude Code"], Status.WARN, "not checked", "not on this PATH")


def test_no_hook_that_is_read_does_not_pass_either(machine: Path) -> None:
    """Seen failing on 05d75ab6: every entry is a wrapper of the person's.
    None is added beside it: the wrapper may run ours, and twice is worse."""
    _write(machine, "env DEBUG=1 /gone/mycelium-hook")
    before = _settings(machine).read_bytes()
    _said(_hooks(), Status.WARN, "not checked on SessionStart, ")
    said = _install()
    assert "nothing changed" in said
    assert "not added a second time" in " ".join(said.split())
    assert _settings(machine).read_bytes() == before


def test_a_persons_hook_that_names_the_file_as_an_argument_is_left_alone(machine: Path) -> None:
    """Seen failing on 05d75ab6: the file became our executable, which the
    next Stop would have written to."""
    _install()
    theirs = _add_to_stop(machine, "tee -a /tmp/nowhere/mycelium-hook")
    _install("--relay")
    assert theirs in _read(machine)["hooks"]["Stop"]


def test_what_is_not_ours_comes_out_of_an_install_as_it_went_in(machine: Path) -> None:
    """The file as Claude Code writes it, with ours taken out again. Seen
    failing on 05d75ab6: every letter with an accent was escaped."""
    theirs = {
        "env": {"GREETING": "perché “no”", "TAB": "a\tb"},
        "hooks": {
            "Stop": [{"matcher": "", "hooks": [{"type": "command", "command": "notify 'è ora'"}]}],
            "TheirOwnEvent": [{"hooks": [{"type": "http", "url": "https://x.test/a?b=c&d"}]}],
        },
        "statusLine": {"command": "~/bin/my line.sh \\ $HOME", "padding": 0.5},
        "permissions": {"deny": [], "allow": ["Bash(ls:*)"]},
    }
    text = json.dumps(theirs, indent=2, ensure_ascii=False) + "\n"
    _settings(machine).parent.mkdir()
    _settings(machine).write_text(text, encoding="utf-8")
    _install("--relay")
    document = _read(machine)
    for event, entries in list(document["hooks"].items()):
        kept = [e for e in entries if not list(session_cmd.our_hooks(e))]
        document["hooks"][event] = kept
        if not kept:
            del document["hooks"][event]
    assert document == theirs
    for line in text.splitlines():
        assert line.strip(" ,") in _settings(machine).read_text(encoding="utf-8")
    [backup] = _settings(machine).parent.glob("settings.json.bak-*")
    assert backup.read_text(encoding="utf-8") == text


def test_half_a_character_does_not_cost_the_settings_file(machine: Path) -> None:
    """JSON can escape half of a surrogate pair, which UTF-8 cannot hold: the
    file is then written with escapes, not left empty."""
    _settings(machine).parent.mkdir()
    _settings(machine).write_text('{"note": "\\ud83d"}', encoding="utf-8")
    _install()
    assert _read(machine)["note"] == "\ud83d"
    _said(_hooks(), Status.PASS)


def test_hooks_the_host_is_told_not_to_run_do_not_pass(machine: Path) -> None:
    """Seen failing on 05d75ab6: "current"."""
    _install()
    document = _read(machine)
    _settings(machine).write_text(json.dumps(document | {"disableAllHooks": True}))
    _said(_hooks(), Status.WARN, "disableAllHooks", "take")
    _settings(machine).write_text(json.dumps(document | {"disableAllHooks": False}))
    _said(_hooks(), Status.PASS)


def test_one_deleted_executable_among_good_ones_fails(machine: Path) -> None:
    _install()
    doc = _read(machine)
    doc["hooks"]["Stop"][0]["hooks"][0]["command"] = "/gone/mycelium-hook"
    _settings(machine).write_text(json.dumps(doc), encoding="utf-8")
    _said(_hooks(), Status.FAIL, "/gone/mycelium-hook")


def test_a_link_to_this_clis_hook_is_this_installation(machine: Path) -> None:
    link = machine / "elsewhere" / "mycelium-hook"
    link.parent.mkdir()
    link.symlink_to(machine / "bin" / "mycelium-hook")
    _write(machine, str(link))
    _said(_hooks(), Status.PASS)


def test_no_repair_towards_an_executable_that_is_not_there(
    machine: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings: dict[str, Any] = {}
    session_cmd.merge_hooks(settings, "/gone/mycelium-hook")
    before = json.dumps(settings)
    assert session_cmd.merge_hooks(settings, "/nowhere/mycelium-hook") == []
    assert json.dumps(settings) == before
    # Nor is the repair the advice: install-hooks could not do it. Seen
    # failing on 05d75ab6.
    _write(machine, "/gone/mycelium-hook")
    (machine / "bin" / "mycelium-hook").unlink()
    monkeypatch.setattr("sys.argv", [str(machine / "mycelium")])  # none beside the CLI either
    _said(_hooks(), Status.FAIL, "/gone/mycelium-hook", "reinstall mycelium-cli")


def test_files_that_cannot_be_opened_never_pass(machine: Path) -> None:
    _install("--relay")
    _settings(machine).chmod(0)
    _said(_hooks(), Status.FAIL, "Permission denied")
    _said(doctor.check_relay(_claude()), Status.WARN, "not checked")
    log = agent_host.log_path()
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text("x", encoding="utf-8")
    log.chmod(0)
    _said(doctor.check_log(dt.datetime.now(dt.UTC)), Status.WARN, "not checked")


@pytest.mark.parametrize("host", ["codex", "gemini_cli", "agy"])
def test_every_host_is_read_by_the_rule_that_installs_it(host: str, machine: Path) -> None:
    adapter = discovery.get_host(host)
    command = session_cmd.hook_command()
    _said(doctor.check_hooks(adapter, command), Status.WARN, "none in", f"--host {host}")
    _install("--host", host)
    _said(doctor.check_hooks(adapter, command), Status.PASS, "current")
    path = session_cmd.host_settings_path(adapter)
    path.write_text(
        path.read_text(encoding="utf-8").replace(command, "/gone/mycelium-hook"), encoding="utf-8"
    )
    _said(doctor.check_hooks(adapter, command), Status.FAIL, "/gone/mycelium-hook")
    _install("--host", host)
    _said(doctor.check_hooks(adapter, command), Status.PASS)


@pytest.mark.parametrize(
    "text", ["{not json", "[]", '{"hooks": []}', '{"hooks": {"Stop": null}}', '{"hooks": null}']
)
def test_a_settings_file_that_cannot_be_read_fails(text: str, machine: Path) -> None:
    """Seen failing on 05d75ab6 with ``"Stop": null``: install-hooks ended in
    a traceback."""
    _settings(machine).parent.mkdir()
    _settings(machine).write_text(text, encoding="utf-8")
    _said(_hooks(), Status.FAIL, "repair the file")
    r = runner.invoke(app, ["session", "install-hooks", "--apply"])
    assert isinstance(r.exception, cli_http.CLIError)
    assert "nothing was changed" in str(r.exception)
    assert _settings(machine).read_text(encoding="utf-8") == text


# ---------------------------------------------------------------------------
# The relay
# ---------------------------------------------------------------------------


def _row(ref: str, pid: int | None, name: str) -> dict[str, Any]:
    kind = "interactive" if pid else "background"
    row = {"cwd": f"/w/{name}", "kind": kind, "sessionId": ref, "name": name, "status": "idle"}
    return row | ({"pid": pid} if pid else {})


def _opened(ref: str, *, accepts: bool = True) -> None:
    agent_host.save_state(
        agent_host.HookState(ref, f"hub-{ref}", "your_turn:", accepts_messages=accepts)
    )


@pytest.fixture
def relays(machine: Path) -> Iterator[Callable[[int], None]]:
    """Holds a process's relay lock, as the relay serving it does."""
    held = []

    def serve(pid: int) -> None:
        f = _lock(machine, pid).open("a")
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        held.append(f)

    yield serve
    for f in held:
        f.close()


def _lock(home: Path, pid: int) -> Path:
    d = home / "state" / "relay"
    d.mkdir(parents=True, exist_ok=True)
    return d / f"{pid}.lock"


def test_a_relay_that_is_off_is_the_persons_choice() -> None:
    _install()
    _said(doctor.check_relay(_claude()), Status.PASS, "off", "--relay")


def test_a_session_with_no_relay_fails_by_name(
    machine: Path, relays: Callable[[int], None]
) -> None:
    _install("--relay")
    _registry(
        machine, _row("a", 101, "humus"), _row("b", 102, "symbolum"), _row("c", None, "nightly")
    )
    for ref in ("a", "b", "c"):
        _opened(ref)
    relays(101)
    relays(102)
    # The two are served; the third was not looked at, so this does not pass.
    # Seen failing on b1a072a4, which passed with the third as an aside.
    _said(
        doctor.check_relay(_claude()),
        Status.WARN,
        "not checked for all",
        "2 live sessions",
        "1 in the background",
    )
    _registry(machine, _row("a", 101, "humus"), _row("b", 102, "symbolum"))
    _said(doctor.check_relay(_claude()), Status.PASS, "on, running for 2 live sessions")

    # A relay killed outright leaves its lock file, and holds it no longer.
    _registry(machine, _row("a", 101, "humus"), _row("d", 103, "kiwi"), _row("e", 104, "atlas"))
    _opened("d")
    _opened("e")
    _lock(machine, 103).touch()
    check = doctor.check_relay(_claude())
    _said(check, Status.FAIL, "2 of 3", "kiwi", "atlas", "restart")
    assert "humus" not in check.message


@pytest.mark.parametrize(
    "state", [None, b"{", b"", b"[]", b"3", b'{"host_ref": "d"}', b"\xff"], ids=str
)
def test_a_session_whose_state_could_not_be_read_does_not_pass(
    state: bytes | None, machine: Path
) -> None:
    """The session accepts messages and has no relay, and only its state file
    says that it accepts them. None is a file that cannot be opened. Seen
    failing on b1a072a4: such a session counted as one that takes no
    messages, or the check ended in a ``TypeError``."""
    _install("--relay")
    _registry(machine, _row("d", 103, "kiwi"))
    _opened("d")
    assert doctor.check_relay(_claude()).status is Status.FAIL
    [path] = agent_host.sessions_dir().glob("*.json")
    if state is None:
        path.chmod(0)
    else:
        path.write_bytes(state)
    _said(doctor.check_relay(_claude()), Status.WARN, "not checked", "kiwi")


def test_a_directory_of_states_that_cannot_be_read_does_not_pass(machine: Path) -> None:
    """Seen failing on b1a072a4: read as no session at all."""
    _install("--relay")
    _registry(machine, _row("d", 103, "kiwi"))
    _opened("d")
    agent_host.sessions_dir().chmod(0)
    try:
        _said(doctor.check_relay(_claude()), Status.WARN, "not checked")
        _install("--no-relay")
        _said(doctor.check_relay(_claude()), Status.WARN, "not checked")
    finally:
        agent_host.sessions_dir().chmod(0o700)


def test_a_relay_behind_a_persons_script_is_not_said_to_be_off(
    machine: Path, relays: Callable[[int], None]
) -> None:
    """Every hook runs a script of the person's, which may start the relay.
    Seen failing on b1a072a4: "off", passed, of a session that waits for its
    messages."""
    _write(machine, "~/bin/my-mycelium-hook.sh")
    _registry(machine, _row("d", 103, "kiwi"))
    _opened("d")
    _said(doctor.check_relay(_claude()), Status.FAIL, "kiwi")
    relays(103)
    _said(doctor.check_relay(_claude()), Status.WARN, "not checked for new sessions")


def test_a_session_waits_for_its_messages_though_the_relay_is_now_off(machine: Path) -> None:
    """It started before the hooks were changed. Seen failing on b1a072a4."""
    _install()
    _registry(machine, _row("d", 103, "kiwi"))
    _opened("d")
    _said(doctor.check_relay(_claude()), Status.FAIL, "kiwi")


@pytest.mark.parametrize("why", ["disabled", "gone"])
def test_a_relay_no_hook_will_start_does_not_pass(why: str, machine: Path) -> None:
    """Seen failing on b1a072a4: the flag in the text was the relay on."""
    _install("--relay")
    _registry(machine)
    _said(doctor.check_relay(_claude()), Status.PASS, "on, ")
    settings = _read(machine)
    if why == "disabled":
        settings["disableAllHooks"] = True
    else:
        [start] = session_cmd.our_hooks(settings["hooks"]["SessionStart"])
        start["command"] = "/gone/mycelium-hook --with-relay"
    _settings(machine).write_text(json.dumps(settings), encoding="utf-8")
    _said(doctor.check_relay(_claude()), Status.WARN, "is not run")


def test_the_relays_flag_on_another_event_starts_none(machine: Path) -> None:
    """Seen failing on b1a072a4: read as the relay on."""
    _write(machine, "mycelium-hook")
    settings = _read(machine)
    for hook in session_cmd.our_hooks(settings["hooks"]["Stop"]):
        hook["command"] = "mycelium-hook --with-relay"
    _settings(machine).write_text(json.dumps(settings), encoding="utf-8")
    _registry(machine)
    _said(doctor.check_relay(_claude()), Status.PASS, "off")


def test_two_questions_at_once_are_not_a_relay(machine: Path) -> None:
    """A question shares the lock: were it to take it alone, a relay that
    starts meanwhile would read it as another relay and leave."""
    with _lock(machine, 107).open("w") as other:
        fcntl.flock(other, fcntl.LOCK_SH)
        assert not session_relay.serving(107)


def test_a_session_opened_without_messages_misses_no_relay(machine: Path) -> None:
    _install("--relay")
    _registry(machine, _row("a", 101, "humus"), _row("b", 102, "unknown to the hooks"))
    _opened("a", accepts=False)
    _said(doctor.check_relay(_claude()), Status.PASS, "0 live sessions")


def test_a_registry_that_does_not_answer_leaves_the_relay_unknown(machine: Path) -> None:
    _install("--relay")
    _executable(machine / "bin" / "claude", "exit 3")
    _said(doctor.check_relay(_claude()), Status.WARN, "not checked", "claude agents --json")


def test_a_relay_none_of_whose_sessions_could_be_checked_does_not_pass(machine: Path) -> None:
    """Seen failing on 05d75ab6: "on, running for 0 live sessions"."""
    _install("--relay")
    _registry(machine, _row("c", None, "nightly"))
    _opened("c")
    _said(doctor.check_relay(_claude()), Status.WARN, "not checked", "1 sessions", "sessions page")


def test_background_sessions_are_said_beside_a_failure(machine: Path) -> None:
    _install("--relay")
    _registry(machine, _row("d", 103, "kiwi"), _row("c", None, "nightly"))
    _opened("d")
    _opened("c")
    _said(doctor.check_relay(_claude()), Status.FAIL, "kiwi", "1 in the background")


def test_a_relay_started_by_a_form_that_is_not_read_is_checked(machine: Path) -> None:
    _write(machine, "env DEBUG=1 mycelium-hook --with-relay")
    _registry(machine, _row("d", 103, "kiwi"))
    _opened("d")
    _said(doctor.check_relay(_claude()), Status.FAIL, "kiwi")


def test_a_lock_that_cannot_be_read_leaves_the_relay_unknown(machine: Path) -> None:
    """Seen failing on 05d75ab6: the session was said to have no relay."""
    _install("--relay")
    _registry(machine, _row("d", 103, "kiwi"))
    _opened("d")
    _lock(machine, 103).touch(mode=0)
    _said(doctor.check_relay(_claude()), Status.WARN, "not checked", "readable")


def test_a_relay_is_known_by_its_lock_whatever_the_files_date(
    machine: Path, relays: Callable[[int], None]
) -> None:
    """Seen failing on 05d75ab6: a lock file dated later than now, or in the
    last five seconds, was a relay."""
    lock = _lock(machine, 105)
    lock.touch()
    assert not session_relay.serving(105)
    os.utime(lock, (4e9, 4e9))
    assert not session_relay.serving(105)
    relays(105)
    assert session_relay.serving(105)
    assert not session_relay.serving(106)
    assert not _lock(machine, 106).exists()


# ---------------------------------------------------------------------------
# The log
# ---------------------------------------------------------------------------


def test_the_logs_dates_are_this_machines(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fourteen hours east of UTC, an error of 25 hours ago is over a day old."""
    now = dt.datetime.now(dt.UTC)
    path = agent_host.log_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with monkeypatch.context() as m:
        m.setenv("TZ", "Pacific/Kiritimati")
        time.tzset()
        try:
            at = (now - dt.timedelta(hours=25)).astimezone().replace(tzinfo=None)
            path.write_text(f"{at.isoformat(timespec='seconds')} KeyError: x\n", encoding="utf-8")
            said = doctor.check_log(now)
        finally:
            m.undo()
            time.tzset()
    assert said.status is Status.PASS, said


def test_the_log_is_news_for_a_day_and_a_traceback_is_one_error() -> None:
    now = dt.datetime.now(dt.UTC)
    _said(doctor.check_log(now), Status.PASS, "ever")
    session_hook.log("relay: ConnectTimeout: timed out")
    _said(doctor.check_log(now), Status.WARN, "1 errors", "relay: ConnectTimeout", "hooks.log")
    session_hook.log("ValueError: at row 7\nTraceback (most recent call last):\n  File y")
    _said(doctor.check_log(now), Status.WARN, "2 errors", ", ValueError", "hooks.log")
    # An exception's text can hold what it was given: it stays in the file.
    assert "row 7" not in doctor.check_log(now).message
    _said(doctor.check_log(now + dt.timedelta(hours=25)), Status.PASS, "last 24 hours")


@pytest.mark.parametrize("date", ["2026-13-45T99:99:99", "0001-01-01T00:00:00"])
def test_an_impossible_date_in_the_log_is_no_entry(date: str) -> None:
    """Seen failing on 05d75ab6: the check itself failed, and doctor exited 1."""
    path = agent_host.log_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"{date} ValueError: x\n", encoding="utf-8")
    _said(doctor.check_log(dt.datetime.now(dt.UTC)), Status.PASS, "last 24 hours")
    session_hook.log("KeyError: 'y'")
    _said(doctor.check_log(dt.datetime.now(dt.UTC)), Status.WARN, "1 errors", "KeyError")


# ---------------------------------------------------------------------------
# The command
# ---------------------------------------------------------------------------


def _configure(home: Path, base_url: str) -> None:
    d = home / "config"
    d.mkdir(exist_ok=True)
    (d / "config.toml").write_text(
        f'current_profile = "default"\n[profiles.default]\nbase_url = "{base_url}"\n',
        encoding="utf-8",
    )


def _checks(output: str) -> dict[str, dict[str, Any]]:
    return {c["name"]: c for c in json.loads(output)["checks"]}


def test_against_the_real_api_a_revoked_token_is_the_one_failure(
    machine: Path, live: LiveServer
) -> None:
    live.person(machine / "config")
    _install()
    good = runner.invoke(app, ["doctor", "--json"])
    checks = _checks(good.output)
    assert good.exit_code == 0, good.output
    assert json.loads(good.output)["ok"] is True
    assert checks["server"]["status"] == "pass"
    assert checks["credential"]["status"] == "pass"
    assert checks["hooks: Claude Code"]["status"] == "pass"
    assert runner.invoke(app, ["auth", "status"]).exit_code == 0

    path = machine / "config" / "credentials.toml"
    text = path.read_text(encoding="utf-8")
    token = text.split('token = "')[1].split('"')[0]
    bad_token = f"{token[:-6]}000000"
    path.write_text(text.replace(token, bad_token), encoding="utf-8")
    bad = runner.invoke(app, ["doctor", "--json"])
    assert bad.exit_code == 1
    assert [n for n, c in _checks(bad.output).items() if c["status"] == "fail"] == ["credential"]
    assert token not in good.output
    assert bad_token not in bad.output
    # The server is reached and the credential refused: two facts, not one.
    status = runner.invoke(app, ["--json", "auth", "status"])
    assert status.exit_code == 1
    said = json.loads(status.output)
    assert (said["reachable"], said["credential_accepted"]) == (True, False)


def test_a_server_that_is_not_there_fails_without_a_traceback(machine: Path) -> None:
    _configure(machine, "http://127.0.0.1:9")
    (machine / "config" / "credentials.toml").write_text(
        '[credentials.default]\ntoken = "x"\n', encoding="utf-8"
    )
    r = runner.invoke(app, ["doctor"])
    assert r.exit_code == 1
    assert r.exception is None or isinstance(r.exception, SystemExit)
    assert "did not answer" in r.output
    status = runner.invoke(app, ["--json", "auth", "status"])
    assert status.exit_code == 1
    assert json.loads(status.output)["credential_accepted"] is None


SECRET = "mycelium_at_SECRETSECRET"  # made up, and searched for in the output
PASSWORD = "hunter2hunter2"  # the same


@pytest.fixture
def hub() -> Iterator[str]:
    """A server that answers by the first part of the address: ``/api`` as
    Mycelium does, ``/busy`` with a 500 for whoever sends a credential,
    ``/echo`` and ``/page`` with a refusal, as JSON and as a page, that quotes
    the request's headers."""

    class Hub(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            kind = self.path.split("/")[1]
            sent = "Authorization" in self.headers
            body: Any = {"status": "ready", "version": "2.6.16"}
            if self.path == "/api/agent/self":
                body = {"workspace": {"name": "Personal", "role": "member"}, "token": {}}
            status = {"busy": 500 if sent else 200, "echo": 403, "page": 502}.get(kind, 200)
            if self.path == "/busy/readyz" and not sent:
                status, body = 503, {"status": "not-ready", "dependency": "database"}
            if kind == "echo":
                body = {"detail": str(self.headers)}
            data = json.dumps(body) if kind != "page" else f"<html>{self.headers}</html>"
            self.send_response(status)
            self.end_headers()
            self.wfile.write(data.encode())

        def log_message(self, *_: Any) -> None:
            pass

    srv = HTTPServer(("127.0.0.1", 0), Hub)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"127.0.0.1:{srv.server_port}"
    srv.shutdown()
    srv.server_close()


def _login(home: Path, base_url: str, token: str = SECRET) -> None:
    _configure(home, base_url)
    (home / "config" / "credentials.toml").write_text(
        f"[credentials.default]\ntoken = {json.dumps(token, ensure_ascii=False)}\n",
        encoding="utf-8",
    )


ASKED = [["doctor"], ["doctor", "--json"], ["auth", "status"], ["--json", "auth", "status"]]


def _ask(argv: list[str]) -> tuple[int, str]:
    r = runner.invoke(app, argv)
    # Neither a traceback nor an error left to the top level, which has no
    # JSON to print.
    assert r.exception is None or isinstance(r.exception, SystemExit), repr(r.exception)
    return r.exit_code, r.output


@pytest.mark.parametrize("argv", ASKED)
@pytest.mark.parametrize("tail", [" ", "\n", "\t", "è", "\x00"])
def test_a_token_no_request_can_carry_is_said_and_not_printed(
    argv: list[str], tail: str, machine: Path, hub: str
) -> None:
    """Seen failing on 05d75ab6: ``Illegal header value b'Bearer ...'``, the
    token whole, and the advice to check the network."""
    _login(machine, f"http://{hub}/api", SECRET + tail)
    code, output = _ask(argv)
    assert code == 1
    assert SECRET not in output
    assert "no request can carry" in " ".join(output.split())
    assert "auth login" in output or argv[0] == "--json"


@pytest.mark.parametrize("argv", ASKED)
@pytest.mark.parametrize(
    "base_url",
    [
        "http://me:{password}@{hub}/api",
        "http://me:{password}@{hub}/echo",
        "http://me:{password}@{hub}/page",
        "http://me:{password}@{hub}/nothing-of-ours",
        "http://me:{password}@127.0.0.1:9/api",
        "http://me:{password}@host:abc/api",
        "me:{password}@host/api",
        "http://{hub}/echo",
        "http://{hub}/page",
    ],
)
def test_no_secret_is_printed_whatever_the_server_does(
    argv: list[str], base_url: str, machine: Path, hub: str
) -> None:
    """Seen failing on 05d75ab6 wherever the address holds a password, and
    where the server quotes the request back. The log holds an error an
    earlier release wrote with the token in it."""
    _login(machine, base_url.format(password=PASSWORD, hub=hub))
    session_hook.log(f"LocalProtocolError: Illegal header value b'Bearer {SECRET} '")
    _, output = _ask(argv)
    assert SECRET not in output
    assert PASSWORD not in output


@pytest.mark.parametrize("path", ["/api", "/", ""])
def test_the_fix_for_an_address_with_a_user_in_it_repairs_it(
    path: str, machine: Path, hub: str
) -> None:
    """Seen failing on 43441f6e: with no path the fix asked to escape a
    password that needed none, and with one it was to sign in again, which
    changed nothing."""
    _login(machine, f"http://me:{PASSWORD}@{hub}{path}")
    code, output = _ask(["doctor"])
    said = " ".join(output.split())
    assert code == 1
    assert "take out the user and the password" in said
    assert "report it" not in said
    _login(machine, f"http://{hub}/api")
    _, output = _ask(["doctor"])
    assert "take out the user" not in " ".join(output.split())


@pytest.mark.parametrize("argv", ASKED)
def test_a_password_with_a_slash_in_it_is_not_printed(argv: list[str], machine: Path) -> None:
    """Written without escaping, digits and then a slash read as a port and a
    path. Seen failing on b1a072a4: the path was printed, the rest of the
    password in it."""
    _login(machine, f"http://me:12/{PASSWORD}@127.0.0.1:9/api")
    _, output = _ask(argv)
    assert PASSWORD not in output


@pytest.fixture
def markup() -> Iterator[str]:
    """A server whose refusal holds what the terminal's renderer reads as a
    closing tag."""

    class Refuses(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            known = self.path == "/api/buildinfo"
            self.send_response(200 if known else 403)
            self.end_headers()
            self.wfile.write(json.dumps({"detail": "not on [/this] route"}).encode())

        def log_message(self, *_: Any) -> None:
            pass

    srv = HTTPServer(("127.0.0.1", 0), Refuses)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}/api"
    srv.shutdown()
    srv.server_close()


@pytest.mark.parametrize("argv", ASKED)
def test_the_servers_words_do_not_end_the_command(
    argv: list[str], machine: Path, markup: str
) -> None:
    """Seen failing on b1a072a4, ``auth status``: a ``MarkupError``."""
    _login(machine, markup)
    code, output = _ask(argv)
    assert code == 1
    assert "[/this]" in output


def test_what_a_settings_file_holds_is_printed_as_it_is(tmp_path: Path, machine: Path) -> None:
    """Its path and its events. Seen failing on b1a072a4: the event ended the
    command after the file was written, and the path lost its brackets."""
    path = tmp_path / "[bold]x" / "s.json"
    path.parent.mkdir()
    entry = {"type": "command", "command": "/gone/mycelium-hook"}
    path.write_text(json.dumps({"hooks": {"[/x]": [{"hooks": [entry]}]}}), encoding="utf-8")
    argv = ["session", "install-hooks", "--apply", "--settings", str(path)]
    result = runner.invoke(app, argv)
    assert result.exit_code == 0, result.exception
    said = "".join(result.output.split())
    assert "[/x]" in said
    assert "[bold]x/s.json" in said


@pytest.mark.parametrize(
    "base_url",
    ["http://host:abc/api", "http://[::1/api", f"http://{'a' * 70}.test/api", "host/api", ""],
)
def test_an_address_that_is_no_address_fails_and_the_other_checks_run(
    base_url: str, machine: Path
) -> None:
    """Seen failing on 05d75ab6, the first three: a traceback, and no JSON."""
    _login(machine, base_url)
    code, output = _ask(["doctor", "--json"])
    checks = _checks(output)
    assert code == 1
    assert (checks["server"]["status"], checks["credential"]["status"]) == ("fail", "warn")
    assert "config.toml" in checks["server"]["fix"]
    assert "hooks log" in checks
    code, output = _ask(["--json", "auth", "status"])
    said = json.loads(output)
    assert (code, said["reachable"], said["credential_accepted"]) == (1, False, None)


@pytest.mark.parametrize(
    ("text", "word"),
    [
        ('credentials = "x"\n', "not logged in"),
        ("[credentials]\ndefault = 3\n", "not logged in"),
        (f"token = {SECRET}\n", "could not be read"),
        ("\udcff", "could not be read"),
    ],
)
def test_a_credentials_file_of_another_shape_fails_and_the_server_is_still_asked(
    text: str, word: str, machine: Path, hub: str
) -> None:
    """Seen failing on 05d75ab6, all but the second: a traceback, or no
    question to the server."""
    _configure(machine, f"http://{hub}/api")
    path = machine / "config" / "credentials.toml"
    path.write_bytes(text.encode("utf-8", "surrogateescape"))
    code, output = _ask(["doctor", "--json"])
    checks = _checks(output)
    assert code == 1
    assert word in checks["credential"]["message"]
    assert "mycelium auth login" in checks["credential"]["fix"]
    assert checks["server"]["status"] == "pass"
    assert SECRET not in output


def test_readiness_is_asked_without_the_credential(machine: Path, hub: str) -> None:
    """Seen failing on 05d75ab6: with the token the server looks the token up
    first, and with its database gone answers 500 and not which dependency."""
    _login(machine, f"http://{hub}/busy")
    code, output = _ask(["doctor", "--json"])
    checks = _checks(output)
    assert code == 1
    assert checks["server"]["status"] == "fail"
    assert "database" in checks["server"]["message"]
    assert "wait" in checks["server"]["fix"]
    assert checks["credential"]["status"] == "warn"


def test_auth_status_does_not_blame_the_credential_for_the_server(machine: Path, hub: str) -> None:
    """Seen failing on 05d75ab6: "the server refuses the credential", run
    auth login."""
    _login(machine, f"http://{hub}/busy")
    code, output = _ask(["--json", "auth", "status"])
    said = json.loads(output)
    assert (code, said["reachable"], said["credential_accepted"]) == (1, True, None)
    assert "500" in said["credential_error"]
    code, output = _ask(["auth", "status"])
    assert code == 1
    assert "could not be checked" in output
    assert "auth login" not in output
    _login(machine, f"http://{hub}/api")
    assert _ask(["auth", "status"])[0] == 0


def test_the_current_profiles_credential_is_the_one_asked(machine: Path) -> None:
    _login(machine, "http://127.0.0.1:9")
    path = machine / "config" / "config.toml"
    path.write_text(path.read_text(encoding="utf-8").replace('"default"', '"work"'))
    _, output = _ask(["doctor", "--json"])
    assert "not logged in" in _checks(output)["credential"]["message"]


def test_an_adapter_that_did_not_load_is_a_failure(
    machine: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    error = discovery.AdapterLoadError("x", f"ValueError: {SECRET}")
    broken = discovery.DiscoveryResult(errors=[error])
    monkeypatch.setattr(discovery, "discover_hosts", lambda: broken)
    _configure(machine, "http://127.0.0.1:9")
    _, output = _ask(["doctor", "--json"])
    check = _checks(output)["hooks: x"]
    assert check["status"] == "fail"
    assert "ValueError" in check["message"]
    assert SECRET not in output


def test_the_checks_of_this_machine_run_without_a_login_or_a_configuration(machine: Path) -> None:
    _configure(machine, "http://127.0.0.1:9")
    r = runner.invoke(app, ["doctor", "--json"])
    assert r.exit_code == 1
    assert _checks(r.output)["credential"]["fix"] == "Run: mycelium auth login"
    assert "hooks: Claude Code" in _checks(r.output)

    (machine / "config" / "config.toml").write_text("not toml [", encoding="utf-8")
    r = runner.invoke(app, ["doctor", "--json"])
    assert r.exit_code == 1
    assert _checks(r.output)["configuration"]["status"] == "fail"
    assert "config.toml" in _checks(r.output)["configuration"]["fix"]
    assert "hooks log" in _checks(r.output)


def test_one_checks_fault_is_its_own_result(machine: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _configure(machine, "http://127.0.0.1:9")
    _install("--relay")
    # A registry row of a shape nothing expected, through the real adapter.
    _registry(machine, {"cwd": 1, "kind": 2, "sessionId": "a", "pid": 5, "status": ["x"]})
    r = runner.invoke(app, ["doctor", "--json"])
    checks = _checks(r.output)
    assert checks["relay"]["status"] == "fail"
    assert "the check itself failed" in checks["relay"]["message"]
    assert "claude_code.py:" in checks["relay"]["message"]  # where, and not the row it read
    assert "hooks log" in checks


def test_the_text_of_a_checks_own_fault_is_not_printed() -> None:
    def faulty() -> Check:
        raise ValueError(PASSWORD)

    said = doctor._guarded("x", faulty)
    _said(said, Status.FAIL, "ValueError")
    assert PASSWORD not in said.message


def test_a_page_in_place_of_the_api_is_refused_wherever_it_is_read() -> None:
    with pytest.raises(cli_http.CLIError, match="not as Mycelium's API"):
        cli_http.read_object(_client(_page), "/buildinfo")
