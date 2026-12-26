"""Whether the reset shadow records an event of a session: the three switches
of ``reset_shadow``, and the events it knows.

Apart from it because a hook asks this at every tool call and the answer is
nearly always no. When it is off this costs an environment lookup and at most
one small file read."""

from __future__ import annotations

import json
import os
from typing import TYPE_CHECKING, Any, NamedTuple

from mycelium_cli.paths import state_dir, state_file

if TYPE_CHECKING:
    from pathlib import Path

#: The variable that turns the shadow off for one session.
ENV_SWITCH = "MYCELIUM_RESET_SHADOW"

#: Every event ``observe`` reads. ``install-hooks`` must write each of them,
#: and a test holds it to that: until 2.4.29 PostToolUseFailure was read here
#: and never installed, so a failed tool call never marked the next prompt.
EVENTS: frozenset[str] = frozenset(
    {
        "UserPromptSubmit",
        "PostToolUseFailure",
        "StopFailure",
        "PostToolUse",
        "PreCompact",
        "SessionStart",
        "SessionEnd",
    }
)

#: A step's calls together, which a machine whose hooks deliver installs in the
#: place of ``PostToolUse`` (docs/adr/0134, decision 4).
STEP = "PostToolBatch"

#: What ``observe`` reads, on a machine of either kind.
READ = EVENTS | {STEP}


def directory() -> Path:
    return state_dir() / "reset_shadow"


def allow_path() -> Path:
    return directory() / "allow.json"


def _allow_file() -> str:
    return state_file("reset_shadow", "allow.json")


class Settings(NamedTuple):
    """What ``allow.json`` holds. ``enabled`` defaults to False: a file
    written by ``allow`` alone records nothing until ``on``."""

    enabled: bool = False
    roots: tuple[str, ...] = ()


def settings() -> Settings:
    try:
        with open(_allow_file(), encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return Settings()
    if not isinstance(data, dict):
        return Settings()
    roots = data.get("roots")
    return Settings(
        enabled=data.get("enabled") is True,
        roots=tuple(str(r) for r in roots) if isinstance(roots, list) else (),
    )


def session_switch() -> bool | None:
    """The per-session switch: False when the environment turns the shadow
    off, None when it says nothing. An unrecognised value turns it off and is
    reported, rather than resolving to "on"."""
    raw = os.environ.get(ENV_SWITCH)
    if raw is None or raw.strip().lower() == "on":
        return None
    if raw.strip().lower() != "off":
        raise ValueError(f"{ENV_SWITCH}={raw!r} is neither 'on' nor 'off'; not recording")
    return False


def is_allowed(cwd: str, roots: list[str]) -> bool:
    if not cwd:
        return False
    # Deferred import: only a shadow that is on compares directories.
    from pathlib import Path

    here = Path(cwd).resolve()
    return any(here == Path(r) or Path(r) in here.parents for r in roots)


def recording(payload: dict[str, Any]) -> bool:
    """The three switches, cheapest first. A ``ValueError`` from an
    unrecognised session switch reaches the hook's own guard, which logs it."""
    if session_switch() is False:
        return False
    if not os.path.exists(_allow_file()):
        return False
    current = settings()
    if not current.enabled:
        return False
    return is_allowed(str(payload.get("cwd") or ""), list(current.roots))
