"""What the hooks of each agent session wrote down on this machine
(docs/adr/0078): the session they opened, and what they last said of it.

A hook reads this at every tool call of every session, mostly to find that it
has nothing to add, so what is imported here is paid each time."""

from __future__ import annotations

import json
import os
import time
from typing import TYPE_CHECKING, Any

from agent_harness_adapters.vocabulary import HostId
from mycelium_cli.paths import state_dir, state_file

if TYPE_CHECKING:
    from pathlib import Path


class HookStateError(Exception):
    """What this machine last sent for a session is on file and cannot be
    read, or is not a session's state. It is not an answer: the session was
    opened here, and only what was said of it is unknown. So it is never the
    None of a session no hook opened, which accepts no messages and belongs
    to no experiment. The message names the file and quotes nothing of it."""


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

    __slots__ = (
        "accepts_messages",
        "agent",
        "arm",
        "cwd",
        "host_ref",
        "join_key",
        "last_prompt_hash",
        "model",
        "profile",
        "reports_person_prompts",
        "sent",
        "session_id",
    )

    def __init__(
        self,
        host_ref: str,
        session_id: str,
        sent: str,
        profile: str | None = None,
        join_key: str | None = None,
        accepts_messages: bool = False,
        reports_person_prompts: bool = False,
        cwd: str | None = None,
        arm: str | None = None,
        agent: str = HostId.CLAUDE_CODE.value,
        model: str | None = None,
        last_prompt_hash: str | None = None,
    ) -> None:
        self.host_ref = host_ref
        self.session_id = session_id
        self.sent = sent
        self.profile = profile
        self.join_key = join_key
        self.accepts_messages = accepts_messages
        #: Whether the session was opened saying its waits carry when the person
        #: last prompted, so that a reopening from a later hook says the same.
        self.reports_person_prompts = reports_person_prompts
        #: The session's directory, as its hooks last opened it: where the
        #: boundary hook reads ``HEAD``'s reflog when a ``Stop`` names none
        #: (docs/adr/0119). A local fact; it never reaches the server.
        self.cwd = cwd
        #: The arm of the restart experiment the server assigned (``A``, ``B``),
        #: or None outside it. Read by the boundary hook, which does nothing
        #: outside arm B, and written into every record of the reset shadow.
        self.arm = arm
        #: Which host adapter owns this session state.
        self.agent = agent
        #: Last model reported by this session's hooks, when the host provides one.
        self.model = model
        #: Short digest of the last user prompt sent for hosts whose pre-invocation
        #: hook re-fires with the same prompt when a subagent returns (``agy``).
        self.last_prompt_hash = last_prompt_hash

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


def _state_path(host_ref: str) -> str:
    # The host's id is a uuid today; anything else is reduced to a safe name
    # rather than trusted as a path component.
    safe = "".join(c for c in host_ref if c.isalnum() or c in "-_")[:128] or "unnamed"
    return state_file("sessions", f"{safe}.json")


def load_state(host_ref: str) -> HookState | None:
    """What this machine last sent for the session; None when it never
    opened it, :class:`HookStateError` when the file does not say."""
    path = _state_path(host_ref)
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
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
    # Deferred import: a state is written when it changes, and read always.
    import tempfile

    fd, tmp = tempfile.mkstemp(dir=d, prefix=".tmp-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(state.to_json(), f)
        os.replace(tmp, _state_path(state.host_ref))
    except BaseException:
        _forget(tmp)
        raise


def drop_state(host_ref: str) -> None:
    _forget(_state_path(host_ref))


def _forget(path: str) -> None:
    try:
        os.unlink(path)
    except FileNotFoundError:
        return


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
        try:
            st = load_state(ref)
        except HookStateError:
            continue
        if st is not None:
            out[st.host_ref] = st
    return out


def log_path() -> Path:
    return state_dir() / "hooks.log"


def log(message: str) -> None:
    # Deferred import: a silent event logs nothing.
    import datetime as dt

    try:
        p = log_path()
        p.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        # Kept short: the log is for "why does my session not show", and a
        # line per failure with the time answers it.
        if p.exists() and p.stat().st_size > 256_000:
            p.write_text("", encoding="utf-8")
        with p.open("a", encoding="utf-8") as f:
            f.write(f"{dt.datetime.now().isoformat(timespec='seconds')} {message}\n")
    except OSError:
        pass


#: At most one reconcile per machine and host in this window. Every turn of
#: every session ends in a ``Stop``; ten sessions would otherwise each ask the
#: registry (0.5 to 0.7 s) and the server, every turn, to learn the same
#: thing.
RECONCILE_EVERY_S = 60.0


def reconcile_stamp(host: str) -> str:
    """The file whose date is that of the last reconcile of ``host``."""
    safe = "".join(c for c in host if c.isalnum() or c in "-_") or "host"
    return state_file(f"reconcile-{safe}.stamp")


def reconcile_due(host: str) -> bool:
    try:
        return time.time() - os.stat(reconcile_stamp(host)).st_mtime >= RECONCILE_EVERY_S
    except OSError:
        return True
