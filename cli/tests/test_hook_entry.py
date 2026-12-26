"""How a hook entry of ours is spelled and recognised (``hook_entry``).

The judge is a shell: what this CLI writes for a path is run by ``/bin/sh``,
and what it reads in a command is compared with the first word ``/bin/sh``
reads there. On 05d75ab6 the executable was looked for word by word in the
text and replaced there, with no reader of its own: these tests are of the
reader that took its place, and what that did to a settings file is in
``test_doctor.py``.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from mycelium_cli import hook_entry
from mycelium_cli.hook_entry import Asked, HookCommand, Mode

MINE = "/usr/local/bin/mycelium-hook"

#: Directories a person's machine may have, each a trap for a shell.
DIRECTORIES = [
    "plain",
    "my apps",
    " leading and trailing ",
    "it's",
    'the "new" one',
    "$HOME",
    "${HOME}",
    "back\\slash",
    "`id`",
    "$(id)",
    "a;b",
    "a&b|c",
    "star*",
    "[ab]",
    "{a,b}",
    "~",
    "#1",
    "a=b",
    "(1)",
    "niccolò",
    "two\nlines",
    "'",
    "--boundary",
]


def _sh(script: str, *args: str) -> str:
    r = subprocess.run(  # noqa: S603  # a literal shell, on commands this file holds
        ["/bin/sh", "-c", script, "sh", *args], capture_output=True, text=True, check=False
    )
    return r.stdout


@pytest.mark.parametrize("directory", DIRECTORIES)
def test_what_is_written_for_a_path_runs_it_and_reads_back(directory: str, tmp_path: Path) -> None:
    hook = tmp_path / directory / "mycelium-hook"
    hook.parent.mkdir(parents=True)
    hook.write_text('#!/bin/sh\necho "ran $*"\n', encoding="utf-8")
    hook.chmod(0o755)
    written = HookCommand(str(hook), ("--host", "agy", "--with-relay")).spelled()
    assert _sh(written) == "ran --host agy --with-relay\n"
    read = hook_entry.read({"command": written}, MINE)
    assert read == HookCommand(str(hook), ("--host", "agy", "--with-relay"), str(hook))
    assert read.spelled() == written


@pytest.mark.parametrize(
    "command",
    [
        "/opt/bin/mycelium-hook",
        "  /opt/bin/mycelium-hook   --boundary ",
        "mycelium-hook --host codex",
        r"/old\ dir/mycelium-hook",
        r"/old\'s/mycelium-hook --boundary",
        "'/old dir/mycelium-hook' --boundary",
        '"/old dir/mycelium-hook"',
        '"$HOME"/old/mycelium-hook',
        "$HOME/old/mycelium-hook",
        "${HOME}/old/mycelium-hook",
        '"${HOME}/old dir/mycelium-hook"',
        "/'$HOME'/old/mycelium-hook",
        r'"/\$HOME/a\b/mycelium-hook"',
        "~/old/mycelium-hook",
        "'/~/old/mycelium-hook'",
        "/opt/myceli'um-ho'ok/mycelium-\"hook\"",
        "/home/niccolò/bin/mycelium-hook",
        "/opt/a=b/mycelium-hook",
        "/opt/com~apple~x/c#1/wow!/mycelium-hook",
        '"/$SPACED/mycelium-hook"',
        '"/$STAR/mycelium-hook"',
    ],
)
def test_a_command_is_read_as_a_shell_reads_it(
    command: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("SPACED", "my apps")
    monkeypatch.setenv("STAR", "o*")
    read = hook_entry.read({"command": command}, MINE)
    assert read is not None
    words = _sh(f"for w in {command}; do printf '%s\\n' \"$w\"; done").splitlines()
    assert [read.executable, *read.options] == words


@pytest.mark.parametrize("variable", ["$SPACED", "${STAR}", "$UNSET_IN_THIS_TEST"])
def test_a_variable_that_is_not_one_known_word_is_not_read(
    variable: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A shell splits or expands the first two again when they are not
    quoted; a host sets some variables for its hooks alone, so one that is
    not set here is not empty there."""
    monkeypatch.setenv("SPACED", "my apps")
    monkeypatch.setenv("STAR", "o*")
    monkeypatch.delenv("UNSET_IN_THIS_TEST", raising=False)
    assert hook_entry.read({"command": f"/{variable}/mycelium-hook"}, MINE) is None


@pytest.mark.parametrize(
    "command",
    [
        "tee -a /tmp/nowhere/mycelium-hook",
        "/usr/bin/tee -a /tmp/nowhere/mycelium-hook",
        "/gone/mycelium-hook.sh",
        "/gone/not-mycelium-hook",
        "sh -c '/gone/mycelium-hook --boundary; true'",
        "/gone/mycelium-hook --boundary; true",
        "/gone/mycelium-hook || true",
        "/gone/mycelium-hook 2>/dev/null",
        "/gone/mycelium-hook>/dev/null",
        "/gone/mycelium-hook\nrm -rf x",
        "true;/gone/mycelium-hook",
        "true&&/gone/mycelium-hook",
        "`x`/mycelium-hook",
        "$(x)/mycelium-hook",
        '"$(x)"/mycelium-hook',
        "/opt/*/mycelium-hook",
        "/opt/{a,b}/mycelium-hook",
        "HOOK=/gone/mycelium-hook",
        "DEBUG=1 /gone/mycelium-hook",
        "env DEBUG=1 /gone/mycelium-hook",
        "'$HOME/gone/mycelium-hook'",
        "./mycelium-hook",
        "bin/mycelium-hook",
        "~someone/mycelium-hook",
        "'/gone/mycelium-hook",
        '/gone/mycelium-hook "$x"',
        "/gone/mycelium-hook/",
        "",
    ],
)
def test_a_command_of_another_form_is_not_read(command: str) -> None:
    assert hook_entry.read({"command": command}, MINE) is None


