"""What a hook with nothing to say loads (docs/adr/0134, decision 5).

It runs at every tool call of every session and nearly always finds that the
server knows already. Measured on 26 December 2026, processor time: of the 207
ms such a hook took, 138 were the import of this package to know its own
version, and ``dataclasses`` alone costs 24. A test of time would fail with the
load of the machine; what is loaded does not change with it."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

#: What costs a silent event more than 1.5 ms and is of no use to it, each with
#: what brought it in: the version, the types, the configuration, a process to
#: start, a state to write, an error to trace. The last two are the CLI proper.
USELESS = {
    "importlib.metadata",
    "inspect",
    "dataclasses",
    "tomllib",
    "subprocess",
    "tempfile",
    "pathlib",
    "traceback",
    "socket",
    "shutil",
    "hashlib",
    "uuid",
    "datetime",
    "httpx",
    "typer",
}

_RUN = """
import json, sys
from mycelium_cli import session_hook
code = session_hook.main(sys.argv[1:])
print(json.dumps([code, sorted(sys.modules)]))
"""

#: A tool call in a session already reported as working, on each host.
SILENT: dict[str, dict[str, Any]] = {
    "claude_code": {"hook_event_name": "PostToolUse", "session_id": "s", "tool_name": "Read"},
    "codex": {"hook_event_name": "PostToolUse", "session_id": "s", "tool_name": "Bash"},
    "gemini_cli": {"hook_event_name": "AfterTool", "session_id": "s", "tool_name": "read_file"},
    "agy": {
        "hookEventName": "PostToolUse",
        "conversationId": "s",
        "rootConversationId": "s",
        "toolCall": {"name": "read_file", "args": {"Path": "/w/a"}},
    },
}


def _loaded(home: Path, host: str, payload: dict[str, Any], *, sent: str) -> set[str]:
    """The modules of the process, once the hook is done."""
    state = home / "state" / "sessions" / "s.json"
    state.parent.mkdir(parents=True)
    written = {"host_ref": "s", "session_id": "sid", "sent": sent, "agent": host}
    state.write_text(json.dumps(written))
    env = {k: v for k, v in os.environ.items() if not k.startswith(("MYCELIUM_", "CLAUDE"))}
    env |= {
        "HOME": str(home),
        "MYCELIUM_STATE_DIR": str(home / "state"),
        "MYCELIUM_CONFIG_DIR": str(home / "config"),
    }
    r = subprocess.run(  # noqa: S603  # this interpreter and literal arguments, no shell
        [sys.executable, "-P", "-c", _RUN, "--host", host],
        input=json.dumps({"cwd": str(home), **payload}),
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
        check=False,
    )
    assert (r.returncode, r.stderr) == (0, ""), r.stderr
    code, modules = json.loads(r.stdout)
    assert code == 0
    assert not (home / "state" / "hooks.log").exists(), (home / "state" / "hooks.log").read_text()
    assert json.loads(state.read_text()) == written
    return set(modules)


@pytest.mark.parametrize("host", sorted(SILENT))
def test_a_silent_event_loads_nothing_it_has_no_use_for(host: str, tmp_path: Path) -> None:
    loaded = _loaded(tmp_path, host, SILENT[host], sent="working:")
    assert f"agent_harness_adapters.hosts.{host}" in loaded
    assert not USELESS & loaded


def test_an_event_with_something_to_say_does(tmp_path: Path) -> None:
    """The list above is of modules that are there to be loaded: with a wait
    to take back, the same event asks whether this machine is logged in."""
    loaded = _loaded(tmp_path, "claude_code", SILENT["claude_code"], sent="your_turn:")
    assert {"httpx", "typer", "tomllib", "importlib.metadata"} <= loaded
