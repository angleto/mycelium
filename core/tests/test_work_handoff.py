"""The handoff of a task's work (docs/adr/0125): its shape, who is refused
without one, and what the next worker reads.

The refusals are asked of the services, where every surface lands; the
surfaces themselves are in ``api/tests/test_work_handoff_surfaces.py``.

Observed failing on 2026-12-18, one change at a time, in a copy of the tree:

- no ``assert_written`` in ``tasks.set_state``: the entry into the station,
  the next round, somebody else's handoff, and the REST, MCP and CLI tests;
- none in ``task_leases.release``: giving the task back, the partial handoff,
  and the same three surfaces;
- none in ``agent_workers.close_worker``: closing the worker, REST and MCP;
- the round left out of ``assert_written``: the next round;
- the worker left out of it: somebody else's handoff and the partial one;
- a person asked as a model is: both tests of a person, and the one over REST.

Observed failing on 2026-12-21 on f16e6ea5 (origin/2.6), before the task
was recorded with the handoff (task 210eddd0): each task reads its own from
a shared note (the first task read the second's part), and another task's
handoff does not let a model leave (the move into the station did not
raise).

Observed failing on 2026-12-21 on b1469025, which recorded the task in a
column a purge emptied and gave a part with none to the task linked today:
the purged owner (read and gate, written and by hand), nobody's handoff when
the other link goes (unlinked and purged), and the handoff shaped by hand
that keeps its task.

Observed failing on 2026-12-21 on 2f167276, where the first part of a note
had no creation row: the handoff typed in the task's work note, as its body
and in a part the title's autosave had left empty, and the one given as the
text of a new work note.

What happens to a part over time (edited into a handoff and out of one, put
back, moved, its links changed) is in ``test_handoff_part_rows.py``.
"""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from _fake_embedder import FakeEmbedder
from sqlalchemy import func, select, update
from test_task_close_check import (  # type: ignore[import-not-found]
    AGENT,
    PERSON,
    SENT_BACK,
    _Org,
    _org,
    as_owner,
)
from tests_helpers import handoff_body

from mycelium_core.db import tenant_session
from mycelium_core.embedder import set_embedder_override
from mycelium_core.errors import ConflictError, UnprocessableError
from mycelium_core.i18n import MessageCode, render
from mycelium_core.models.note import Note, NoteKind
from mycelium_core.models.task import Task
from mycelium_core.models.task_lease import LeaseRelease, TaskLease
from mycelium_core.models.user import User
from mycelium_core.services import agent_workers as workers_svc
from mycelium_core.services import contracts as contracts_svc
from mycelium_core.services import handoff_form
from mycelium_core.services import note_links as note_links_svc
from mycelium_core.services import note_parts as parts_svc
from mycelium_core.services import notes as notes_svc
from mycelium_core.services import task_leases as leases_svc
from mycelium_core.services import tasks as tasks_svc
from mycelium_core.services import trash as trash_svc
from mycelium_core.services import work_handoff as handoff_svc

_CLUSTER = {
    "what": "k3d cluster humus",
    "state": "stopped, index kept",
    "command": "k3d cluster list",
}


@pytest.fixture
def _embedder() -> Iterator[None]:
    set_embedder_override(FakeEmbedder)
    try:
        yield
    finally:
        set_embedder_override(None)


async def _write(
    o: _Org, task_id: uuid.UUID, worker: uuid.UUID | None, who: Any = AGENT, **said: Any
) -> handoff_svc.WorkHandoff:
    async with o.session(who, worker=worker) as s:
        return await handoff_svc.write(
            s,
            org_id=o.org,
            actor_id=o.user,
            task_id=task_id,
            handoff=handoff_form.HandoffIn.model_validate({**handoff_body("the work"), **said}),
        )


async def _latest(o: _Org, task_id: uuid.UUID) -> handoff_svc.WorkHandoff | None:
    async with o.session(PERSON) as s:
        return await handoff_svc.latest(s, org_id=o.org, task_id=task_id)


