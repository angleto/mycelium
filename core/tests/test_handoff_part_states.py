"""Whose handoff a note part is, over any order of the events that can change
it, against the table of docs/adr/0125 written here as a function (task
210eddd0).

Four rounds of that task each closed one path a part takes and left the next
one open. So the paths are not listed here: sequences of events are drawn at
random, each event a transaction of its own as in use, and after every one of
them each task is asked what it reads, whether a worker may leave it, and
whether it is told of a handoff that is nobody's. The answers are compared
with :func:`written` and :func:`put_back`, which know the text, the links of
the moment and the state before, and nothing of how the product records them.

A failure prints the seed and the events up to it: ``_run(seed, ...)`` alone
repeats it. The seeds are fixed, so a run is the same every time; their number
is what the file can afford in well under a minute, and the last assertion
says that the events they draw reach every cell of the table.

Observed failing on 2026-12-21 on 8b735222, where whose a part was stood in
the row of its insert: both tests with two tasks, on a part given the shape by
an edit and on one put back. With one task that revision answers as the table
does, for these seeds.
"""

from __future__ import annotations

import random
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field, replace

import pytest
from _fake_embedder import FakeEmbedder
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from test_task_close_check import AGENT, PERSON, _Org, _org  # type: ignore[import-not-found]
from tests_helpers import leave_handoff

from mycelium_core.embedder import set_embedder_override
from mycelium_core.errors import ConflictError
from mycelium_core.models.note import Note, NoteKind
from mycelium_core.models.note_link import NoteTaskLink
from mycelium_core.models.note_part import NotePart, NotePartTrash
from mycelium_core.services import entity_revisions as revisions_svc
from mycelium_core.services import note_links as note_links_svc
from mycelium_core.services import note_parts as parts_svc
from mycelium_core.services import notes as notes_svc
from mycelium_core.services import tasks as tasks_svc
from mycelium_core.services import trash as trash_svc
from mycelium_core.services import work_handoff as handoff_svc

_LAST = "## Doubts"


def _handoff(tag: str) -> str:
    return (
        f"## Done\n\n{tag}\n\n## Remaining\n\nthe rest\n\n## Decided\n\n-\n\n"
        f"## Outside the hub\n\nnothing\n\n{_LAST}\n\n-"
    )


def _shaped(text: str | None) -> bool:
    """Every text of these events that has the last heading has them all."""
    return text is not None and _LAST in text


# --- the table ---------------------------------------------------------------


@dataclass(frozen=True)
class Is:
    """A handoff: of ``task``, or of nobody. Who made it one, and when."""

    task: uuid.UUID | None
    by: uuid.UUID | None
    at: int


@dataclass(frozen=True)
class Shot:
    """A part as a revision has it. ``known`` is false for a revision older
    than the record; ``life`` counts the times the part was destroyed."""

    text: str
    state: Is | None
    life: int
    known: bool = True


def written(
    before: str | None,
    after: str,
    state: Is | None,
    links: set[uuid.UUID],
    by: uuid.UUID | None,
    now: int,
) -> Is | None:
    """An insert (``before`` is None) or an edit, however it is made."""
    if not _shaped(after):
        return None
    if _shaped(before):
        return state
    return Is(next(iter(links)) if len(links) == 1 else None, by, now)


def put_back(
    before: str | None, shot: Shot, state: Is | None, life: int, by: uuid.UUID | None, now: int
) -> Is | None:
    """A revision restore: the state the snapshot has, not today's links."""
    if not _shaped(shot.text):
        return None
    if not shot.known:
        return state if before == shot.text else Is(None, by, now)
    return shot.state if shot.life == life else Is(None, by, now)


# --- the world ---------------------------------------------------------------


@dataclass
class Part:
    text: str
    state: Is | None
    where: str = "live"
    life: int = 0


@dataclass
class World:
    o: _Org
    rng: random.Random
    tasks: list[uuid.UUID]
    workers: list[uuid.UUID]
    notes: list[uuid.UUID] = field(default_factory=list)
    parts: dict[uuid.UUID, Part] = field(default_factory=dict)
    shots: list[tuple[uuid.UUID, uuid.UUID, dict[uuid.UUID, Shot] | Shot]] = field(
        default_factory=list
    )
    round_began: dict[uuid.UUID, int] = field(default_factory=dict)
    now: int = 0
    said: list[str] = field(default_factory=list)
    cells: set[tuple[str, str, str]] = field(default_factory=set)

    def nth(self, pid: uuid.UUID) -> int:
        """The place of a part in the order they were made, which a seed
        repeats and an id does not."""
        return list(self.parts).index(pid)

    def session(self, by: uuid.UUID | None):  # type: ignore[no-untyped-def]
        return self.o.session(PERSON if by is None else AGENT, worker=by)

    def set(self, event: str, pid: uuid.UUID, part: Part) -> None:
        old = self.parts.get(pid)

        def name(state: Is | None) -> str:
            return "not one" if state is None else "nobody's" if state.task is None else "a task's"

        before = name(old.state) if old is not None and old.where != "gone" else "absent"
        self.cells.add((event, before, name(part.state)))
        self.parts[pid] = part


