"""The session a person unlocks a terminal with (docs/adr/0084).

The token ``mycelium auth login`` stores is an agent's: the session hooks,
the relay and every agent that runs ``mycelium`` call with it. A person who
types in a terminal is not an agent, and ``mycelium auth unlock`` lets them
say so: their password (and TOTP) opens a person session the server ends
``terminal_session_max_seconds`` after the unlock.

The session belongs to the shell it was unlocked in. A command uses it only
when it has a controlling terminal, runs in that shell's session, and is
that shell's own child. Measured through a pty: what a person types, piped
or inside ``$(...)``, is the shell's child; a command a harness runs is one
process further down, even when the harness was started from the same
shell; a Claude Code agent's shell has no controlling terminal at all.
Everything else keeps the agent token.

This keeps apart a person and an agent that is not pretending to be one.
Against an agent that reads this directory and calls the API itself the
boundary is the OS (a sandbox that denies the read); the server's deadline
bounds what a copy is worth.
"""

from __future__ import annotations

import base64
import contextlib
import datetime as dt
import json
import os
from collections.abc import Iterator
from dataclasses import asdict, dataclass
from pathlib import Path

import httpx

from mycelium_cli.config import config_dir
from mycelium_cli.http import anon_client, error_code
from mycelium_cli.ui import warn

# An access token this close to its expiry is refreshed before use, so a
# command never starts on a token that dies in flight.
_REFRESH_MARGIN = dt.timedelta(seconds=60)


@dataclass(slots=True)
class Unlocked:
    token: str
    refresh_token: str
    deadline: str
    base_url: str
    workspace_id: str | None
    email: str | None

    @property
    def ends_at(self) -> dt.datetime:
        return dt.datetime.fromisoformat(self.deadline)


def directory() -> Path:
    return config_dir() / "terminal"


def shell() -> tuple[int, int] | None:
    """``(session id, parent pid)`` of this process when it has a controlling
    terminal, else None. On a platform without sessions (Windows) there is
    no terminal to unlock, and the CLI acts as the agent."""
    if not hasattr(os, "getsid"):
        return None
    try:
        fd = os.open("/dev/tty", os.O_RDONLY)
    except OSError:
        return None
    os.close(fd)
    return os.getsid(0), os.getppid()


def _path(profile: str, key: tuple[int, int]) -> Path:
    return directory() / f"{profile}.{key[0]}.{key[1]}.json"


@contextlib.contextmanager
def _locked() -> Iterator[None]:
    """One lock for the directory. A refresh token is single-use and the
    server revokes the whole family when one is presented twice, so two
    commands started together in one shell must not both refresh."""
    import fcntl  # POSIX only, and only reached where ``shell()`` found one.

    directory().mkdir(parents=True, exist_ok=True, mode=0o700)
    with (directory() / ".lock").open("a") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def _read(path: Path) -> Unlocked | None:
    try:
        return Unlocked(**json.loads(path.read_text()))
    except (OSError, ValueError, TypeError):
        return None


def _write(path: Path, u: Unlocked) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        json.dump(asdict(u), fh)
    os.replace(tmp, path)


def _ended(path: Path, why: str) -> None:
    path.unlink(missing_ok=True)
    warn(f"{why}; this shell now acts with the agent token. Run: mycelium auth unlock")


def save(profile: str, u: Unlocked) -> Path:
    """Store ``u`` for the shell this command was typed in. Called by
    ``auth unlock``, whose own parent is that shell."""
    key = shell()
    if key is None:
        raise RuntimeError("no controlling terminal")
    path = _path(profile, key)
    now = dt.datetime.now(dt.UTC)
    with _locked():
        # The shells that closed left their files behind; none is worth
        # anything past its deadline.
        for other in directory().glob("*.json"):
            old = _read(other)
            if old is None or old.ends_at <= now:
                other.unlink(missing_ok=True)
        _write(path, u)
    return path


def current(profile: str) -> tuple[Path, Unlocked] | None:
    """This shell's session, when it has one that has not ended."""
    key = shell()
    if key is None:
        return None
    path = _path(profile, key)
    u = _read(path)
    if u is None:
        return None
    if u.ends_at <= dt.datetime.now(dt.UTC):
        _ended(path, f"this shell's session ended at {u.ends_at:%H:%M}")
        return None
    return path, u


def _expires(token: str) -> dt.datetime:
    """The access token's expiry, read without checking it: the server
    checks it, and the CLI only needs to know when to refresh."""
    try:
        payload = token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        return dt.datetime.fromtimestamp(int(claims["exp"]), tz=dt.UTC)
    except (IndexError, KeyError, ValueError, TypeError):
        return dt.datetime.min.replace(tzinfo=dt.UTC)


def _usable(token: str, refused: str | None) -> bool:
    return token != refused and _expires(token) > dt.datetime.now(dt.UTC) + _REFRESH_MARGIN


def access(path: Path, u: Unlocked, *, refused: str | None = None) -> str | None:
    """A usable access token for this shell's session, refreshed under the
    lock when it is about to expire, or when it is ``refused``, the one the
    server just turned down (docs/adr/0137). None when the session has
    ended: the server refused the refresh (a lock elsewhere, a password
    reset, the deadline), which it says with a code. A server that restarts
    or is busy, and a proxy that answers for it, end nothing: any answer but
    200 did, and the commands after it acted with the agent token."""
    if _usable(u.token, refused):
        return u.token
    with _locked():
        # Another command may have refreshed while this one waited.
        latest = _read(path)
        if latest is None:
            return None
        if _usable(latest.token, refused):
            return latest.token
        try:
            with anon_client(latest.base_url) as c:
                resp = c.post("/auth/refresh", json={"refresh_token": latest.refresh_token})
        except httpx.HTTPError:
            return latest.token  # unreachable: the command reports it
        if resp.status_code == 429 or resp.status_code >= 500:
            return latest.token
        if resp.status_code != 200:
            if error_code(resp) is None:
                return latest.token
            _ended(path, "this shell's session was ended by the server")
            return None
        body = resp.json()
        latest.token = str(body["token"])
        latest.refresh_token = str(body["refresh_token"])
        _write(path, latest)
        return latest.token


def remove(path: Path) -> None:
    with _locked():
        path.unlink(missing_ok=True)


__all__ = ["Unlocked", "access", "current", "directory", "remove", "save", "shell"]
