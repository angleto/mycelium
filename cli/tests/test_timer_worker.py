"""Which worker ``mycelium timer`` times as (docs/adr/0083, docs/adr/0084).

In the shell the person unlocked the CLI is the person, whose timer belongs
to no worker, and the server refuses one from a person. Anywhere else it is
an agent, which the server refuses without one: the CLI says so before the
call, with the two ways out.
"""

from __future__ import annotations

import pytest

from mycelium_cli.cmds import timer
from mycelium_cli.cmds import worker as worker_cmd
from mycelium_cli.http import CLIError

# A literal, not uuid4(): the value names the parametrized cases, and every
# xdist worker must collect the same names or the run stops at collection.
W = "0b3f6c2e-9a41-4d7e-8c55-2f1e7a9d4b60"


@pytest.mark.parametrize(
    ("person", "env", "flag", "expected"),
    [
        (True, W, None, None),  # the person's shell sends no worker, even with one set
        (False, W, None, W),
        (False, None, W, W),
    ],
)
def test_the_person_times_as_themselves_and_an_agent_as_its_worker(
    monkeypatch: pytest.MonkeyPatch,
    person: bool,
    env: str | None,
    flag: str | None,
    expected: str | None,
) -> None:
    monkeypatch.setattr(timer, "acts_as_person", lambda: person)
    if env is None:
        monkeypatch.delenv(worker_cmd.ENV_VAR, raising=False)
    else:
        monkeypatch.setenv(worker_cmd.ENV_VAR, env)
    assert timer._as_worker(flag) == expected


def test_an_agent_shell_without_a_worker_is_told_both_ways_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timer, "acts_as_person", lambda: False)
    monkeypatch.delenv(worker_cmd.ENV_VAR, raising=False)
    with pytest.raises(CLIError) as refused:
        timer._as_worker(None)
    hint = refused.value.hint or ""
    assert "mycelium auth unlock" in hint
    assert "mycelium worker open" in hint