async def _links(s: AsyncSession, note_id: uuid.UUID) -> set[uuid.UUID]:
    q = select(NoteTaskLink.task_id).where(
        NoteTaskLink.note_id == note_id, NoteTaskLink.kind == "artifact"
    )
    return set((await s.execute(q)).scalars())


async def _some_part(w: World, *, shaped: bool | None = None) -> NotePart | None:
    async with w.o.session(PERSON) as s:
        rows = sorted((await s.execute(select(NotePart))).scalars(), key=lambda p: w.nth(p.id))
    fit = [p for p in rows if shaped is None or _shaped(p.body) is shaped]
    return w.rng.choice(fit) if fit else None


async def _note_version(s: AsyncSession, note_id: uuid.UUID) -> int:
    return (await s.execute(select(Note.version).where(Note.id == note_id))).scalar_one()


async def new_note(w: World) -> bool:
    if len(w.notes) > 2:
        return False
    async with w.o.session(PERSON) as s:
        note = await notes_svc.create_note(
            s, org_id=w.o.org, actor_id=w.o.user, kind=NoteKind.text, title="n"
        )
        for task_id in w.tasks:
            if w.rng.random() < 0.6:
                await note_links_svc.ensure_artifact_link(
                    s, org_id=w.o.org, actor_id=w.o.user, note_id=note.id, task_id=task_id
                )
        w.notes.append(note.id)
    return True


async def insert(w: World) -> bool:
    note_id, by = w.rng.choice(w.notes), w.rng.choice([None, *w.workers])
    text = _handoff(f"t{w.now}") if w.rng.random() < 0.5 else f"plan {w.now}"
    first = w.rng.random() < 0.4
    async with w.session(by) as s:
        links = await _links(s, note_id)
        part = await parts_svc.create_part(
            s,
            org_id=w.o.org,
            actor_id=w.o.user,
            note_id=note_id,
            body=text,
            ord=0 if first else None,
        )
        pid = part.id
    w.set("insert", pid, Part(text, written(None, text, None, links, by, w.now)))
    return True


async def body(w: World) -> bool:
    """The note edited as a whole: its first part, inserted when it has none."""
    note_id, by = w.rng.choice(w.notes), w.rng.choice([None, *w.workers])
    text = _handoff(f"t{w.now}") if w.rng.random() < 0.6 else f"plan {w.now}"
    async with w.session(by) as s:
        there = await parts_svc.list_parts(s, org_id=w.o.org, note_id=note_id)
        if len(there) > 1 or any(p.ord for p in there):
            return False
        before = there[0].body if there else None
        links = await _links(s, note_id)
        await notes_svc.update_note(
            s,
            org_id=w.o.org,
            actor_id=w.o.user,
            note_id=note_id,
            expected_version=await _note_version(s, note_id),
            text=text,
        )
        pid = (await parts_svc.list_parts(s, org_id=w.o.org, note_id=note_id))[0].id
    old = w.parts[pid] if before is not None else Part("", None)
    state = written(before, text, old.state, links, by, w.now)
    w.set("insert" if before is None else "edit", pid, replace(old, text=text, state=state))
    return True


async def _edit(w: World, part: NotePart, kind: str) -> bool:
    by = w.rng.choice([None, *w.workers])
    pid, text, how = part.id, part.body, w.rng.choice(["update", "append", "prepend", "replace"])
    new = _handoff(f"t{w.now}") if kind != "keeps" or w.rng.random() < 0.5 else f"more {w.now}"
    if kind == "removes":
        after = text.replace(_LAST, "Doubts") if how == "replace" else f"plan {w.now}"
    elif how == "append":
        after = f"{text}\n\n{new}"
    elif how == "prepend":
        after = f"{new}\n\n{text}"
    else:
        after = _handoff(f"t{w.now}")
    ids = {"org_id": w.o.org, "actor_id": w.o.user, "part_id": pid}
    async with w.session(by) as s:
        links = await _links(s, part.note_id)
        if how == "replace" and text:
            find, put = (_LAST, "Doubts") if kind == "removes" else (text, after)
            await parts_svc.replace_in_part(
                s, **ids, find=find, replace=put, expected_version=part.version
            )
        elif how == "append" and kind != "removes":
            await parts_svc.append_to_part(
                s, **ids, chunk=f"\n\n{new}", expected_version=part.version
            )
        elif how == "prepend" and kind != "removes":
            await parts_svc.prepend_to_part(
                s, **ids, text=f"{new}\n\n", expected_version=part.version
            )
        else:
            await parts_svc.update_part(s, **ids, expected_version=part.version, body=after)
    old = w.parts[pid]
    state = written(text, after, old.state, links, by, w.now)
    w.set("edit", pid, replace(old, text=after, state=state))
    return True