async def _pass_on(o: _Org, task_id: uuid.UUID, worker: uuid.UUID | None, who: Any = AGENT) -> None:
    """The move into the station itself, with no handoff written for it."""
    version = await o.version(task_id)
    async with o.session(who) as s:
        await tasks_svc.set_state(
            s,
            org_id=o.org,
            actor_id=o.user,
            task_id=task_id,
            expected_version=version,
            state_id=o.states["checking"],
            worker_id=worker,
        )


async def _give_back(
    o: _Org, task_id: uuid.UUID, worker: uuid.UUID | None, who: Any = AGENT
) -> None:
    async with o.session(who) as s:
        await leases_svc.release(
            s,
            org_id=o.org,
            actor_id=o.user,
            task_id=task_id,
            reason=LeaseRelease.explicit,
            worker_id=worker,
        )


async def _held(o: _Org, task_id: uuid.UUID) -> bool:
    async with o.session(PERSON) as s:
        return await leases_svc.live_lease(s, task_id=task_id) is not None


async def _in_work(o: _Org, label: str = "author") -> tuple[uuid.UUID, uuid.UUID]:
    task_id, worker = await o.task(), await o.worker(label)
    await o.move(PERSON, task_id, "working")
    await o.take(AGENT, task_id, worker)
    return task_id, worker


# --- the shape ---------------------------------------------------------------


def _said(**over: Any) -> handoff_form.HandoffIn:
    return handoff_form.HandoffIn.model_validate(
        {
            "done": [
                {
                    "what": "the gate",
                    "sha": "6314aadc",
                    "command": "pytest -q",
                    "exit_code": 0,
                    "assertion": 2,
                }
            ],
            "remaining": "merge it",
            "decided": "no table",
            "doubts": "the round",
            "outside": [_CLUSTER],
            **over,
        }
    )


@pytest.mark.parametrize("locale", ["en", "it"])
def test_what_is_written_is_read_back_in_every_language(locale: str) -> None:
    said = _said()
    got = handoff_form.parse(handoff_form.compose(said, locale))
    assert got is not None
    assert got.outside == tuple(said.outside)
    assert got.text[handoff_form.HandoffSection.remaining] == "merge it"
    done = got.text[handoff_form.HandoffSection.done]
    assert "`6314aadc`" in done and "`pytest -q` exit 0" in done and "2" in done


@pytest.mark.parametrize(
    "command", ["`x` y", "a `b`", "a ``b`` c", "`", "kubectl get po -o jsonpath='{.x}' | head"]
)
def test_a_command_survives_its_backticks(command: str) -> None:
    said = _said(outside=[{**_CLUSTER, "command": command}])
    got = handoff_form.parse(handoff_form.compose(said))
    assert got is not None and [i.command for i in got.outside] == [command]


def test_a_heading_inside_a_section_does_not_end_it() -> None:
    said = _said(remaining="first\n## Doubts\nsecond", decided="```\n## Done\n```")
    got = handoff_form.parse(handoff_form.compose(said))
    assert got is not None
    assert "second" in got.text[handoff_form.HandoffSection.remaining]
    assert got.text[handoff_form.HandoffSection.decided] == "```\n## Done\n```"
    assert got.text[handoff_form.HandoffSection.doubts] == "the round"


def test_empty_sections_read_back_empty() -> None:
    got = handoff_form.parse(
        handoff_form.compose(_said(remaining="", decided=" ", doubts="", outside=[]))
    )
    assert got is not None and got.outside == ()
    assert [s.value for s, t in got.text.items() if not t] == [
        "remaining",
        "decided",
        "doubts",
        "outside",
    ]


@pytest.mark.parametrize(
    "body",
    [
        "Handoff: swept; next, merge.",
        "## Done\nx\n## Remaining\ny\n## Decided\nz\n## Doubts\nw",
        "## Done\n\n## Remaining\n\n## Decided\n\n## Doubts\n\n## Outside the hub\n",
        "```\n## Done\nx\n## Remaining\n## Decided\n## Doubts\n## Outside the hub\n```",
    ],
    ids=["prose", "no outside", "nothing under done", "quoted in a code block"],
)
def test_what_is_not_a_handoff(body: str) -> None:
    assert handoff_form.parse(body) is None


