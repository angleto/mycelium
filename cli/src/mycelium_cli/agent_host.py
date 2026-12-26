"""What this machine knows of its agent sessions beside what their hosts say:
the names of the machine and the project, the tmux panes, and what the hooks
wrote down (docs/adr/0078).

The last is ``hook_state``, which a hook imports alone, and is named here too:
whoever asks about a session asks this module. How a host is read and answered
is the package ``agent_harness_adapters`` (docs/adr/0134 decision 10). The
standard library and nothing else, in all three.
"""

from __future__ import annotations

import os
import socket
import subprocess
from pathlib import Path
from typing import NamedTuple

from agent_harness_adapters.vocabulary import LiveSession
from mycelium_cli.hook_state import (
    HookState,
    HookStateError,
    all_states,
    drop_state,
    load_state,
    log_path,
    save_state,
    sessions_dir,
    state_refs,
)

__all__ = [
    "HookState",
    "HookStateError",
    "Pane",
    "all_states",
    "drop_state",
    "load_state",
    "log_path",
    "machine_label",
    "panes_of",
    "project_name",
    "save_state",
    "sessions_dir",
    "state_refs",
    "switch_to",
    "tmux_panes",
]


class Pane(NamedTuple):
    """Where a session is in tmux: what ``switch-client`` and a person need."""

    pane_id: str
    session: str
    window_index: str
    window_name: str

    @property
    def target(self) -> str:
        return f"{self.session}:{self.window_index}"


# ---------------------------------------------------------------------------
# Names
# ---------------------------------------------------------------------------


def machine_label() -> str:
    """``MYCELIUM_MACHINE_LABEL``, else the short hostname. Short because the
    domain part is the same on every machine a person has and is noise on a
    row."""
    label = (os.environ.get("MYCELIUM_MACHINE_LABEL") or "").strip()
    return label or socket.gethostname().split(".")[0]


def _git(cwd: str, *args: str) -> str | None:
    try:
        r = subprocess.run(  # noqa: S603  # argv list, no shell; the directory is the value of -C, never a command or an option
            ["git", "-C", cwd, *args],  # noqa: S607  # found on PATH on purpose: host binaries, git, ps and tmux live where the person installed them
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return r.stdout.strip() if r.returncode == 0 and r.stdout.strip() else None


def project_name(cwd: str) -> str:
    """What the session works on, as a person names it: the repository.

    A linked worktree is named after its repository and the worktree, so two
    sessions on two worktrees of one project read apart (``mycelium ·
    sessions``); a directory outside git is its own name. Never a path: the
    server's copy is read by every member of the workspace."""
    top = _git(cwd, "rev-parse", "--show-toplevel")
    if top is None:
        return Path(cwd).name or cwd
    common = _git(cwd, "rev-parse", "--path-format=absolute", "--git-common-dir")
    repo = Path(common).parent.name if common else Path(top).name
    here = Path(top).name
    return repo if here == repo else f"{repo} · {here}"


# ---------------------------------------------------------------------------
# tmux
# ---------------------------------------------------------------------------


def _parents() -> dict[int, int]:
    """pid -> parent pid for every process, from ``ps``, which answers the
    same columns on Linux and macOS (``/proc`` exists on one of them)."""
    try:
        r = subprocess.run(
            ["ps", "-A", "-o", "pid=,ppid="],  # noqa: S607  # found on PATH on purpose: host binaries, git, ps and tmux live where the person installed them
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return {}
    out: dict[int, int] = {}
    for line in r.stdout.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            out[int(parts[0])] = int(parts[1])
    return out


def tmux_panes() -> dict[int, Pane]:
    """Every tmux pane by the pid of the process it runs. Empty when tmux is
    not running: a session outside tmux is still listed, without a place to
    jump to."""
    fmt = "#{pane_pid}\t#{pane_id}\t#{session_name}\t#{window_index}\t#{window_name}"
    try:
        r = subprocess.run(  # noqa: S603  # argv is a literal list, no shell, no input from outside
            ["tmux", "list-panes", "-a", "-F", fmt],  # noqa: S607  # found on PATH on purpose: host binaries, git, ps and tmux live where the person installed them
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return {}
    if r.returncode != 0:
        return {}
    panes: dict[int, Pane] = {}
    for line in r.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) == 5 and parts[0].isdigit():
            panes[int(parts[0])] = Pane(
                pane_id=parts[1], session=parts[2], window_index=parts[3], window_name=parts[4]
            )
    return panes


def panes_of(sessions: list[LiveSession]) -> dict[str, Pane]:
    """host_ref -> the pane its process runs in, by walking each pid up to a
    pane's pid. Measured on 2026-11-26: 10 interactive sessions out of 10."""
    panes = tmux_panes()
    if not panes:
        return {}
    parents = _parents()
    out: dict[str, Pane] = {}
    for s in sessions:
        pid, seen = s.pid, 0
        while pid and pid > 1 and seen < 64:
            if pid in panes:
                out[s.host_ref] = panes[pid]
                break
            pid = parents.get(pid, 0)
            seen += 1
    return out


def switch_to(pane: Pane) -> None:
    """Bring the person to the pane: its session, its window, the pane."""
    subprocess.run(  # noqa: S603  # argv is a literal list, no shell, no input from outside
        [  # noqa: S607  # found on PATH on purpose: host binaries, git, ps and tmux live where the person installed them
            "tmux",
            "switch-client",
            "-t",
            pane.session,
            ";",
            "select-window",
            "-t",
            pane.target,
            ";",
            "select-pane",
            "-t",
            pane.pane_id,
        ],
        check=False,
    )
