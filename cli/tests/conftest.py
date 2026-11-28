"""Every CLI test starts from a shell joined to no agent session.

A shell joined to one exports the session key, and ``worker open`` sends
it. A suite run from such a shell read it, and an assertion on that
command's payload failed only there. A test that needs a key sets it.
"""

from __future__ import annotations

import pytest

from mycelium_cli.cmds import worker as worker_cmd


@pytest.fixture(autouse=True)
def _a_shell_joined_to_no_session(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(worker_cmd.SESSION_KEY_VAR, raising=False)
