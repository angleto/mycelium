"""The list of what a task's context left out is held to its share of the
budget by construction, whatever it holds (task 0fa73a5c, round 5).

The fourth check of the task measured a take whose list had one line of its
own kind for each of 300 notes a credential could not read: no line could
stand for the others, and the last resort gave the list whatever it cost
(16,892 tokens of 8,000). These tests compose the list from pieces made up
here, with no database, in every section at once, with rows from none to
thousands, each line of a kind of its own, titles and texts long and not
ASCII, at budgets from the least the module admits to the default. Each
asserts the bound in the unit it is spent in.

Observed against the assembly of f4de50aa, restored into this tree (the
``_fit`` with its ``shortest`` fallback and ``_room`` without the floor):
``test_the_list_is_held_to_its_share_whatever_it_holds`` fails at 300
fixed lines a section and every budget (list 5,846 tokens of a 250 share
at 500), and at 100 lines a section with the default budget. See the
round's commit message for the run.
"""

from __future__ import annotations

import datetime as dt
import math
import uuid

import pytest

from mycelium_core.i18n import MessageCode, render
from mycelium_core.models.task import Task
from mycelium_core.services import task_context as svc
from mycelium_core.services.billing import BYTES_PER_TOKEN, estimate_tokens
from mycelium_core.services.quoting import SHORT_MAX_CHARS, short
from mycelium_core.services.task_context import ContextSection, LeftOut
from mycelium_core.text_window import TextKind

LOCALES = ("en", "it")
# A title at the most a short field quotes, in characters whose escape is
# longest on the wire (six bytes each, twelve for an emoji).
WIDE = ("漢字かな한글\U0001f344" * SHORT_MAX_CHARS)[: SHORT_MAX_CHARS + 20]
NOW = dt.datetime(2026, 12, 22, tzinfo=dt.UTC)


def _task(title: str = WIDE) -> Task:
    return Task(id=uuid.uuid4(), title=title)


def _reader(locale: str) -> svc._Reader:
    return svc._Reader(worker_id=None, checking=False, locale=locale, scopes=None)


def _draft(task: Task, rows: int, shape: str) -> svc._Draft:
    """``rows`` of each kind ``shape`` names, in every section it can:

    - ``fixed``: lines decided before the budget, each its own call, in
      every section (the shape of the fourth check, everywhere);
    - ``pieces``: incoming handoffs with long messages and notes, a
      send-back with as many comments, each with a cursor, a description
      past the budget;
    - ``mixed``: both.
    """
    d = svc._Draft(calls=svc._section_calls(task))
    if shape in ("fixed", "mixed"):
        reasons = list(LeftOut)
        for section in ContextSection:
            for i in range(rows):
                d.leave(
                    section,
                    reasons[i % len(reasons)],
                    f"get_note(note_id='{uuid.uuid4()}', about={short(WIDE)})",
                )
    if shape in ("pieces", "mixed"):
        t = task.id
        d.pieces.append(
            svc._Piece(
                ContextSection.description,
                "What the task asks for",
                quotes=[
                    svc._Quote(
                        "perché 漢字 \U0001f344\n" * 4_000,
                        "description",
                        source=(TextKind.task, str(t)),
                    )
                ],
                ask=f"get_task(task_id='{t}', full_description=True)",
            )
        )
        d.pieces.append(
            svc._Piece(
                ContextSection.send_back,
                "The last check sent this work back",
                ["Your notes may be out of date."],
                [
                    svc._Quote(
                        f"reason {i}: " + "già 漢字 \U0001f344 " * 30,
                        "comment",
                        WIDE,
                        NOW,
                        source=(TextKind.comment, str(uuid.uuid4())),
                        rest=("comments", f"list_comments(task_id='{t}', cursor='{i:040d}')"),
                    )
                    for i in range(rows)
                ],
                ask=d.calls[ContextSection.send_back],
                max_tokens=None,
            )
        )
        for i in range(rows):
            d.pieces.append(
                svc._Piece(
                    ContextSection.incoming,
                    f"Handed over by a finished task: {short(WIDE)}",
                    quotes=[
                        svc._Quote(f"message {i} " + "così 漢字 " * 50, "message", None, NOW),
                        svc._Quote("nota \U0001f344 " * 400, "work note", None, NOW),
                    ],
                    ask=f"get_note(note_id='{uuid.uuid4()}')",
                    rest=d.calls[ContextSection.incoming],
                    max_tokens=svc._INCOMING_MAX_TOKENS,
                    incoming_id=uuid.uuid4(),
                )
            )
    return d