def test_a_handoff_typed_by_hand_is_recognised() -> None:
    got = handoff_form.parse(
        "### Fuori dall\u2019hub\nCI 812 in corso\n### Fatto:\nx\n"
        "### RESTA\ny\n### Deciso\n-\n### Dubbi\n"
    )
    assert got is not None
    assert got.text[handoff_form.HandoffSection.outside] == "CI 812 in corso"
    assert got.outside == ()


@pytest.mark.parametrize(
    "over",
    [
        {"done": []},
        {"done": [{"what": "x", "exit_code": 0}]},
        {"outside": [{**_CLUSTER, "command": "a\nb"}]},
        {"outside": [{"what": "CI", "state": "running"}]},
    ],
    ids=["nothing done", "an exit code of no command", "two lines", "no command"],
)
def test_the_form_is_refused_when_it_says_less(over: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        _said(**over)


async def test_a_code_block_left_open_is_refused_at_the_write(_embedder: None) -> None:
    o = await _org()
    task_id, worker = await _in_work(o)
    with pytest.raises(UnprocessableError) as exc:
        await _write(o, task_id, worker, remaining="```\nnever closed")
    assert exc.value.code is MessageCode.TASK_HANDOFF_UNREADABLE


async def test_an_assertion_the_contract_does_not_have_is_refused(_embedder: None) -> None:
    o = await _org()
    task_id = await o.task()
    async with o.session(PERSON) as s:
        await contracts_svc.revise(
            s,
            org_id=o.org,
            actor_id=o.user,
            task_id=task_id,
            contract=contracts_svc.ContractIn.model_validate(
                {"assertions": [{"number": 1, "kind": "judgment", "statement": "it works"}]}
            ),
            reason=None,
        )
    worker = await o.worker("author")
    with pytest.raises(UnprocessableError) as exc:
        await _write(o, task_id, worker, done=[{"what": "x", "assertion": 7}])
    assert exc.value.code is MessageCode.TASK_HANDOFF_ASSERTION_UNKNOWN
    assert exc.value.params == {"numbers": "7"}
    await _write(o, task_id, worker, done=[{"what": "x", "assertion": 1}])


# --- entering a checking station ---------------------------------------------


async def test_a_model_enters_the_station_only_with_its_handoff(_embedder: None) -> None:
    o = await _org()
    task_id, worker = await _in_work(o)
    with pytest.raises(ConflictError) as exc:
        await _pass_on(o, task_id, worker)
    assert exc.value.code is MessageCode.TASK_HANDOFF_MISSING
    assert "task_handoff_write" in str(exc.value) and str(task_id) in str(exc.value)
    assert await _held(o, task_id), "a refused move ends no possession"
    await _write(o, task_id, worker)
    await _pass_on(o, task_id, worker)


async def test_a_person_enters_the_station_without_one(_embedder: None) -> None:
    o = await _org()
    task_id = await o.task()
    await o.move(PERSON, task_id, "working")
    await _pass_on(o, task_id, None, who=PERSON)


async def test_somebody_elses_handoff_is_not_ones_own(_embedder: None) -> None:
    """Neither one another worker wrote, nor that one edited, nor a
    person's."""
    o = await _org()
    task_id, worker = await _in_work(o)
    other = await o.worker("other")
    theirs = await _write(o, task_id, other)
    await _write(o, task_id, None, who=PERSON)
    async with o.session(AGENT, worker=worker) as s:
        await parts_svc.append_to_part(
            s,
            org_id=o.org,
            actor_id=o.user,
            part_id=theirs.part_id,
            chunk="and me",
            expected_version=1,
        )
    with pytest.raises(ConflictError) as exc:
        await _pass_on(o, task_id, worker)
    assert exc.value.code is MessageCode.TASK_HANDOFF_MISSING


async def test_a_part_in_the_same_form_is_a_handoff_however_it_was_added(_embedder: None) -> None:
    o = await _org()
    task_id, worker = await _in_work(o)
    async with o.session(AGENT, worker=worker) as s:
        note = await notes_svc.get_or_create_work_note(
            s, org_id=o.org, actor_id=o.user, task_id=task_id
        )
        await parts_svc.create_part(
            s, org_id=o.org, actor_id=o.user, note_id=note.id, body=handoff_form.compose(_said())
        )
    await _pass_on(o, task_id, worker)


async def _shared_note(o: _Org, *task_ids: uuid.UUID) -> uuid.UUID:
    """A note linked as ``artifact`` to every one of ``task_ids``, as a
    design note several tasks work from is."""
    async with o.session(PERSON) as s:
        note = await notes_svc.create_note_for_task(
            s, org_id=o.org, actor_id=o.user, task_id=task_ids[0], title="design"
        )
        for task_id in task_ids[1:]:
            await note_links_svc.ensure_artifact_link(
                s, org_id=o.org, actor_id=o.user, note_id=note.id, task_id=task_id
            )
        return note.id


async def test_each_task_reads_its_own_handoff_from_a_shared_note(_embedder: None) -> None:
    """Task 210eddd0: both handoffs went into the design note the two tasks
    share, and each task read back whichever was written last."""
    o = await _org()
    first, worker = await _in_work(o)
    second = await o.task()
    await o.move(PERSON, second, "working")
    await o.take(AGENT, second, worker)
    shared = await _shared_note(o, first, second)

    mine = await _write(o, first, worker, remaining="the first task's")
    theirs = await _write(o, second, worker, remaining="the second task's")

    remaining = handoff_form.HandoffSection.remaining
    for task_id, written, said in (
        (first, mine, "the first task's"),
        (second, theirs, "the second task's"),
    ):
        read = await _latest(o, task_id)
        assert read is not None and read.part_id == written.part_id
        assert read.sections.text[remaining] == said
        # Not into the note another task works from either.
        assert written.note_id != shared


async def test_another_tasks_handoff_in_a_shared_note_does_not_let_a_model_leave(
    _embedder: None,
) -> None:
    o = await _org()
    first, worker = await _in_work(o)
    second = await o.task()
    await o.move(PERSON, second, "working")
    await o.take(AGENT, second, worker)
    shared = await _shared_note(o, first, second)
    # Given the shape by hand in the shared note: whose it is, nothing says.
    async with o.session(AGENT, worker=worker) as s:
        await parts_svc.create_part(
            s, org_id=o.org, actor_id=o.user, note_id=shared, body=handoff_form.compose(_said())
        )
    await _write(o, second, worker)

    assert await _latest(o, first) is None
    with pytest.raises(ConflictError) as exc:
        await _pass_on(o, first, worker)
    assert exc.value.code is MessageCode.TASK_HANDOFF_MISSING
    await _pass_on(o, second, worker)
    await _write(o, first, worker)
    await _pass_on(o, first, worker)


async def _two_in_work(o: _Org) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    """Two tasks held by one worker."""
    first, worker = await _in_work(o)
    second = await o.task()
    await o.move(PERSON, second, "working")
    await o.take(AGENT, second, worker)
    return first, second, worker


async def _link(o: _Org, note_id: uuid.UUID, task_id: uuid.UUID) -> None:
    async with o.session(PERSON) as s:
        await note_links_svc.ensure_artifact_link(
            s, org_id=o.org, actor_id=o.user, note_id=note_id, task_id=task_id
        )


async def _unlink(o: _Org, note_id: uuid.UUID, task_id: uuid.UUID) -> None:
    async with o.session(PERSON) as s:
        assert await note_links_svc.unlink_note_task(
            s, org_id=o.org, actor_id=o.user, note_id=note_id, task_id=task_id, kind="artifact"
        )


async def _purge(o: _Org, task_id: uuid.UUID) -> None:
    version = await o.version(task_id)
    async with o.session(PERSON) as s:
        await tasks_svc.soft_delete_task(
            s, org_id=o.org, actor_id=o.user, task_id=task_id, expected_version=version
        )
    async with o.session(PERSON) as s:
        await trash_svc.empty_trash(s, org_id=o.org, actor_id=o.user)
    async with o.session(PERSON) as s:
        assert await s.get(Task, task_id) is None


async def _by_hand(o: _Org, note_id: uuid.UUID, worker: uuid.UUID) -> uuid.UUID:
    async with o.session(AGENT, worker=worker) as s:
        part = await parts_svc.create_part(
            s, org_id=o.org, actor_id=o.user, note_id=note_id, body=handoff_form.compose(_said())
        )
        return part.id


async def _reads_none_and_may_not_leave(o: _Org, task_id: uuid.UUID, worker: uuid.UUID) -> None:
    assert await _latest(o, task_id) is None
    await _may_not_leave(o, task_id, worker)


async def _may_not_leave(o: _Org, task_id: uuid.UUID, worker: uuid.UUID) -> None:
    with pytest.raises(ConflictError) as exc:
        await _pass_on(o, task_id, worker)
    assert exc.value.code is MessageCode.TASK_HANDOFF_MISSING


@pytest.mark.parametrize("by_hand", [False, True])
async def test_a_purged_tasks_handoff_is_not_read_by_the_task_left(
    _embedder: None, by_hand: bool
) -> None:
    o = await _org()
    first, second, worker = await _two_in_work(o)
    if by_hand:
        note_id = await _shared_note(o, first)
        await _by_hand(o, note_id, worker)
    else:
        note_id = (await _write(o, first, worker)).note_id
    await _link(o, note_id, second)
    await _purge(o, first)
    assert await _latest(o, second) is None


@pytest.mark.parametrize("by_hand", [False, True])
async def test_a_purged_tasks_handoff_does_not_let_a_model_leave_the_task_left(
    _embedder: None, by_hand: bool
) -> None:
    o = await _org()
    first, second, worker = await _two_in_work(o)
    if by_hand:
        note_id = await _shared_note(o, first)
        await _by_hand(o, note_id, worker)
    else:
        note_id = (await _write(o, first, worker)).note_id
    await _link(o, note_id, second)
    await _purge(o, first)
    await _may_not_leave(o, second, worker)


@pytest.mark.parametrize("gone", ["unlinked", "purged"])
async def test_nobodys_handoff_stays_nobodys_when_the_other_link_goes(
    _embedder: None, gone: str
) -> None:
    o = await _org()
    first, second, worker = await _two_in_work(o)
    shared = await _shared_note(o, first, second)
    await _by_hand(o, shared, worker)
    await (_unlink(o, shared, first) if gone == "unlinked" else _purge(o, first))
    await _reads_none_and_may_not_leave(o, second, worker)


async def test_a_handoff_given_the_shape_by_hand_keeps_its_task(_embedder: None) -> None:
    """Its note is linked to a second task afterwards, and the part goes to
    the bin and back: it stays the handoff of the task it was written for."""
    o = await _org()
    first, second, worker = await _two_in_work(o)
    note_id = await _shared_note(o, first)
    part_id = await _by_hand(o, note_id, worker)
    await _link(o, note_id, second)
    async with o.session(PERSON) as s:
        await parts_svc.trash_part(s, org_id=o.org, actor_id=o.user, part_id=part_id)
    async with o.session(PERSON) as s:
        await parts_svc.restore_part(s, org_id=o.org, actor_id=o.user, part_id=part_id)
    read = await _latest(o, first)
    assert read is not None and read.part_id == part_id
    await _reads_none_and_may_not_leave(o, second, worker)
    await _pass_on(o, first, worker)


async def _saved(o: _Org, note_id: uuid.UUID, text: str, title: str | None = None) -> None:
    """``PATCH /notes/{id}``, which the web's autosave and ``note edit --text``
    call."""
    async with o.session(PERSON) as s:
        await notes_svc.update_note(
            s,
            org_id=o.org,
            actor_id=o.user,
            note_id=note_id,
            expected_version=(await notes_svc.get_note(s, org_id=o.org, note_id=note_id)).version,
            title=title,
            text=text,
        )


async def _typed_in_the_first_part(o: _Org, note_id: uuid.UUID) -> uuid.UUID:
    async with o.session(PERSON) as s:
        part = (await parts_svc.list_parts(s, org_id=o.org, note_id=note_id))[0]
        await parts_svc.update_part(
            s,
            org_id=o.org,
            actor_id=o.user,
            part_id=part.id,
            expected_version=part.version,
            body=handoff_form.compose(_said()),
        )
        return part.id


@pytest.mark.parametrize("typed", ["as_the_body", "in_an_autosaved_part"])
async def test_a_handoff_typed_in_the_tasks_work_note_is_the_tasks(
    _embedder: None, typed: str
) -> None:
    """The note is opened from the task with a title and filled later. Its
    first part is written by another function than the others."""
    o = await _org()
    task_id, _ = await _in_work(o)
    note_id = await _shared_note(o, task_id)
    if typed == "as_the_body":
        await _saved(o, note_id, handoff_form.compose(_said()))
    else:
        await _saved(o, note_id, "", title="renamed")
        await _typed_in_the_first_part(o, note_id)
    read = await _latest(o, task_id)
    assert read is not None and read.note_id == note_id


async def test_a_handoff_given_as_a_new_work_notes_text_is_the_tasks(_embedder: None) -> None:
    o = await _org()
    task_id, worker = await _in_work(o)
    async with o.session(AGENT, worker=worker) as s:
        note = await notes_svc.create_note_for_task(
            s, org_id=o.org, actor_id=o.user, task_id=task_id, text=handoff_form.compose(_said())
        )
        note_id = note.id
    read = await _latest(o, task_id)
    assert read is not None and (read.note_id, read.worker_id) == (note_id, worker)
    await _pass_on(o, task_id, worker)


async def test_a_handoff_older_than_the_link_is_told_and_not_guessed(_embedder: None) -> None:
    """A handoff typed in a note opened on its own, linked to the task
    afterwards. It was no task's when it was written, and the links it has
    now do not make it one's; but whoever typed it takes it for handed over,
    so the reader of the task and the refusal both say where it stands."""
    o = await _org()
    task_id, worker = await _in_work(o)
    async with o.session(PERSON) as s:
        note = await notes_svc.create_note(
            s, org_id=o.org, actor_id=o.user, kind=NoteKind.text, title="mine"
        )
        note_id = note.id
    await _saved(o, note_id, "")
    part_id = await _typed_in_the_first_part(o, note_id)
    await _link(o, note_id, task_id)

    async def told() -> handoff_svc.StrayHandoff | None:
        last = await _latest(o, task_id)
        async with o.session(PERSON) as s:
            return await handoff_svc.of_no_task(s, org_id=o.org, task_id=task_id, since=last)

    assert await _latest(o, task_id) is None
    assert await told() == handoff_svc.StrayHandoff(note_id=note_id, part_id=part_id)
    with pytest.raises(ConflictError) as refused:
        await _pass_on(o, task_id, worker)
    assert refused.value.code is MessageCode.TASK_HANDOFF_MISSING
    assert str(part_id) in str(refused.value) and "task_handoff_write" in str(refused.value)

    # Written again under the task, there is nothing left to tell.
    await _write(o, task_id, worker)
    assert await told() is None
    await _pass_on(o, task_id, worker)


async def test_another_tasks_handoff_is_not_told_as_nobodys(_embedder: None) -> None:
    o = await _org()
    first, second, worker = await _two_in_work(o)
    written = await _write(o, first, worker)
    await _link(o, written.note_id, second)
    async with o.session(PERSON) as s:
        assert await handoff_svc.of_no_task(s, org_id=o.org, task_id=second, since=None) is None


async def test_the_next_round_asks_for_another(_embedder: None) -> None:
    """Sent back, the same worker does the work again: what it wrote in the
    round before says nothing of this one. It stays readable."""
    o = await _org()
    task_id, author = await _in_work(o)
    await _write(o, task_id, author, remaining="round one")
    await _pass_on(o, task_id, author)
    checker = await o.worker("checker")
    await o.take(AGENT, task_id, checker)
    await o.move(AGENT, task_id, "working", checker, report=SENT_BACK)

    last = await _latest(o, task_id)
    assert last is not None and last.this_round is False
    await o.take(AGENT, task_id, author)
    with pytest.raises(ConflictError) as exc:
        await _pass_on(o, task_id, author)
    assert exc.value.code is MessageCode.TASK_HANDOFF_MISSING
    await _write(o, task_id, author, remaining="round two")
    await _pass_on(o, task_id, author)
    last = await _latest(o, task_id)
    assert last is not None and last.this_round is True
    assert last.sections.text[handoff_form.HandoffSection.remaining] == "round two"


async def test_a_reopened_task_is_a_new_round(_embedder: None) -> None:
    """Reopened from a state no station led to: ``work_round`` moved, and no
    move left a station."""
    o = await _org()
    task_id, author = await _in_work(o)
    await _write(o, task_id, author)
    await o.move(PERSON, task_id, "closed")
    await o.move(PERSON, task_id, "working")
    last = await _latest(o, task_id)
    assert last is not None and last.this_round is False


# --- giving the task back ----------------------------------------------------


async def test_a_model_gives_a_task_back_only_with_its_handoff(_embedder: None) -> None:
    o = await _org()
    task_id, worker = await _in_work(o)
    with pytest.raises(ConflictError) as exc:
        await _give_back(o, task_id, worker)
    assert exc.value.code is MessageCode.TASK_HANDOFF_MISSING
    assert await _held(o, task_id)
    await _write(o, task_id, worker)
    await _give_back(o, task_id, worker)
    assert not await _held(o, task_id)


async def test_a_person_gives_a_task_back_without_one(_embedder: None) -> None:
    o = await _org()
    task_id = await o.task()
    async with o.session(PERSON) as s:
        await leases_svc.acquire(s, org_id=o.org, actor_id=o.user, task_id=task_id)
    await _give_back(o, task_id, None, who=PERSON)
    assert not await _held(o, task_id)


async def test_closing_the_worker_is_not_a_way_around(_embedder: None) -> None:
    """A model's close gives back what it holds. Refused, the worker stays
    open and goes on holding; a person closes it whatever it wrote."""
    o = await _org()
    task_id, worker = await _in_work(o)

    async def close(who: Any) -> list[uuid.UUID]:
        async with o.session(who) as s:
            _, freed = await workers_svc.close_worker(
                s, org_id=o.org, actor_id=o.user, worker_id=worker
            )
            return freed

    with pytest.raises(ConflictError) as exc:
        await close(AGENT)
    assert exc.value.code is MessageCode.TASK_HANDOFF_MISSING
    assert await _held(o, task_id)
    await _write(o, task_id, worker)
    assert await close(AGENT) == [task_id]

    other_task, worker = await _in_work(o, "unfinished")
    assert await close(PERSON) == [other_task]


async def test_a_worker_holding_nothing_closes_with_nothing_written(_embedder: None) -> None:
    o = await _org()
    worker = await o.worker("idle")
    async with o.session(AGENT) as s:
        _, freed = await workers_svc.close_worker(
            s, org_id=o.org, actor_id=o.user, worker_id=worker
        )
    assert freed == []


async def test_a_protected_work_note_does_not_hold_the_worker(_embedder: None) -> None:
    """An agent may not write a protected note: its handoff goes to another
    work note of the task, or it could never leave."""
    o = await _org()
    task_id, worker = await _in_work(o)
    async with o.session(PERSON) as s:
        note = await notes_svc.get_or_create_work_note(
            s, org_id=o.org, actor_id=o.user, task_id=task_id
        )
        protected = note.id
        await s.execute(update(Note).where(Note.id == protected).values(protected=True))
    written = await _write(o, task_id, worker)
    assert written.note_id != protected
    await _give_back(o, task_id, worker)
    # Two work notes on one task: opening the work note answers the first.
    async with o.session(PERSON) as s:
        again = await notes_svc.get_or_create_work_note(
            s, org_id=o.org, actor_id=o.user, task_id=task_id
        )
    assert again.id == protected


# --- what the next worker reads ----------------------------------------------


async def test_a_partial_handoff_outlives_the_lease_it_was_written_under(_embedder: None) -> None:
    o = await _org()
    task_id, worker = await _in_work(o, "went silent")
    written = await _write(o, task_id, worker, remaining="half of it", outside=[_CLUSTER])
    as_owner(
        update(TaskLease)
        .where(TaskLease.task_id == task_id, TaskLease.released_at.is_(None))
        .values(expires_at=func.now() - dt.timedelta(seconds=1))
    )
    async with tenant_session(str(o.org), str(o.user), actor_kind="system") as s:
        await leases_svc.sweep_expired(s)
    async with o.session(PERSON) as s:
        reason = (
            await s.execute(select(TaskLease.release_reason).where(TaskLease.task_id == task_id))
        ).scalar_one()
    assert reason == LeaseRelease.expired.value

    successor = await o.worker("next")
    async with o.session(AGENT, worker=successor) as s:
        await leases_svc.pull(
            s,
            org_id=o.org,
            actor_id=o.user,
            state_id=o.states["working"],
            worker_id=successor,
        )
        read = await handoff_svc.latest(s, org_id=o.org, task_id=task_id)
    assert read is not None
    assert (read.part_id, read.worker_id, read.worker_label) == (
        written.part_id,
        worker,
        "went silent",
    )
    assert read.this_round
    assert read.sections.text[handoff_form.HandoffSection.remaining] == "half of it"
    assert [i.command for i in read.sections.outside] == ["k3d cluster list"]
    # It is not the successor's: leaving takes one of its own.
    with pytest.raises(ConflictError):
        await _give_back(o, task_id, successor)


@pytest.mark.parametrize("locale", ["en", "it"])
async def test_the_context_opens_with_what_lives_outside(_embedder: None, locale: str) -> None:
    """Outside first, then the rest in the order written, each field whole
    and under the name ``read_text`` reads it by."""
    o = await _org()
    task_id, worker = await _in_work(o)
    await _write(o, task_id, worker, remaining="merge it", outside=[_CLUSTER])
    last = await _latest(o, task_id)
    assert last is not None
    entries = handoff_svc.context_entries(last, locale)
    assert [field for field, _, _ in entries] == [
        "outside_text",
        "done",
        "remaining",
        "decided",
        "doubts",
    ]
    texts = handoff_svc.texts(last.sections)
    assert all(text == texts[field] for field, _, text in entries)
    assert entries[0][1] == render(MessageCode.HANDOFF_OUTSIDE, locale)
    assert "k3d cluster list" in entries[0][2]
    assert entries[1][1] == render(MessageCode.HANDOFF_DONE, locale)
    assert entries[2][2] == "merge it"


async def test_the_last_one_written_is_read_and_a_remark_after_it_is_not_one(
    _embedder: None,
) -> None:
    o = await _org()
    task_id, worker = await _in_work(o)
    assert await _latest(o, task_id) is None
    await _write(o, task_id, worker, remaining="first")
    second = await _write(o, task_id, worker, remaining="second")
    async with o.session(AGENT, worker=worker) as s:
        await parts_svc.create_part(
            s,
            org_id=o.org,
            actor_id=o.user,
            note_id=second.note_id,
            body="a remark on what lives outside the hub",
        )
    last = await _latest(o, task_id)
    assert last is not None and last.part_id == second.part_id


async def test_it_is_written_in_the_language_of_the_person(_embedder: None) -> None:
    o = await _org()
    task_id, worker = await _in_work(o)
    as_owner(update(User).where(User.id == o.user).values(language="it"))
    written = await _write(o, task_id, worker)
    async with o.session(PERSON) as s:
        part = await parts_svc.get_part(s, org_id=o.org, part_id=written.part_id)
    assert part.title == "Consegna" and part.body.startswith("## Fatto")
    await _pass_on(o, task_id, worker)
