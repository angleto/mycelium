"""A close refused for a part its report leaves out is told the name of that
part, in every language of the catalogue (task c1284cd8).

Seen failing on 21a98664: the refusal for the assertions pointed at
``task_contract_get`` and named no field, the one for the base report spelled
out twenty other reasons and said "the base tests rerun", and none said that a
command is reported by ``exit_code`` and a judgment by ``outcome``.
"""

from __future__ import annotations

import pytest
from test_task_contract import (  # type: ignore[import-not-found]
    AGENT,
    BASE,
    ONE_PASSES,
    PERSON,
    _org,
)

from mycelium_core.errors import DomainError
from mycelium_core.i18n import MessageCode, render
from mycelium_core.services.verifications import (
    AcceptanceCommand,
    AssertionResult,
    CheckReport,
)

GREEN = AcceptanceCommand(command="pytest", exit_code=0, checked_count=900)


def _sentences(error: DomainError) -> list[str]:
    """What the caller reads, in each language."""
    said = [render(error.wording or error.code, lang, **error.params) for lang in ("en", "it")]
    assert said[0] == str(error) and said[0] != said[1]
    return said


async def test_the_assertions_left_out_are_named_with_their_shape() -> None:
    o = await _org()
    author, checker = await o.worker("author"), await o.worker("checker")
    t = await o.task()
    await o.revise(PERSON, t)
    await o.handed_in(t, author)
    await o.take(AGENT, t, checker)
    one = CheckReport(assertions=[AssertionResult(number=1, exit_code=0)])
    for report, numbers in ((None, "1,2"), (one, "2")):
        with pytest.raises(DomainError) as refused:
            await o.move(AGENT, t, "closed", checker, report)
        assert refused.value.code == MessageCode.TASK_CHECK_ASSERTIONS_MISSING
        for said in _sentences(refused.value):
            assert f" {numbers} " in said
            for word in ("report.assertions", "exit_code", "outcome"):
                assert word in said


@pytest.mark.parametrize(
    "given",
    [
        {},
        {"sha": "abcdef12345"},
        {"sha": "abcdef12345", "base_tests": [GREEN]},
        {"base_tests": [GREEN], "changed_paths": ["core/src/a.py"]},
    ],
    ids=["nothing", "sha", "sha and base tests", "all but the sha"],
)
async def test_the_part_of_the_base_report_left_out_is_named(given: dict[str, object]) -> None:
    o = await _org()
    author, checker = await o.worker("author"), await o.worker("checker")
    t = await o.task()
    await o.handed_in(t, author, base_sha=BASE)
    await o.take(AGENT, t, checker)
    with pytest.raises(DomainError) as refused:
        await o.move(AGENT, t, "closed", checker, ONE_PASSES.model_copy(update=given))
    # What a caller branches on is what it was.
    assert refused.value.code == MessageCode.TASK_CHECK_REPORT_INVALID
    assert refused.value.params["reason"] == "base_report_missing"
    left_out = [f"report.{p}" for p in ("sha", "base_tests", "changed_paths") if p not in given]
    assert refused.value.params["fields"] == ", ".join(left_out)
    for said in _sentences(refused.value):
        assert ", ".join(left_out) in said


async def test_the_criterion_left_unjudged_is_named_with_where_it_goes() -> None:
    o = await _org()
    author, checker = await o.worker("author"), await o.worker("checker")
    t = await o.task()
    await o.handed_in(t, author, base_sha=BASE)
    await o.take(AGENT, t, checker)
    base = {
        "sha": "abcdef12345",
        "base_tests": [GREEN],
        "changed_paths": ["core/src/a.py", "core/tests/test_a.py"],
    }
    with pytest.raises(DomainError) as refused:
        await o.move(AGENT, t, "closed", checker, ONE_PASSES.model_copy(update=base))
    assert refused.value.code == MessageCode.TASK_CHECK_CRITERION_UNJUDGED
    for said in _sentences(refused.value):
        assert "core/tests/test_a.py" in said and "core/src/a.py" not in said
        for word in ("report.criteria", "legitimate", "gaming"):
            assert word in said


@pytest.mark.parametrize(
    ("reason", "field"),
    [
        ("assertion_exit_missing", "exit_code"),
        ("judgment_outcome_missing", "outcome"),
        ("mutant_clean_missing", "clean"),
    ],
)
def test_an_entry_short_of_a_part_is_told_its_name(reason: str, field: str) -> None:
    for lang in ("en", "it"):
        text = render(MessageCode.TASK_CHECK_REPORT_INVALID, lang, reason=reason)
        assert field in text.split(f"{reason}: ", 1)[1].split(". ", 1)[0]
