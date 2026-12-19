"""The device tokens this machine received at its password logins (docs/adr/0127).

A token says this client signed in to that account before, so the server
counts its failed attempts apart from the address's and an attacker who fills
the address's count does not slow this machine down. One per server and
address, in the state directory, readable by the user alone: the token grants
nothing without the password, and is still nobody else's to read.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from mycelium_cli.config import state_dir


def _path() -> Path:
    return state_dir() / "device-tokens.json"


def _key(base_url: str, email: str) -> str:
    return f"{base_url.rstrip('/')} {email.strip().lower()}"


def _load() -> dict[str, str]:
    try:
        data = json.loads(_path().read_text())
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {k: v for k, v in data.items() if isinstance(k, str) and isinstance(v, str)}


def get(base_url: str, email: str) -> str | None:
    return _load().get(_key(base_url, email))


def put(base_url: str, email: str, token: str) -> None:
    tokens = _load()
    tokens[_key(base_url, email)] = token
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        json.dump(tokens, fh, sort_keys=True)
    os.replace(tmp, path)


__all__ = ["get", "put"]
