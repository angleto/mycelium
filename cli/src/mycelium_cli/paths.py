"""Where the CLI keeps its files.

We deliberately do NOT use ``platformdirs`` (which would resolve to
``~/Library/Application Support/mycelium`` on macOS): a dotfile-friendly
``~/.config/mycelium/`` matches what ``gh``, ``aws``, ``kubectl`` and friends
use across macOS and Linux and is what a tmux-resident user expects.

``MYCELIUM_CONFIG_DIR`` overrides everything (used in tests and for ad-hoc
multi-profile setups).

Apart from ``config``, which reads and writes TOML: a hook needs the state
directory at every tool call and the configuration only when it has something
to send.
"""

from __future__ import annotations

import os
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path


def config_dir() -> Path:
    # Deferred import, here and below: a hook reads one file by its name.
    from pathlib import Path

    return Path(_dir("MYCELIUM_CONFIG_DIR", "XDG_CONFIG_HOME", ".config"))


def state_dir() -> Path:
    """Where the CLI keeps what it must remember between invocations and is
    not configuration: today, which Mycelium session each agent-host session
    opened (docs/adr/0078). ``~/.local/state/mycelium`` on both systems, for
    the reason the config lives in ``~/.config``; ``MYCELIUM_STATE_DIR``
    overrides it, for tests."""
    from pathlib import Path

    return Path(state_file())


def state_file(*names: str) -> str:
    """A path under :func:`state_dir`, for what a hook reads at every event."""
    return os.path.join(_dir("MYCELIUM_STATE_DIR", "XDG_STATE_HOME", ".local/state"), *names)


def _dir(override: str, base: str, default: str) -> str:
    if named := os.environ.get(override):
        return os.path.expanduser(named)
    under = os.environ.get(base) or os.path.join(os.path.expanduser("~"), default)
    return os.path.join(under, "mycelium")