async def gives(w: World) -> bool:
    part = await _some_part(w, shaped=False)
    return part is not None and await _edit(w, part, "gives")


async def keeps(w: World) -> bool:
    part = await _some_part(w, shaped=True)
    return part is not None and await _edit(w, part, "keeps")


async def removes(w: World) -> bool:
    part = await _some_part(w, shaped=True)
    return part is not None and await _edit(w, part, "removes")


async def write(w: World) -> bool:
    """``task_handoff_write``: a new part, in a note of the task alone."""
    if not w.tasks:
        return False
    task_id, by = w.rng.choice(w.tasks), w.rng.choice([None, *w.workers])
    async with w.session(by) as s:
        await leave_handoff(
            s, org_id=w.o.org, actor_id=w.o.user, task_id=task_id, worker_id=by, what=f"t{w.now}"
        )
    async with w.o.session(PERSON) as s:
        rows = (await s.execute(select(NotePart))).scalars().all()
        [new] = [p for p in rows if p.id not in w.parts]
    if new.note_id not in w.notes:
        w.notes.append(new.note_id)
    w.set("write", new.id, Part(new.body, Is(task_id, by, w.now)))
    return True


async def shoot(w: World) -> bool:
    """A revision of a note, as this version takes it or as an older one did:
    without the record, or without the parts."""
    note_id = w.rng.choice(w.notes)
    kind = w.rng.choices(["now", "older", "flat"], [6, 1, 1])[0]
    async with w.o.session(PERSON) as s:
        note = await notes_svc.get_note(s, org_id=w.o.org, note_id=note_id)
        snapshot = await revisions_svc.snapshot_note(s, note)
        there = [uuid.UUID(p["id"]) for p in snapshot["parts"]]
        if kind == "older":
            for p in snapshot["parts"]:
                p.pop("handoff", None)
        if kind == "flat":
            del snapshot["parts"]
        done = await revisions_svc.append(
            s,
            org_id=w.o.org,
            entity_kind=revisions_svc.ENTITY_KIND_NOTE,
            entity_id=note_id,
            actor_id=w.o.user,
            snapshot=snapshot,
            changed_fields=["transcript"],
            channel="api",
            version_from=note.version,
            version_to=note.version,
        )
    shot: dict[uuid.UUID, Shot] | Shot
    if kind == "flat":
        shot = Shot(snapshot["transcript"], None, 0, known=False)
    else:
        shot = {
            i: Shot(p.text, p.state, p.life, known=kind == "now")
            for i, p in w.parts.items()
            if i in there
        }
    w.shots.append((note_id, done.revision_id, shot))
    return True


def _gives_back(w: World, shot: dict[uuid.UUID, Shot] | Shot) -> bool:
    """Whether the revision has a task's handoff in a part that is gone or
    nobody's now: what the links of today would answer otherwise."""
    return isinstance(shot, dict) and any(
        one.state is not None
        and one.state.task is not None
        and (now.where == "gone" or (now.state is not None and now.state.task is None))
        for one, now in ((one, w.parts[pid]) for pid, one in shot.items())
    )


