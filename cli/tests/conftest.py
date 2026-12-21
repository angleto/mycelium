"""Every CLI test starts from a shell joined to no agent session.

A shell joined to one exports the session key, and ``worker open`` sends
it. A suite run from such a shell read it, and an assertion on that
command's payload failed only there. A test that needs a key sets it.

``live`` is the real server for the tests in which the launcher redeems a
reset's order (reset_server.py): it needs the test database, as the core
suite does.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from cli.tests.reset_server import LiveServer

from mycelium_cli.cmds import worker as worker_cmd


@pytest.fixture(autouse=True)
def _a_shell_joined_to_no_session(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(worker_cmd.SESSION_KEY_VAR, raising=False)


@pytest.fixture(scope="session")
def live() -> Iterator[LiveServer]:
    """The real server the launcher redeems orders with (docs/adr/0119
    section 5), for the tests that need one: started on first use, once
    per test process."""
    server = LiveServer()
    yield server
    server.close()