def test_an_entry_a_host_runs_without_a_shell_is_not_read() -> None:
    assert hook_entry.read({"command": MINE, "args": ["--boundary"]}, MINE) is None
    assert hook_entry.read({"command": ["mycelium-hook"]}, MINE) is None
    assert hook_entry.read({}, MINE) is None


@pytest.mark.parametrize("directory", ["my apps", "it's", "(1)"])
def test_this_clis_own_path_written_without_quotes_is_read_as_not_found(
    directory: str, tmp_path: Path
) -> None:
    """What earlier releases wrote; no other path is recognised so."""
    mine = tmp_path / directory / "mycelium-hook"
    mine.parent.mkdir()
    mine.touch(mode=0o755)
    read = hook_entry.read({"command": f"{mine} --boundary"}, str(mine))
    assert read == HookCommand(str(mine), ("--boundary",), None)
    assert hook_entry.read({"command": f"{mine} --boundary; true"}, str(mine)) is None
    assert hook_entry.read({"command": f"{mine} --boundary"}, MINE) is None


def test_found_is_what_a_shell_would_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    hook = tmp_path / "bin" / "mycelium-hook"
    hook.parent.mkdir()
    monkeypatch.setenv("PATH", str(hook.parent))

    def found(command: str) -> str | None:
        read = hook_entry.read({"command": command}, MINE)
        assert read is not None
        return read.found

    assert found(str(hook)) is None
    hook.touch(mode=0o644)
    assert found(str(hook)) is None  # there, and not executable
    hook.chmod(0o755)
    assert os.access(hook, os.X_OK)
    assert found(str(hook)) == found("mycelium-hook") == str(hook)


@pytest.mark.parametrize(
    "command", ["/gone/mycelium-hook $x", "/gone/mycelium-hook\r", "/gone/mycelium-hook\u00a0"]
)
def test_what_is_not_our_form_at_the_end_is_not_read(command: str) -> None:
    """A shell expands the first, and names another file by the other two."""
    assert hook_entry.read({"command": command}, MINE) is None


def test_a_backslash_escaped_in_double_quotes_is_one() -> None:
    read = hook_entry.read({"command": r'"/a\\b/mycelium-hook"'}, MINE)
    assert read is not None
    assert read.executable == r"/a\b/mycelium-hook"


@pytest.mark.parametrize(
    "options", ["--newmode", "--boundary --with-relay", "--with-relay --with-relay", "--host"]
)
def test_options_that_ask_for_none_of_our_modes_are_not_read(options: str) -> None:
    """``mycelium-hook`` takes one option beside the host, so these run
    neither of what they name. Seen failing on b1a072a4: read, and taken for
    the attention hook or the boundary's."""
    assert hook_entry.read({"command": f"{MINE} {options}"}, MINE) is None


@pytest.mark.parametrize(
    ("options", "mode", "relay"),
    [
        ("", Mode.ATTENTION, False),
        ("--host claude_code --with-relay", Mode.ATTENTION, True),
        ("--with-relay --host=claude_code", Mode.ATTENTION, True),
        ("--boundary", Mode.BOUNDARY, False),
        ("--host claude_code --boundary", Mode.BOUNDARY, False),
    ],
)
def test_an_entry_says_what_it_runs(options: str, mode: Mode, relay: bool) -> None:
    read = hook_entry.read({"command": f"{MINE} {options}".strip()}, MINE)
    assert read is not None
    assert (read.mode, read.relay) == (mode, relay)


@pytest.mark.parametrize(
    ("options", "asked"),
    [
        ("", Asked()),
        ("--with-relay", Asked(relay=True)),
        ("--boundary", Asked(Mode.BOUNDARY)),
        ("--deliver", Asked(Mode.DELIVER)),
        ("--deliver --with-relay", Asked(Mode.DELIVER, relay=True)),
        ("--deliver 1", Asked(Mode.DELIVER, copy=1)),
        ("--host codex --deliver 12", Asked(Mode.DELIVER, copy=12)),
        ("--host agy --event Stop", Asked(event="Stop")),
        ("--host agy --event PreToolUse --deliver", Asked(Mode.DELIVER, event="PreToolUse")),
    ],
)
def test_what_an_entry_asks_for(options: str, asked: Asked) -> None:
    read = hook_entry.read({"command": f"/opt/mycelium-hook {options}"}, MINE)
    assert read is not None
    assert (read.asked, read.mode, read.relay) == (asked, asked.mode, asked.relay)


@pytest.mark.parametrize(
    "options",
    [
        "--deliver 0",
        "--deliver 01",
        "--deliver -1",
        "--deliver 100",
        "--deliver x",
        "--deliver 1 2",
        "--deliver 1 --with-relay",
        "--with-relay --deliver",
        "--deliver --boundary",
        "--boundary --with-relay",
        "--deliver --event Stop",
        "--event",
        "--observe",
    ],
)
def test_options_that_ask_for_no_one_thing_are_not_read(options: str) -> None:
    assert hook_entry.read({"command": f"/opt/mycelium-hook {options}"}, MINE) is None