async def revise(w: World) -> bool:
    """A revision put back; more often one that gives a handoff back, which
    a draw among them all seldom hits."""
    usable = [x for x in w.shots if x[0] in w.notes]
    if not usable:
        return False
    weights = [8 if _gives_back(w, shot) else 1 for _, _, shot in usable]
    note_id, revision_id, shot = w.rng.choices(usable, weights)[0]
    by = w.rng.choice([None, *w.workers])
    async with w.session(by) as s:
        there = {
            p.id: p.ord for p in await parts_svc.list_parts(s, org_id=w.o.org, note_id=note_id)
        }
        await notes_svc.restore_revision(
            s,
            org_id=w.o.org,
            actor_id=w.o.user,
            note_id=note_id,
            revision_id=revision_id,
            expected_version=await _note_version(s, note_id),
        )
        [*back] = [p.id for p in await parts_svc.list_parts(s, org_id=w.o.org, note_id=note_id)]
    shots = {back[0]: shot} if isinstance(shot, Shot) and back else shot
    if isinstance(shots, Shot):
        shots = {}
    assert set(back) == set(shots)
    for pid in set(there) - set(back):
        w.parts[pid].where = "gone"
    for pid, one in shots.items():
        old = w.parts.get(pid, Part("", None, where="gone"))
        before = old.text if old.where == "live" else None
        state = put_back(before, one, old.state, old.life, by, w.now)
        w.set("revise", pid, Part(one.text, state, life=old.life))
    return True


async def bin_part(w: World) -> bool:
    part = await _some_part(w)
    if part is None:
        return False
    async with w.o.session(PERSON) as s:
        await parts_svc.trash_part(s, org_id=w.o.org, actor_id=w.o.user, part_id=part.id)
    w.set("bin", part.id, replace(w.parts[part.id], where="bin"))
    return True


async def unbin_part(w: World) -> bool:
    async with w.o.session(PERSON) as s:
        rows = await s.execute(select(NotePartTrash.id).where(NotePartTrash.note_id.in_(w.notes)))
        binned = sorted(rows.scalars(), key=w.nth)
        if not binned:
            return False
        pid = w.rng.choice(binned)
        await parts_svc.restore_part(s, org_id=w.o.org, actor_id=w.o.user, part_id=pid)
    w.set("unbin", pid, replace(w.parts[pid], where="live"))
    return True


async def purge_part(w: World) -> bool:
    part = await _some_part(w)
    if part is None:
        return False
    async with w.o.session(PERSON) as s:
        await parts_svc.delete_part(s, org_id=w.o.org, actor_id=w.o.user, part_id=part.id)
    old = w.parts[part.id]
    w.parts[part.id] = replace(old, where="gone", life=old.life + 1)
    return True


async def _empty_the_bin(w: World) -> None:
    async with w.o.session(PERSON) as s:
        await trash_svc.empty_trash(s, org_id=w.o.org, actor_id=w.o.user)
    for part in w.parts.values():
        if part.where == "bin":
            part.where, part.life = "gone", part.life + 1


async def empty_bin(w: World) -> bool:
    await _empty_the_bin(w)
    return True


async def purge_task(w: World) -> bool:
    if len(w.tasks) < 2:
        return False
    task_id = w.rng.choice(w.tasks)
    version = await w.o.version(task_id)
    async with w.o.session(PERSON) as s:
        await tasks_svc.soft_delete_task(
            s, org_id=w.o.org, actor_id=w.o.user, task_id=task_id, expected_version=version
        )
    await _empty_the_bin(w)
    w.tasks.remove(task_id)
    return True


async def merge(w: World) -> bool:
    if len(w.notes) < 2:
        return False
    source, target = w.rng.sample(w.notes, 2)
    async with w.o.session(PERSON) as s:
        moved = [p.id for p in await parts_svc.list_parts(s, org_id=w.o.org, note_id=source)]
        await parts_svc.merge_notes(
            s,
            org_id=w.o.org,
            actor_id=w.o.user,
            source_note_id=source,
            target_note_id=target,
        )
    w.notes.remove(source)
    for pid in moved:
        w.set("merge", pid, w.parts[pid])
    return True


async def link(w: World) -> bool:
    if not w.tasks:
        return False
    note_id, task_id = w.rng.choice(w.notes), w.rng.choice(w.tasks)
    async with w.o.session(PERSON) as s:
        if task_id in await _links(s, note_id):
            await note_links_svc.unlink_note_task(
                s,
                org_id=w.o.org,
                actor_id=w.o.user,
                note_id=note_id,
                task_id=task_id,
                kind="artifact",
            )
        else:
            await note_links_svc.ensure_artifact_link(
                s, org_id=w.o.org, actor_id=w.o.user, note_id=note_id, task_id=task_id
            )
    return True


async def reopen(w: World) -> bool:
    """A new round of the task, which the handoffs of before are not of."""
    if not w.tasks:
        return False
    task_id = w.rng.choice(w.tasks)
    await w.o.move(PERSON, task_id, "closed")
    await w.o.move(PERSON, task_id, "working")
    w.round_began[task_id] = w.now
    return True


