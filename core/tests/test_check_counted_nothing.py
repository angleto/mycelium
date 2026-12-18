"""A check that examined nothing never closes the work (task 24fd10b4).

Close.sym, ``ZERO_COUNT_NEVER_CLOSES``: a close carrying one acceptance
command that examined nothing is refused, wherever the command sits in the
report, whoever closes; ``NOTHING_RAN_NEVER_CLOSES``: the same for a test
runner whose exit code says that no test ran (pytest's 5, "no tests ran"),
whatever count the checker declared or left out; ``COUNTED_MAY_CLOSE`` and
``ALL_GREEN``: the guard refuses nothing else, so commands that examined
something, or count nothing, still close.

Against the real engine, through ``tasks.set_state``, the one path every
surface's move goes through. Each refusal was observed failing with the
guard in ``verifications.check_report`` switched off (2026-12-18, seven
tests): the close was accepted and recorded.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from _fake_embedder import FakeEmbedder
from test_verification_record import (  # type: ignore[import-not-found]
    AGENT,
    PERSON,
    REPORT,
    _org,
)

from mycelium_core.embedder import set_embedder_override
from mycelium_core.errors import DomainError
from mycelium_core.i18n import MessageCode, render
from mycelium_core.models.verification import FailureCause
from mycelium_core.operations.verification import CheckOut
from mycelium_core.services.economics import Economic
from mycelium_core.services.verifications import (
    AcceptanceCommand,
    Attack,
    AttackKind,
    CheckReport,
    counted_nothing,
)

SHA = "0123456789abcdef0123456789abcdef01234567"


@pytest.fixture
def _embedder() -> Iterator[None]:
    set_embedder_override(FakeEmbedder)
    try:
        yield
    finally:
        set_embedder_override(None)


def _report(*commands: AcceptanceCommand) -> CheckReport:
    return CheckReport(sha=SHA, commands=list(commands))


async def _checker_holds_the_station(o: Any) -> tuple[uuid.UUID, uuid.UUID]:
    """A task an author handed into the station, held by another worker."""
    task_id = await o.task()
    author = await o.worker("author", model="model-a")
    checker = await o.worker("checker", model="model-b")
    await o.author_hands_in(task_id, author)
    await o.take(task_id, checker)
    return task_id, checker


# ----- the claim, through the service -------------------------------------


@pytest.mark.parametrize("position", [0, 1, 2])
async def test_a_close_on_a_command_that_counted_zero_is_refused(
    _embedder: None, position: int
) -> None:
    """Close.sym, ``ZERO_COUNT_NEVER_CLOSES``: a command with checked_count
    0, first, in the middle or last among commands that examined
    something, refuses the close with its own code, and nothing is
    recorded; the task stays in the station. Wherever it sits, because the
    guard reads every command (``GREEN_ALL``)."""
    o = await _org()
    task_id, checker = await _checker_holds_the_station(o)
    commands = [
        AcceptanceCommand(command="pytest core/tests", exit_code=0, checked_count=412),
        AcceptanceCommand(command="ruff check .", exit_code=0, checked_count=950),
    ]
    zero = AcceptanceCommand(command="pytest -k nothing_matches", exit_code=0, checked_count=0)
    commands.insert(position, zero)
    with pytest.raises(DomainError) as exc:
        await o.move(AGENT, task_id, "closed", checker, report=_report(*commands))
    assert exc.value.code == MessageCode.TASK_CHECK_COUNTED_NOTHING
    assert exc.value.params == {"position": position + 1, "command": zero.command}
    assert await o.checks(task_id) == []
    # The same check, run on what it is meant to check, closes.
    commands[position] = AcceptanceCommand(
        command="pytest -k the_claim", exit_code=0, checked_count=3
    )
    await o.move(AGENT, task_id, "closed", checker, report=_report(*commands))
    [row] = await o.checks(task_id)
    assert row.outcome == "done"


async def test_a_pytest_that_ran_no_test_is_refused_as_a_close(_embedder: None) -> None:
    """Close.sym, ``NOTHING_RAN_NEVER_CLOSES``: pytest answering "no tests
    ran" exits 5, and a close carrying it is refused whether the checker
    declared no count, or declared one the exit code contradicts."""
    o = await _org()
    task_id, checker = await _checker_holds_the_station(o)
    for cmd in (
        AcceptanceCommand(command=".venv/bin/pytest core/tests/test_gone.py", exit_code=5),
        AcceptanceCommand(command="uv run python -m pytest -k gone", exit_code=5),
        AcceptanceCommand(command="python -m unittest discover", exit_code=5, checked_count=7),
    ):
        with pytest.raises(DomainError) as exc:
            await o.move(AGENT, task_id, "closed", checker, report=_report(cmd))
        assert exc.value.code == MessageCode.TASK_CHECK_COUNTED_NOTHING, cmd
    assert await o.checks(task_id) == []


async def test_a_close_on_commands_that_examined_something_is_recorded_with_their_counts(
    _embedder: None,
) -> None:
    """Close.sym, ``COUNTED_MAY_CLOSE`` and ``ALL_GREEN``: commands that
    examined something, and commands that count nothing (no checked_count,
    as every command recorded before it existed), close; the counts are
    recorded as said and read back through the one projection every
    surface returns (``CheckOut``). A command that exits other than 0 on a
    close is an attack expecting that exit (``EXPECTED_RED_ATTACK_CLOSES``,
    docs/adr/0124), and its count is recorded the same way."""
    o = await _org()
    task_id, checker = await _checker_holds_the_station(o)
    report = _report(
        AcceptanceCommand(command="pytest core/tests", exit_code=0, checked_count=412),
        AcceptanceCommand(command="git merge-base --is-ancestor a b", exit_code=0),
    ).model_copy(
        update={
            "attacks": [
                # Not a runner that signals "no tests ran": grep exits 1 on no
                # hit, and the files it searched are what it examined.
                Attack(
                    kind=AttackKind.absence,
                    command="grep -rn pytest docs",
                    expected_exit=1,
                    exit_code=1,
                    checked_count=120,
                ),
                # pytest's 5 is "no tests ran"; any other exit code of it is not.
                Attack(
                    kind=AttackKind.perturbation,
                    command="pytest -x core/tests",
                    expected_exit=1,
                    exit_code=1,
                ),
            ]
        }
    )
    await o.move(AGENT, task_id, "closed", checker, report=report)
    [row] = await o.checks(task_id)
    assert row.outcome == "done"
    assert [c.get("checked_count") for c in row.commands] == [412, None]
    assert [a.get("checked_count") for a in row.attacks] == [120, None]
    out = CheckOut(
        **{f: getattr(row, f) for f in CheckOut.model_fields if not f.startswith("cost_")},
        cost_tokens=Economic.of(None, row.cost_tokens),
        cost_credits=Economic.of(None, row.cost_credits),
    )
    assert [c.checked_count for c in out.commands] == [412, None]
    assert [a.checked_count for a in out.attacks] == [120, None]


async def test_a_send_back_may_carry_a_check_that_examined_nothing(_embedder: None) -> None:
    """The failure is reported, not refused: a check that examined nothing
    is a reason to send the work back."""
    o = await _org()
    task_id, checker = await _checker_holds_the_station(o)
    report = CheckReport(
        sha=SHA,
        cause=FailureCause.gate,
        commands=[AcceptanceCommand(command="pytest core/tests", exit_code=5, checked_count=0)],
    )
    await o.move(AGENT, task_id, "working", checker, report=report)
    [row] = await o.checks(task_id)
    assert (row.outcome, row.commands[0]["checked_count"]) == ("todo", 0)


async def test_a_person_does_not_close_on_a_check_that_examined_nothing(_embedder: None) -> None:
    """Whoever closes: the claim is about the record of a pass, not about
    who wrote it."""
    o = await _org()
    task_id = await o.task()
    author = await o.worker("author")
    await o.author_hands_in(task_id, author)
    zero = AcceptanceCommand(command="pytest", exit_code=0, checked_count=0)
    with pytest.raises(DomainError) as exc:
        await o.move(PERSON, task_id, "closed", report=_report(zero))
    assert exc.value.code == MessageCode.TASK_CHECK_COUNTED_NOTHING
    assert await o.checks(task_id) == []


@pytest.mark.parametrize("into", ["duplicate", "wontfix"])
async def test_no_closing_state_takes_a_check_that_examined_nothing(
    _embedder: None, into: str
) -> None:
    """Every state that closes work, not only done: the refusal comes before
    what the state asks beyond the check (a duplicate, a decision)."""
    o = await _org()
    task_id, checker = await _checker_holds_the_station(o)
    zero = AcceptanceCommand(command="pytest", exit_code=5)
    with pytest.raises(DomainError) as exc:
        await o.move(AGENT, task_id, into, checker, report=_report(zero))
    assert exc.value.code == MessageCode.TASK_CHECK_COUNTED_NOTHING


# ----- the predicate and its wording --------------------------------------


@pytest.mark.parametrize(
    ("command", "exit_code", "count", "nothing"),
    [
        ("pytest core/tests", 0, 0, True),
        ("pytest core/tests", 5, None, True),
        ("/abs/.venv/bin/pytest -q", 5, None, True),
        ("py.test", 5, None, True),
        ("python -m unittest discover", 5, None, True),
        ("pytest core/tests", 5, 3, True),
        ("pytest core/tests", 0, None, False),
        ("pytest core/tests", 1, None, False),
        ("pytest core/tests", 0, 1, False),
        ("pytest-cov report", 5, None, False),
        ("make test", 5, None, False),
        ("cargo test", 0, 0, True),
        ("cargo test", 0, None, False),
    ],
)
def test_what_examined_nothing_is_one_predicate(
    command: str, exit_code: int, count: int | None, nothing: bool
) -> None:
    """``counted_nothing`` is ``NOTHING`` of Close.sym: a count of zero, or a
    runner's own "nothing ran" exit code. ``cargo test`` exits 0 on an
    empty selection, so only its count says it."""
    cmd = AcceptanceCommand(command=command, exit_code=exit_code, checked_count=count)
    assert counted_nothing(cmd) is nothing


def test_a_negative_count_is_refused_by_the_schema() -> None:
    with pytest.raises(ValueError):
        AcceptanceCommand(command="pytest", exit_code=0, checked_count=-1)


@pytest.mark.parametrize("locale", ["en", "it"])
def test_the_refusal_names_the_command_in_every_locale(locale: str) -> None:
    text = render(
        MessageCode.TASK_CHECK_COUNTED_NOTHING, locale, position=2, command="pytest -k gone"
    )
    assert "2" in text and "pytest -k gone" in text and "checked_count" in text


def test_a_report_without_counts_reads_as_before() -> None:
    """A command recorded before checked_count existed has no such key, and
    reads as one that counts nothing."""
    assert REPORT.commands[0].checked_count is None
    old = AcceptanceCommand.model_validate({"command": "make test", "exit_code": 0})
    assert old.checked_count is None and not counted_nothing(old)