def _list_tokens(context: svc.TaskContext, locale: str) -> int:
    """What the list costs as the answer carries it beside the text, and as
    lines written into one text: the longer, as the budget charges it."""
    if not context.omitted:
        return 0
    head = f"\n\n## {render(MessageCode.TASK_CONTEXT_LEFT_OUT, locale)}\n\n"
    beside = svc._wire(
        head + render(MessageCode.TASK_CONTEXT_LEFT_BESIDE, locale, count=len(context.omitted))
    ) + sum(svc._wire(o.model_dump(mode="json")) + 1 for o in context.omitted)
    lines = context.one_text()[context.one_text().index(head) :]
    return math.ceil(max(beside, svc._wire(lines)) / BYTES_PER_TOKEN) + 1


def test_every_section_has_a_call_and_its_length_does_not_follow_the_task() -> None:
    task = _task()
    calls = svc._section_calls(task)
    assert set(calls) == set(ContextSection)
    # The longest is the memory search with its title cut; a uuid is 36.
    longest = max(svc._wire(c) for c in calls.values())
    print(f"longest section call {longest} bytes")
    assert longest <= 400, longest


@pytest.mark.parametrize("locale", LOCALES)
@pytest.mark.parametrize("decided", [False, True])
@pytest.mark.parametrize("section", list(ContextSection))
def test_the_shortest_list_fits_half_the_least_budget(
    locale: str, section: ContextSection, decided: bool
) -> None:
    """One line for everything, whichever section comes first, with a count
    of ten million: within half of ``MIN_BUDGET_TOKENS``, and with the
    opening sentence within all of it. A decision against the task is named
    before that section and does not hide it."""
    task = _task()
    d = svc._Draft(calls=svc._section_calls(task))
    made = svc._Assembly(d, _reader(locale), task=task, budget=svc.MIN_BUDGET_TOKENS)

    def left(section: ContextSection) -> svc._Entry:
        return svc._Entry(
            svc.ContextOmission(section=section, reason=LeftOut.budget, ask="x"), "x", "x"
        )

    rows = 10_000 if decided else 10_000_000  # The digits of the count, and a loop over them.
    raw = [left(section)] * rows
    if decided:
        raw[0] = left(ContextSection.decision)
    shortest = made._for_all(raw)
    cost = made._cost(shortest)
    intro = estimate_tokens(made._body())
    print(f"{locale} {section} decided {decided}: one line {cost} tokens, intro {intro}")
    named = shortest[0].omission.ask or ""
    assert d.calls[section] in named
    assert (d.calls[ContextSection.decision] in named) == (
        decided or section is ContextSection.decision
    )
    assert len(shortest) == 1 and shortest[0].omission.count == rows
    assert cost <= svc.MIN_BUDGET_TOKENS // svc._LIST_SHARE
    assert intro + cost <= svc.MIN_BUDGET_TOKENS


def test_the_setting_admits_no_budget_below_the_least() -> None:
    from mycelium_core.config import Settings

    metadata = Settings.model_fields["task_context_budget_tokens"].metadata
    floor = next(m.ge for m in metadata if hasattr(m, "ge"))
    assert floor >= svc.MIN_BUDGET_TOKENS


async def test_a_budget_below_the_least_is_refused() -> None:
    with pytest.raises(ValueError):
        await svc.compose_task_context(
            None,  # type: ignore[arg-type]
            org_id=uuid.uuid4(),
            actor_id=uuid.uuid4(),
            task_id=uuid.uuid4(),
            budget_tokens=svc.MIN_BUDGET_TOKENS - 1,
        )