_EVENTS = {
    insert: 3,
    body: 3,
    gives: 6,
    keeps: 2,
    removes: 3,
    write: 2,
    shoot: 6,
    revise: 8,
    bin_part: 2,
    unbin_part: 4,
    purge_part: 1,
    empty_bin: 1,
    purge_task: 0.4,
    merge: 2,
    link: 5,
    new_note: 2,
    reopen: 1,
}


# --- the comparison ----------------------------------------------------------


async def _check(w: World) -> None:
    async with w.o.session(AGENT, worker=w.workers[0]) as s:
        live = {p.id: p for p in (await s.execute(select(NotePart))).scalars()}
        assert {i for i, p in w.parts.items() if p.where == "live"} == set(live)
        for pid, row in live.items():
            assert row.body == w.parts[pid].text
        for task_id in w.tasks:
            notes = set(
                (
                    await s.execute(
                        select(NoteTaskLink.note_id).where(
                            NoteTaskLink.task_id == task_id, NoteTaskLink.kind == "artifact"
                        )
                    )
                ).scalars()
            )
            near = {i: w.parts[i].state for i, p in live.items() if p.note_id in notes}
            own = [(st.at, i, st) for i, st in near.items() if st and st.task == task_id]
            read = await handoff_svc.latest(s, org_id=w.o.org, task_id=task_id)
            began = w.round_began.get(task_id, 0)
            if not own:
                assert read is None
            else:
                # Two of one instant are one part's, put back: never a tie.
                _, pid, state = max(own, key=lambda x: x[0])
                assert read is not None
                assert (read.part_id, read.worker_id, read.this_round) == (
                    pid,
                    state.by,
                    state.at > began,
                )
            for worker in w.workers:
                may = any(st.by == worker and at > began for at, _, st in own)
                try:
                    await handoff_svc.assert_written(
                        s, org_id=w.o.org, task_id=task_id, worker_id=worker
                    )
                except ConflictError:
                    assert not may
                else:
                    assert may
            strays = {
                i
                for i, st in near.items()
                if st is not None
                and st.task is None
                and (read is None or live[i].updated_at > read.written_at)
            }
            told = await handoff_svc.of_no_task(s, org_id=w.o.org, task_id=task_id, since=read)
            assert (told.part_id in strays) if told is not None else not strays


async def _run(seed: int, *, tasks: int, workers: int, steps: int) -> World:
    o = await _org()
    rng = random.Random(seed)  # noqa: S311 - it draws test events, not secrets
    w = World(o, rng, [await o.task() for _ in range(tasks)], [])
    for i in range(workers):
        w.workers.append(await o.worker(f"w{i}"))
    for task_id in w.tasks:
        await o.move(PERSON, task_id, "working")
    await new_note(w)
    for step in range(1, steps + 1):
        w.now = step
        event = w.rng.choices(list(_EVENTS), list(_EVENTS.values()))[0]
        if not await event(w):
            continue
        w.said.append(event.__name__)
        try:
            await _check(w)
        except AssertionError as exc:
            raise AssertionError(
                f"seed {seed}, {tasks} task(s), {workers} worker(s), step {step}: {w.said}"
            ) from exc
    return w


@pytest.fixture
def _embedder() -> Iterator[None]:
    set_embedder_override(FakeEmbedder)
    try:
        yield
    finally:
        set_embedder_override(None)


_N, _T, _0 = "not one", "a task's", "nobody's"
#: The cells of the table: event, state before, state after.
_CELLS = (
    {("insert", "absent", x) for x in (_N, _T, _0)}
    | {("edit", _N, x) for x in (_N, _T, _0)}
    | {("edit", x, x) for x in (_T, _0)}
    | {("edit", x, _N) for x in (_T, _0)}
    | {("write", "absent", _T)}
    | {("revise", x, y) for x in ("absent", _N, _T, _0) for y in (_N, _T, _0)}
    | {(e, x, x) for e in ("bin", "unbin", "merge") for x in (_N, _T, _0)}
)


@pytest.mark.parametrize(("tasks", "workers"), [(1, 2), (2, 1)])
async def test_a_sequence_of_events_leaves_the_state_the_table_says(
    _embedder: None, tasks: int, workers: int
) -> None:
    await _run(10 * tasks + workers, tasks=tasks, workers=workers, steps=40)


async def test_sequences_of_two_tasks_and_two_workers_reach_every_cell(_embedder: None) -> None:
    """The three seeds were picked for that, among 25: an event added or
    weighed otherwise may ask for others."""
    cells: set[tuple[str, str, str]] = set()
    for seed in (19, 23, 35):
        cells |= (await _run(seed, tasks=2, workers=2, steps=80)).cells
    assert cells >= _CELLS, sorted(_CELLS - cells)
