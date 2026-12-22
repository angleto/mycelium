"""Attacks of the check of round 7 of task 5f5e8241 on the row of
``tasks.decide_and_close``.

Each case is proposed, read as the list and the page show it, confirmed as
the person, and what the database then holds is compared with the words:
two closes that differ only in their state, a title carrying control and
reordering characters, more than ten items, both languages.

Observed failing on dce3f7dd with act_words.ITEMS_SAID emptied, 2026-12-22:
9 of 9.
"""

from __future__ import annotations

import os
import uuid

import pytest
import sqlalchemy as sa
from test_acts_do_what_they_say import (  # type: ignore[import-not-found]
    _Case,
    _version,
)
from test_decision_rows_name_their_object import (  # type: ignore[import-not-found]
    _listed,
    _titled,
)
from test_verification_record import (  # type: ignore[import-not-found]
    _embedder,
    _org,
)

__all__ = ["_embedder"]

_OP = "tasks.decide_and_close"
_IN = {"en": " in ", "it": " in "}


async def _case(lang: str) -> tuple[_Case, sa.Engine]:
    o = await _org()
    engine = sa.create_engine(os.environ["MYCELIUM_DATABASE_URL_SYNC"])
    case = _Case(o, _OP, engine, lang)
    case.write("UPDATE users SET language = :l WHERE id = :u", l=lang, u=o.user)
    return case, engine


def _second_closing_state(c: _Case, name: str) -> uuid.UUID:
    """A copy of the person-decision closing state under another name, with
    its own transition from ``checking``."""
    cols = [
        r[0]
        for r in c.rows(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name = 'workflow_states' AND column_name NOT IN ('id', 'name', 'ord')"
        )
    ]
    listed = ", ".join(cols)
    new = uuid.uuid4()
    c.write(
        f"INSERT INTO workflow_states (id, name, ord, {listed}) "  # noqa: S608 (catalogue columns)
        f"SELECT :n, :name, 99, {listed} FROM workflow_states WHERE id = :w",
        n=new,
        name=name,
        w=c.o.states["wontfix"],
    )
    workflow, org = c.one("SELECT workflow_id, org_id FROM workflow_states WHERE id = :s", s=new)
    c.write(
        "INSERT INTO workflow_transitions (id, org_id, workflow_id, from_state_id, to_state_id) "
        "VALUES (gen_random_uuid(), :o, :w, :f, :t)",
        o=org,
        w=workflow,
        f=c.o.states["checking"],
        t=new,
    )
    return new


def _checking(c: _Case, tasks: list[uuid.UUID]) -> None:
    c.write("UPDATE tasks SET state_id = :s WHERE id = ANY(:t)", s=c.o.states["checking"], t=tasks)


def _close(c: _Case, task: uuid.UUID, state: uuid.UUID) -> dict[str, str | int]:
    return {
        "task_id": str(task),
        "expected_version": _version(c, "tasks", task),
        "state_id": str(state),
    }


@pytest.mark.parametrize("lang", ["en", "it"])
async def test_two_closes_differing_only_in_their_state(lang: str, _embedder: None) -> None:
    case, engine = await _case(lang)
    try:
        other = _second_closing_state(case, "abandoned")
        wontfix = case.o.states["wontfix"]
        rows: dict[uuid.UUID, str] = {}
        # A task of the same title per state: a closed task goes back only by
        # a reopen. That the same task's two closes read apart is
        # test_two_pending_closes_are_two_rows_on_the_list.
        for state in (wontfix, other):
            task = await _titled(case.o, "Port the CLI")
            _checking(case, [task])
            row, page = await case.run(
                kind="wontfix", closes=[_close(case, task, state)], reason="r"
            )
            name = case.one("SELECT name FROM workflow_states WHERE id = :s", s=state)
            stored = case.one("SELECT state_id FROM tasks WHERE id = :t", t=task)
            assert stored == state, (row, stored, state)
            item = f"“Port the CLI” (@{str(task)[:8]}){_IN[lang]}“{name}” ({str(state)[:8]})"
            assert item in row, row
            assert item in page["closes"], page
            rows[state] = row
    finally:
        engine.dispose()
    assert rows[wontfix].replace("“wontfix”", "") != rows[other].replace("“abandoned”", "")


