"""What this machine knows of its agent sessions beside what their hosts say:
the names of the machine and the project, the tmux panes, and what the hooks
wrote down (docs/adr/0078).

How a host is read and answered is not here: it is the package
``agent_harness_adapters`` (docs/adr/0134 decision 10). Like it, this module
is the standard library and nothing else, because the hook imports both on
every tool call of every session.
"""

from __future__ import annotations

import contextlib
import json
import os
import socket
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agent_harness_adapters.vocabulary import HostId, LiveSession
from mycelium_cli.config import state_dir


class HookStateError(Exception):
    """What this machine last sent for a session is on file and cannot be
    read, or is not a session's state. It is not an answer: the session was
    opened here, and only what was said of it is unknown. So it is never the
    None of a session no hook opened, which accepts no messages and belongs
    to no experiment. The message names the file and quotes nothing of it."""


@dataclass(frozen=True, slots=True)
class Pane:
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


# ---------------------------------------------------------------------------
# What the hooks remember
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class HookState:
    """What the hooks of one host session wrote down: the Mycelium session it
    opened, the last attention they sent, the profile they sent it on, the
    host identifier, the join key the agent was given, and whether its session
    was opened as accepting messages, so that every reopening says the same.

    ``sent`` is what makes a ``PostToolUse`` cost a file read and nothing
    else when the session was already reported as working. ``join_key`` is
    presented again whenever the session is reopened, so the server keeps it
    and the key in the agent's context stays valid. The directory is the
    user's own (mode 0700); the key grants membership of a worker in this
    session's row and nothing else."""

    host_ref: str
    session_id: str
    sent: str
    profile: str | None = None
    join_key: str | None = None
    accepts_messages: bool = False
    #: Whether the session was opened saying its waits carry when the person
    #: last prompted, so that a reopening from a later hook says the same.
    reports_person_prompts: bool = False
    #: The session's directory, as its hooks last opened it: where the
    #: boundary hook reads ``HEAD``'s reflog when a ``Stop`` names none
    #: (docs/adr/0119). A local fact; it never reaches the server.
    cwd: str | None = None
    #: The arm of the restart experiment the server assigned (``A``, ``B``),
    #: or None outside it. Read by the boundary hook, which does nothing
    #: outside arm B, and written into every record of the reset shadow.
    arm: str | None = None
    #: Which host adapter owns this session state.
    agent: str = HostId.CLAUDE_CODE.value
    #: Last model reported by this session's hooks, when the host provides one.
    model: str | None = None
    #: Short digest of the last user prompt sent for hosts whose pre-invocation
    #: hook re-fires with the same prompt when a subagent returns (``agy``).
    last_prompt_hash: str | None = None

    def to_json(self) -> dict[str, Any]:
        return {
            "host_ref": self.host_ref,
            "session_id": self.session_id,
            "sent": self.sent,
            "profile": self.profile,
            "join_key": self.join_key,
            "accepts_messages": self.accepts_messages,
            "reports_person_prompts": self.reports_person_prompts,
            "cwd": self.cwd,
            "arm": self.arm,
            "agent": self.agent,
            "model": self.model,
            "last_prompt_hash": self.last_prompt_hash,
        }


def sessions_dir() -> Path:
    return state_dir() / "sessions"


def _state_path(host_ref: str) -> Path:
    # The host's id is a uuid today; anything else is reduced to a safe name
    # rather than trusted as a path component.
    safe = "".join(c for c in host_ref if c.isalnum() or c in "-_")[:128] or "unnamed"
    return sessions_dir() / f"{safe}.json"


def load_state(host_ref: str) -> HookState | None:
    """What this machine last sent for the session; None when it never
    opened it, :class:`HookStateError` when the file does not say."""
    path = _state_path(host_ref)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise HookStateError(f"{path} could not be read ({exc.strerror})") from exc
    except ValueError as exc:  # not UTF-8, or not JSON
        raise HookStateError(f"{path} does not hold a session's state") from exc
    if not isinstance(data, dict) or not {"host_ref", "session_id"} <= data.keys():
        raise HookStateError(f"{path} does not hold a session's state")
    return HookState(
        host_ref=str(data["host_ref"]),
        session_id=str(data["session_id"]),
        sent=str(data.get("sent") or ""),
        profile=data.get("profile"),
        join_key=data.get("join_key"),
        accepts_messages=bool(data.get("accepts_messages")),
        reports_person_prompts=bool(data.get("reports_person_prompts")),
        cwd=data.get("cwd"),
        arm=data.get("arm") if data.get("arm") in ("A", "B") else None,
        agent=str(data.get("agent") or HostId.CLAUDE_CODE.value),
        model=data.get("model"),
        last_prompt_hash=data.get("last_prompt_hash"),
    )


def save_state(state: HookState) -> None:
    """Atomically: two hooks of one session can run at once (async hooks are
    not serialised), and a half-written file would lose the session id."""
    d = sessions_dir()
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".tmp-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(state.to_json(), f)
        os.replace(tmp, _state_path(state.host_ref))
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def drop_state(host_ref: str) -> None:
    _state_path(host_ref).unlink(missing_ok=True)


def state_refs() -> list[str]:
    """The sessions this machine has a state file for."""
    d = sessions_dir()
    try:
        files = os.listdir(d)
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise HookStateError(f"{d} could not be read ({exc.strerror})") from exc
    # One that begins with a dot is being written (:func:`save_state`).
    return [f.removesuffix(".json") for f in files if f.endswith(".json") and f[0] != "."]


def all_states() -> dict[str, HookState]:
    """Every state this machine can read. One it cannot is left out here:
    :func:`load_state` tells it to whoever asks for that session."""
    out: dict[str, HookState] = {}
    for ref in state_refs():
        with contextlib.suppress(HookStateError):
            if (st := load_state(ref)) is not None:
                out[st.host_ref] = st
    return out


def log_path() -> Path:
    return state_dir() / "hooks.log"