@pytest.mark.parametrize("locale", LOCALES)
@pytest.mark.parametrize("shape", ["fixed", "pieces", "mixed"])
@pytest.mark.parametrize("rows", [0, 1, 100, 300, 3000])
@pytest.mark.parametrize("budget", [svc.MIN_BUDGET_TOKENS, 1_000, 3_000, 8_000])
def test_the_list_is_held_to_its_share_whatever_it_holds(
    budget: int, rows: int, shape: str, locale: str
) -> None:
    """The context within its budget, the list within its share, in both of
    its forms, and every section that left something out still named: by a
    line of its own, or counted by the one line that stands for all."""
    if shape != "fixed" and rows == 3000 and budget != 8_000:
        pytest.skip("the pieces at 3000 rows are measured at the default budget")
    task = _task()
    draft = _draft(task, rows, shape)
    reader = _reader(locale)
    context, _given = svc._assemble(draft, reader, task=task, budget=budget, next_step=None)
    listed = _list_tokens(context, locale)
    wire = len(context.model_dump_json().encode())
    print(
        f"budget {budget} rows {rows} {shape} {locale}: tokens {context.tokens}, list "
        f"{listed} of {budget // svc._LIST_SHARE}, {len(context.omitted)} lines, wire {wire} "
        f"of {context.wire_bound()}"
    )
    assert context.tokens <= budget
    assert listed <= budget // svc._LIST_SHARE
    assert estimate_tokens(context.one_text()) <= budget
    assert wire <= context.wire_bound()
    # Nothing out of reach: each section left out somewhere is named, or the
    # one line for all counts it.
    alone = [o for o in context.omitted if o.reason is LeftOut.listed_all]
    if budget >= 8_000:
        # One line a section fits half the default budget, and the text
        # does not shorten the list past what its half holds.
        assert not alone, context.omitted
    if alone:
        assert len(context.omitted) == 1
        assert alone[0].count is not None and alone[0].count > 0
    else:
        made = svc._Assembly(draft, _reader(locale), task=task, budget=budget)
        wanted = {e.omission.section for e in made._raw()}
        assert {o.section for o in context.omitted} == wanted


@pytest.mark.parametrize("locale", LOCALES)
def test_one_line_a_section_fits_half_the_default_budget(locale: str) -> None:
    """The step before the one line for all, at its longest: every section
    one line, each with the longest call it can have (a stray handoff's two
    calls, what a handoff was written on, the incoming messages and their
    notes, a parent's, the memory search with its title cut) and a count of
    ten million. The default budget's half holds it, so a take at the default
    never comes to the one line for all."""
    from mycelium_core.config import Settings

    task = _task()
    d = svc._Draft(calls=svc._section_calls(task))
    t = uuid.uuid4()
    d.calls[ContextSection.handoff] += f", get_note_part(part_id='{t}')"
    d.calls[ContextSection.notes] = (
        f"get_note_revision(note_id='{t}', revision_id='{t}'), "
        f"task_handoff_get(task_id='{t}'), memory_get_blob(blob_id=<each of its memory_ids>)"
    )
    d.calls[ContextSection.incoming] += ", get_note(note_id=<each artifact_note_id of them>)"
    d.calls[ContextSection.parent] = f"get_task(task_id='{t}', full_description=True)"
    made = svc._Assembly(d, _reader(locale), task=task, budget=8_000)
    index: list[svc._Entry] = []
    for section in ContextSection:
        one = svc._Entry(
            svc.ContextOmission(section=section, reason=LeftOut.budget, ask="x"), "x", "x"
        )
        index = made._for_section([*index, one], section, 10_000_000)
    cost = made._cost(index)
    default = Settings.model_fields["task_context_budget_tokens"].default
    print(f"{locale}: one line a section, {len(index)} lines, {cost} tokens")
    assert len(index) == len(ContextSection)
    assert cost <= default // svc._LIST_SHARE