@pytest.mark.parametrize("lang", ["en", "it"])
async def test_two_pending_closes_are_two_rows_on_the_list(lang: str, _embedder: None) -> None:
    """Proposed, not confirmed: the person's list tells them apart."""
    from test_decision_rows_name_their_object import _propose

    case, engine = await _case(lang)
    try:
        task = await _titled(case.o, "Port the CLI")
        _checking(case, [task])
        other = _second_closing_state(case, "abandoned")
        a = await _propose(
            case.o,
            _OP,
            {
                "kind": "wontfix",
                "closes": [_close(case, task, case.o.states["wontfix"])],
                "reason": "r",
            },
        )
        b = await _propose(
            case.o, _OP, {"kind": "wontfix", "closes": [_close(case, task, other)], "reason": "r"}
        )
        listed = await _listed(case.o)
    finally:
        engine.dispose()
    ra, rb = str(listed[str(a)]), str(listed[str(b)])
    assert "“wontfix”" in ra and "“abandoned”" not in ra, ra
    assert "“abandoned”" in rb and "“wontfix”" not in rb, rb


@pytest.mark.parametrize("lang", ["en", "it"])
async def test_a_title_with_control_characters(lang: str, _embedder: None) -> None:
    case, engine = await _case(lang)
    title = "a\x1b[31mred\x07\nline\u202eevil\u200f“q”\tend"
    try:
        task = await _titled(case.o, "x")
        case.write("UPDATE tasks SET title = :t WHERE id = :i", t=title, i=task)
        _checking(case, [task])
        row, page = await case.run(
            kind="wontfix", closes=[_close(case, task, case.o.states["wontfix"])], reason="r"
        )
        stored = case.one("SELECT state_id FROM tasks WHERE id = :t", t=task)
    finally:
        engine.dispose()
    assert stored == case.o.states["wontfix"]
    for bad in ("\x1b", "\x07", "\n", "\t", "\u202e\u0065vil\u200f“"):
        assert bad not in row, (bad, row)
        assert bad not in page["closes"], (bad, page)
    assert f"(@{str(task)[:8]})" in row, row
    assert "red" in row and "end" in row, row


@pytest.mark.parametrize("lang", ["en", "it"])
async def test_more_than_ten_items(lang: str, _embedder: None) -> None:
    case, engine = await _case(lang)
    try:
        tasks = [await _titled(case.o, f"Task number {n:02d}") for n in range(12)]
        _checking(case, tasks)
        into = case.o.states["wontfix"]
        row, page = await case.run(
            kind="wontfix", closes=[_close(case, t, into) for t in tasks], reason="many"
        )
        stored = {
            r.id: r.state_id
            for r in case.rows("SELECT id, state_id FROM tasks WHERE id = ANY(:t)", t=tasks)
        }
        decided = case.rows(
            "SELECT x.task_id FROM person_decision_tasks x JOIN person_decisions d "
            "ON d.id = x.decision_id WHERE d.org_id = :o",
            o=case.o.org,
        )
    finally:
        engine.dispose()
    assert set(stored.values()) == {into}
    assert sorted(r.task_id for r in decided) == sorted(tasks)
    case.after(
        row,
        *(f"“Task number {n:02d}” (@{str(t)[:8]})" for n, t in enumerate(tasks)),
    )
    for n, t in enumerate(tasks):
        assert f"“Task number {n:02d}” (@{str(t)[:8]})" in page["closes"], page


async def test_a_task_of_another_workspace_is_not_named(_embedder: None) -> None:
    """A close naming a task the person cannot read: the row says its short id
    and never its title; confirming it is refused and nothing is recorded."""
    from test_decision_rows_name_their_object import _propose

    case, engine = await _case("en")
    other = await _org()
    try:
        theirs = await _titled(other, "Their secret plan")
        mine = await _titled(case.o, "Mine")
        _checking(case, [mine])
        into = case.o.states["wontfix"]
        closes = [
            _close(case, mine, into),
            {"task_id": str(theirs), "expected_version": 1, "state_id": str(into)},
        ]
        try:
            asked = await _propose(
                case.o, _OP, {"kind": "wontfix", "closes": closes, "reason": "r"}
            )
        except Exception as e:
            pytest.fail(f"refused at the proposal, which is fine but untested here: {e!r}")
        shown = await case.person("decisions.show", {"decision_id": str(asked)})
        said = str(shown)
        assert "Their secret plan" not in said, said
        assert f"@{str(theirs)[:8]}" in said or str(theirs)[:8] in said, said
        option = next(x for x in shown["options"] if x["act"])
        with pytest.raises(Exception):  # noqa: B017 (any refusal)
            await case.person(
                "decisions.answer",
                {"decision_id": str(asked), "digest": shown["digest"], "key": option["key"]},
            )
        assert (
            case.one("SELECT state_id FROM tasks WHERE id = :t", t=mine)
            == case.o.states["checking"]
        )
        assert case.rows("SELECT 1 FROM person_decisions WHERE org_id = :o", o=case.o.org) == []
    finally:
        engine.dispose()
