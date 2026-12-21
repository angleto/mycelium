"""The handoff of a task's work: what whoever leaves it says to whoever
takes it next (docs/adr/0125).

It is a part of a note linked to the task as ``artifact``, not a record of its
own: a part whose body has the five headings, done, remaining, decided,
doubts and outside the hub. This module is the one place
that writes that shape (:func:`write`), recognises it (:func:`parse`), reads
the last one back (:func:`latest`) and asks a model for one before it leaves a
task (:func:`assert_written`).

Who wrote it and when is never the text's word: it is the activity row of the
part's creation, which the database stamps with the worker of the call
(docs/adr/0115) and which the application does not rewrite. So a part added
with the note tools in the same shape is a handoff too, attributed the same
way.

What it was written on is recorded beside it (:func:`write`, migration 0105,
docs/adr/0126): the revision of the work note and the memories it refers to,
which :func:`basis` reads back. A part given the shape by hand has none.

Whose handoff it is stands in that same activity row (``diff.task_id``, task
210eddd0; :func:`_names_a_task`): the task :func:`write` names, or, for a part
added any other way, the one task its note was linked to as ``artifact``
when it was added. No task there means nobody's handoff, for good, and
:func:`of_no_task` finds one standing in a task's notes so that the refusal
and the reader of the task say so instead of passing over it. The note cannot
say whose it is: it is linked to as many tasks as link it, and two tasks
sharing one read back, and left with, each other's handoff. The links of today
cannot either: when a task is purged or unlinked, the task left alone on the
note would inherit what was never its own.

Where to record it was decided by running the tests of a purge, an unlink
and a part shaped by hand (seven cases) against each candidate, on
b1469025, where a part with no task recorded still went to the one task
linked today:

- a column on ``work_handoff_bases``, ``ON DELETE SET NULL``: all seven fail,
  a purged owner reads as never recorded;
- the same, ``ON DELETE CASCADE``: all seven fail, the row gone reads the same;
- the same with no foreign key: five fail, every one of a part shaped by
  hand, which has no row there. An explicit state beside the column was not
  run: it holds only for a row, so it leaves the same five;
- the activity row: none fails. It names the task without a foreign key, no
  one updates or deletes it (a trigger refuses both, the owner's included),
  every part gets one, because ``note_part_rows.insert_part`` is the only
  insert there is and writes it (true from the third round of the task: until
  then the first part of a note, saved with its text, got none), and it
  outlives the task, the link and the part's own trip to the bin. What it
  costs: an id in ``jsonb``, that no constraint checks, and that may name a
  task that is gone, which no reader can ask for.

Writing a handoff only into a note of the task's own is not enough by itself:
any note can be linked to a second task afterwards. It is done besides
(:func:`_note_to_write`), so that a handoff does not land in a document other
tasks work from.

What it does not do. It does not judge the content: a handoff that says
nothing true passes, and is the checker's to find. It does not know whether
the work went on after it was written: one handoff per worker and round is
asked for, not one per possession. A session that dies writes none, and what
remains is the last one it wrote before, partial or not. And it is not the
coordination handoff of docs/adr/0025 (``models.task_handoff``), a message
along a dependency edge.
"""

from __future__ import annotations

import datetime as dt
import re
import uuid
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from enum import StrEnum

from pydantic import BaseModel, Field, ValidationError, field_validator, model_validator
from sqlalchemy import ColumnElement, and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from mycelium_core.errors import ConflictError, NotFoundError, UnprocessableError
from mycelium_core.i18n import DEFAULT_LOCALE, MessageCode, catalogue_texts, render
from mycelium_core.models.activity_log import ActivityLog
from mycelium_core.models.agent_worker import AgentWorker
from mycelium_core.models.entity_revision import EntityRevision
from mycelium_core.models.memory_blob import MemoryBlob
from mycelium_core.models.note import Note
from mycelium_core.models.note_link import NoteTaskLink
from mycelium_core.models.note_part import NotePart
from mycelium_core.models.task import Task
from mycelium_core.models.task_move import TaskMove
from mycelium_core.models.user import User
from mycelium_core.models.work_handoff_basis import WorkHandoffBasis
from mycelium_core.services import caller as caller_svc
from mycelium_core.services import contracts as contracts_svc
from mycelium_core.services import note_links as note_links_svc
from mycelium_core.services import note_parts as parts_svc
from mycelium_core.services import notes as notes_svc


class HandoffSection(StrEnum):
    """The five headings, in the order they are written."""

    done = "done"
    remaining = "remaining"
    decided = "decided"
    doubts = "doubts"
    outside = "outside"


_HEADINGS: Mapping[HandoffSection, MessageCode] = {
    HandoffSection.done: MessageCode.HANDOFF_DONE,
    HandoffSection.remaining: MessageCode.HANDOFF_REMAINING,
    HandoffSection.decided: MessageCode.HANDOFF_DECIDED,
    HandoffSection.doubts: MessageCode.HANDOFF_DOUBTS,
    HandoffSection.outside: MessageCode.HANDOFF_OUTSIDE,
}


# What an editor's smart quotes turn the apostrophe of a heading into.
_CURLY = "\u2019"


def _key(text: str) -> str:
    return " ".join(text.replace(_CURLY, "'").split()).casefold()


def _any_of(code: MessageCode) -> str:
    return "|".join(re.escape(t) for t in catalogue_texts(code))


# A heading is recognised in every language of the catalogue, whatever the
# reader's: a work note is written in by people and agents who do not share one.
_SECTION_OF: Mapping[str, HandoffSection] = {
    _key(label): section for section, code in _HEADINGS.items() for label in catalogue_texts(code)
}
_EMPTY = frozenset(_key(t) for t in catalogue_texts(MessageCode.HANDOFF_NOTHING))

_HEADING = re.compile(r"^ {0,3}#{1,6}[ \t]+(?P<label>.+?)[ \t]*:?[ \t]*#*[ \t]*$")
_FENCE = re.compile(r"^ {0,3}(?P<mark>`{3,}|~{3,})(?P<rest>.*)$")
# The two lines :func:`_render_outside` writes for one entry.
_WHAT = re.compile(r"^- (?P<what>.+)$")
_STATE = re.compile(rf"^  - (?:{_any_of(MessageCode.HANDOFF_STATE)}): (?P<state>.+)$")
_REREAD = re.compile(
    rf"^  - (?:{_any_of(MessageCode.HANDOFF_REREAD)}): "
    r"(?P<ticks>`+)(?P<command>.+?)(?P=ticks)$"
)


def _one_line(value: str) -> str:
    value = value.strip()
    if not value or len(value.splitlines()) != 1:
        raise ValueError("one non-empty line")
    return value


class DoneItem(BaseModel):
    """One thing done, with its proof by reference rather than by assurance."""

    what: str = Field(min_length=1, max_length=4000, description="What was done.")
    sha: str | None = Field(
        default=None, pattern=r"^[0-9a-fA-F]{7,64}$", description="The commit that has it."
    )
    command: str | None = Field(
        default=None, max_length=2000, description="The command that shows it, on one line."
    )
    exit_code: int | None = Field(default=None, description="What that command exited with.")
    assertion: int | None = Field(
        default=None, ge=1, description="The number of the contract's assertion it answers."
    )

    _command = field_validator("command")(lambda v: v if v is None else _one_line(v))

    @model_validator(mode="after")
    def _exit_of_a_command(self) -> DoneItem:
        if self.exit_code is not None and self.command is None:
            raise ValueError("exit_code is the exit code of a command: name it")
        return self


class OutsideItem(BaseModel):
    """One effect or resource that lives outside the hub."""

    what: str = Field(
        max_length=1000,
        description="What it is, on one line: a process or job left running, a CI run, a "
        "deploy, a pushed branch or tag, a cluster, a server.",
    )
    state: str = Field(max_length=2000, description="Its state as you write, on one line.")
    command: str = Field(
        max_length=2000,
        description="The command that reads its state again, on one line (gh run view, "
        "git ls-remote, k3d cluster list, kubectl get). It reads; it changes nothing. Never "
        "a secret: name its environment variable.",
    )

    _lines = field_validator("what", "state", "command")(_one_line)


class HandoffIn(BaseModel):
    """What a handoff says. Every section is asked for, so that an empty one
    is a statement and not an omission."""

    done: list[DoneItem] = Field(
        min_length=1,
        max_length=200,
        description="What was done in this round, each with its proof: sha, command and exit "
        "code, number of the contract's assertion. Nothing done is said as one entry.",
    )
    remaining: str = Field(
        max_length=20000, description="What remains, the exact next step first. Empty: nothing."
    )
    decided: str = Field(
        max_length=20000,
        description="What was decided and why, conversations included. Empty: nothing.",
    )
    doubts: str = Field(
        max_length=20000,
        description="What you are not sure of, and any question you were about to ask. "
        "Empty: none.",
    )
    outside: list[OutsideItem] = Field(
        max_length=100,
        description="What lives outside Mycelium because of this work, with the command that "
        "reads its state again. Writes to Mycelium do not belong here. Empty: nothing.",
    )
    memory_ids: list[uuid.UUID] = Field(
        default_factory=list,
        max_length=50,
        description="The memories this handoff relies on, by full id. If the work is sent back, "
        "a new session is given this handoff only together with them and the work note.",
    )


#: The arguments, for the prompt of a model that has no tool schema to read.
ARGS_HINT = (
    '{"done": [{"what", "sha"?, "command"?, "exit_code"?, "assertion"?}], "remaining": "...", '
    '"decided": "...", "doubts": "...", "outside": [{"what", "state", "command"}], '
    '"memory_ids"?: ["<full memory id>"]}'
)


def from_model(args: object) -> HandoffIn:
    """The handoff a hosted model wrote as JSON. One that does not have the
    form is refused with what is wrong, for the model to write it again."""
    try:
        return HandoffIn.model_validate(args)
    except ValidationError as exc:
        wrong = "; ".join(
            f"{'.'.join(str(x) for x in e['loc']) or 'handoff'}: {e['msg']}" for e in exc.errors()
        )
        raise UnprocessableError(MessageCode.TASK_HANDOFF_INVALID, detail=wrong) from exc


# ---------------------------------------------------------------------------
# The shape
# ---------------------------------------------------------------------------


def _unfenced(lines: list[str]) -> Iterator[tuple[int, bool]]:
    """Each line's index and whether it is outside a fenced code block."""
    mark = ""
    for i, line in enumerate(lines):
        m = _FENCE.match(line)
        if mark:
            yield i, False
            if m and not m["rest"].strip() and m["mark"][0] == mark[0]:
                mark = "" if len(m["mark"]) >= len(mark) else mark
        elif m and not (m["mark"][0] == "`" and "`" in m["rest"]):
            mark = m["mark"]
            yield i, False
        else:
            yield i, True


def _section_at(line: str) -> HandoffSection | None:
    m = _HEADING.match(line)
    return _SECTION_OF.get(_key(m["label"])) if m else None


def _as_content(text: str) -> str:
    """``text`` with no line that would be read as one of the headings."""
    lines = text.strip().splitlines()
    for i, plain in _unfenced(lines):
        if plain and _section_at(lines[i]) is not None:
            lines[i] = lines[i].replace("#", "\\#", 1)
    return "\n".join(lines)


def _code(command: str) -> str:
    """A code span holding ``command``, whatever backticks it has."""
    longest = max((len(run) for run in re.findall(r"`+", command)), default=0)
    ticks = "`" * (longest + 1)
    pad = " " if command[0] == "`" or command[-1] == "`" else ""
    return f"{ticks}{pad}{command}{pad}{ticks}"


def _render_done(item: DoneItem, locale: str) -> str:
    proof: list[str] = []
    if item.assertion is not None:
        proof.append(render(MessageCode.HANDOFF_ASSERTION, locale, number=item.assertion))
    if item.sha is not None:
        proof.append(_code(item.sha))
    if item.command is not None:
        ran = _code(item.command)
        proof.append(ran if item.exit_code is None else f"{ran} exit {item.exit_code}")
    what = "\n  ".join(_as_content(item.what).splitlines())
    return f"- {what}" + (f"\n  - {', '.join(proof)}" if proof else "")


def _render_outside(item: OutsideItem, locale: str) -> str:
    return (
        f"- {item.what}\n"
        f"  - {render(MessageCode.HANDOFF_STATE, locale)}: {item.state}\n"
        f"  - {render(MessageCode.HANDOFF_REREAD, locale)}: {_code(item.command)}"
    )


def compose(handoff: HandoffIn, locale: str = DEFAULT_LOCALE) -> str:
    """The body of the part: the five headings, each with its content."""
    nothing = render(MessageCode.HANDOFF_NOTHING, locale)
    content = {
        HandoffSection.done: "\n".join(_render_done(i, locale) for i in handoff.done),
        HandoffSection.remaining: _as_content(handoff.remaining),
        HandoffSection.decided: _as_content(handoff.decided),
        HandoffSection.doubts: _as_content(handoff.doubts),
        HandoffSection.outside: "\n".join(_render_outside(i, locale) for i in handoff.outside),
    }
    return "\n\n".join(
        f"## {render(code, locale)}\n\n{content[section] or nothing}"
        for section, code in _HEADINGS.items()
    )


@dataclass(frozen=True, slots=True)
class Sections:
    """A part read as a handoff: the text under each heading ("" for one that
    says there is nothing), and the entries of ``outside`` that have the form
    :func:`compose` writes. Text in another form stays in the text."""

    text: Mapping[HandoffSection, str]
    outside: tuple[OutsideItem, ...]


def _parse_outside(text: str) -> tuple[OutsideItem, ...]:
    found: list[OutsideItem] = []
    lines = text.splitlines()
    for i in range(len(lines) - 2):
        what, state, reread = (
            _WHAT.match(lines[i]),
            _STATE.match(lines[i + 1]),
            _REREAD.match(lines[i + 2]),
        )
        if what and state and reread:
            command = reread["command"]
            if command.startswith(" `") or command.endswith("` "):
                command = command[1:-1]
            found.append(OutsideItem(what=what["what"], state=state["state"], command=command))
    return tuple(found)


def parse(body: str) -> Sections | None:
    """``body`` as a handoff, or None when it is not one: each of the five
    headings is there, at any level, in any order and in any language of the
    catalogue, and something is written under ``done``."""
    lines = body.splitlines()
    collected: dict[HandoffSection, list[str]] = {}
    current: list[str] | None = None
    for i, plain in _unfenced(lines):
        section = _section_at(lines[i]) if plain else None
        if section is not None and section not in collected:
            current = collected.setdefault(section, [])
        elif current is not None:
            current.append(lines[i])
    if len(collected) != len(HandoffSection):
        return None
    text = {s: "\n".join(content).strip() for s, content in collected.items()}
    if not text[HandoffSection.done]:
        return None
    text = {s: "" if _key(t) in _EMPTY else t for s, t in text.items()}
    return Sections(text=text, outside=_parse_outside(text[HandoffSection.outside]))


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class WorkHandoff:
    """A handoff as it is read back. ``worker_id`` is the worker the database
    recorded at the write, None for a person's."""

    task_id: uuid.UUID
    note_id: uuid.UUID
    part_id: uuid.UUID
    written_at: dt.datetime
    updated_at: dt.datetime
    worker_id: uuid.UUID | None
    worker_label: str | None
    this_round: bool
    sections: Sections


def _of_this_round() -> ColumnElement[bool]:
    """The activity row is of the task's current round: not before the move
    that began it, as a clause correlated on ``Task``.

    The round is ``Task.check_round`` (migration 0100): it moves when the work
    leaves a checking station or is reopened. Both are rows of ``task_moves``,
    the first a move from a station, the second the last move recorded under
    an earlier ``work_round``. Read from the moves, whose instant is the
    database's as the activity row's is."""
    began = (
        select(func.max(TaskMove.moved_at))
        .where(
            TaskMove.task_id == Task.id,
            TaskMove.kind == "move",
            or_(TaskMove.from_station.is_(True), TaskMove.work_round < Task.work_round),
        )
        .correlate(Task)
        .scalar_subquery()
    )
    return ActivityLog.ts >= func.coalesce(began, Task.created_at)


def _has_outside_heading() -> ColumnElement[bool]:
    """A cheap narrowing before :func:`parse`, so a long work note is not
    read whole to find its handoffs."""
    return or_(
        *(
            func.replace(NotePart.body, _CURLY, "'").icontains(label, autoescape=True)
            for label in catalogue_texts(MessageCode.HANDOFF_OUTSIDE)
        )
    )


#: The activity rows of a part that may name its task: its creation, and the
#: attribution migration 0110 added for a part created before that was recorded.
_NAMES_TASK = ("create", "attribute")


def _names_a_task(task_id: uuid.UUID | None = None) -> ColumnElement[bool]:
    """The activity log says which task the part was written for, and that it
    is ``task_id`` when one is given. A part whose rows name no task is
    nobody's handoff, whatever its note is linked to now; the module docstring
    says why."""
    named = aliased(ActivityLog)
    task = named.diff["task_id"].astext
    return (
        select(named.id)
        .where(
            named.org_id == NotePart.org_id,
            named.entity == "note_part",
            named.entity_id == NotePart.id,
            named.action.in_(_NAMES_TASK),
            task.is_not(None) if task_id is None else task == str(task_id),
        )
        .exists()
    )


async def _find(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    task_id: uuid.UUID,
    where: ColumnElement[bool] | None = None,
) -> WorkHandoff | None:
    """The last handoff of the task in the notes linked to it, by when it was
    written."""
    note_ids = await note_links_svc.notes_for_task(
        session, org_id=org_id, task_id=task_id, kinds=("artifact",)
    )
    if not note_ids:
        return None
    stmt = (
        select(NotePart, ActivityLog.worker_id, AgentWorker.label, _of_this_round())
        .select_from(NotePart)
        .join(Task, Task.id == task_id)
        # A part migration 0110 attributed may have a creation row that names
        # no worker, from before workers: readable, and no worker's.
        .outerjoin(
            ActivityLog,
            and_(
                ActivityLog.entity == "note_part",
                ActivityLog.entity_id == NotePart.id,
                ActivityLog.action == "create",
            ),
        )
        .outerjoin(AgentWorker, AgentWorker.id == ActivityLog.worker_id)
        .where(NotePart.note_id.in_(note_ids), _names_a_task(task_id), _has_outside_heading())
        .order_by(NotePart.created_at.desc(), NotePart.ord.desc(), NotePart.id)
    )
    if where is not None:
        stmt = stmt.where(where)
    for part, worker_id, label, this_round in (await session.execute(stmt)).all():
        sections = parse(part.body)
        if sections is not None:
            return WorkHandoff(
                task_id=task_id,
                note_id=part.note_id,
                part_id=part.id,
                written_at=part.created_at,
                updated_at=part.updated_at,
                worker_id=worker_id,
                worker_label=label,
                this_round=bool(this_round),
                sections=sections,
            )
    return None


@dataclass(frozen=True, slots=True)
class StrayHandoff:
    """A part in the form of a handoff that no task was recorded for."""

    note_id: uuid.UUID
    part_id: uuid.UUID


async def of_no_task(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    task_id: uuid.UUID,
    since: WorkHandoff | None,
) -> StrayHandoff | None:
    """The last part in the task's notes that is a handoff and nobody's,
    written or edited after ``since``, the task's own last one.

    It is told and never read as the task's. The case it exists for: a note
    opened on its own, its first part saved, linked to the task afterwards
    and a handoff typed in it. Whoever typed it takes it for handed over, and
    the links of now would only guess that it was. A handoff written again
    under the task is newer, and ends the telling."""
    note_ids = await note_links_svc.notes_for_task(
        session, org_id=org_id, task_id=task_id, kinds=("artifact",)
    )
    if not note_ids:
        return None
    stmt = (
        select(NotePart.note_id, NotePart.id, NotePart.body)
        .where(NotePart.note_id.in_(note_ids), ~_names_a_task(), _has_outside_heading())
        .order_by(NotePart.updated_at.desc(), NotePart.id)
    )
    if since is not None:
        stmt = stmt.where(NotePart.updated_at > since.written_at)
    for note_id, part_id, body in (await session.execute(stmt)).all():
        if parse(body) is not None:
            return StrayHandoff(note_id=note_id, part_id=part_id)
    return None


async def latest(
    session: AsyncSession, *, org_id: uuid.UUID, task_id: uuid.UUID
) -> WorkHandoff | None:
    """The last handoff written on the task, whoever wrote it and whichever
    round it is of: what the next one to take the task reads, whether the
    lease it was written under was released or expired."""
    return await _find(session, org_id=org_id, task_id=task_id)


def context_block(handoff: WorkHandoff, locale: str = DEFAULT_LOCALE) -> str:
    """The handoff as the context of a task carries it: what lives outside
    the hub first, with the instruction to read its state again, then the rest
    in the order it was written. Outside first because it is the one section
    that goes stale by itself: everything else is as true as when it was
    written."""
    nothing = render(MessageCode.HANDOFF_NOTHING, locale)
    text = handoff.sections.text
    outside = text[HandoffSection.outside]
    blocks = [
        f"## {render(MessageCode.HANDOFF_OUTSIDE, locale)}",
        f"{render(MessageCode.HANDOFF_REREAD_FIRST, locale)}\n\n{outside}" if outside else nothing,
    ]
    for section, code in _HEADINGS.items():
        if section is not HandoffSection.outside:
            blocks += [f"## {render(code, locale)}", text[section] or nothing]
    return "\n\n".join(blocks)


class NoBasis(StrEnum):
    """Why the notes a handoff was written on cannot be given with it."""

    #: Written before they were recorded, or shaped by hand with the note tools.
    unrecorded = "unrecorded"
    #: Recorded, and there were none: no other text in the work note and no
    #: memory named.
    empty = "empty"
    #: Recorded, and no longer all there: a part or a memory deleted since,
    #: or the revision past its retention.
    gone = "gone"


@dataclass(frozen=True, slots=True)
class BasisNote:
    """One part of the work note as it stood when the handoff was written."""

    title: str | None
    body: str


@dataclass(frozen=True, slots=True)
class Basis:
    """The notes a handoff was written on, all of them."""

    recorded_at: dt.datetime
    notes: tuple[BasisNote, ...]
    memories: tuple[MemoryBlob, ...]


async def basis(session: AsyncSession, *, handoff: WorkHandoff) -> Basis | NoBasis:
    """The notes ``handoff`` was written on, whole, or why there are none.

    Read from the revision, so a note edited since is given as its author had
    it. A part or a memory deleted since is not given back from history:
    somebody threw it away, and what is left is not what the handoff was
    written on. Other handoffs in the work note are not notes: giving an
    earlier one here would hand over, as the notes of this one, what
    the rule on failed rounds keeps out."""
    row = (
        await session.execute(
            select(WorkHandoffBasis).where(WorkHandoffBasis.part_id == handoff.part_id)
        )
    ).scalar_one_or_none()
    if row is None:
        return NoBasis.unrecorded
    snapshot = (
        await session.execute(
            select(EntityRevision.snapshot).where(EntityRevision.id == row.note_revision_id)
        )
    ).scalar_one_or_none()
    if snapshot is None:
        return NoBasis.gone
    written = [
        p
        for p in snapshot["parts"]
        if p["id"] != str(handoff.part_id) and p["body"].strip() and parse(p["body"]) is None
    ]
    part_ids = [uuid.UUID(p["id"]) for p in written]
    live = set(
        (await session.execute(select(NotePart.id).where(NotePart.id.in_(part_ids)))).scalars()
    )
    found = (
        await session.execute(
            select(MemoryBlob)
            .where(MemoryBlob.id.in_(row.memory_ids))
            .order_by(MemoryBlob.created_at, MemoryBlob.id)
        )
    ).scalars()
    memories = tuple(found.all())
    if live != set(part_ids) or len(memories) != len(row.memory_ids):
        return NoBasis.gone
    if not written and not memories:
        return NoBasis.empty
    return Basis(
        recorded_at=row.created_at,
        notes=tuple(BasisNote(title=p["title"], body=p["body"]) for p in written),
        memories=memories,
    )


# ---------------------------------------------------------------------------
# Writing
# ---------------------------------------------------------------------------


async def _note_to_write(
    session: AsyncSession, *, org_id: uuid.UUID, actor_id: uuid.UUID, task_id: uuid.UUID
) -> uuid.UUID:
    """The oldest note linked to the task alone, created when it has none. One
    the caller may not write (promoted, or protected from an agent) is passed
    over for another of the task's, or a new one: a model that could not
    write its handoff could not leave the task. One linked to another task as
    well is passed over the same way: it is the other task's document too."""
    linked = await note_links_svc.notes_for_task(
        session, org_id=org_id, task_id=task_id, kinds=("artifact",)
    )
    if not linked:
        note = await notes_svc.get_or_create_work_note(
            session, org_id=org_id, actor_id=actor_id, task_id=task_id
        )
        return note.id
    stmt = (
        select(Note.id)
        .where(
            Note.id.in_(linked),
            Note.promoted_at.is_(None),
            ~select(NoteTaskLink.id)
            .where(
                NoteTaskLink.note_id == Note.id,
                NoteTaskLink.kind == "artifact",
                NoteTaskLink.task_id != task_id,
            )
            .exists(),
        )
        .order_by(Note.created_at, Note.id)
        .limit(1)
    )
    if (await caller_svc.current(session)).is_model:
        stmt = stmt.where(Note.protected.is_(False))
    writable = (await session.execute(stmt)).scalar_one_or_none()
    if writable is not None:
        return writable
    note = await notes_svc.create_note_for_task(
        session, org_id=org_id, actor_id=actor_id, task_id=task_id
    )
    return note.id


async def write(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    task_id: uuid.UUID,
    handoff: HandoffIn,
) -> WorkHandoff:
    """Append a handoff to the task's work note, under the call's worker.

    It can be written at any moment of the work, and again: the last one is
    what the next reader gets. Written in the language of the person the
    caller acts for, whose note it is. An assertion it names must be one of
    the contract's, and a memory it names one the caller can read."""
    memory_ids = list(dict.fromkeys(handoff.memory_ids))
    if memory_ids:
        known_ids = set(
            (
                await session.execute(select(MemoryBlob.id).where(MemoryBlob.id.in_(memory_ids)))
            ).scalars()
        )
        if known_ids != set(memory_ids):
            raise NotFoundError(MessageCode.MEMORY_NOT_FOUND)
    named = {i.assertion for i in handoff.done if i.assertion is not None}
    if named:
        revision = await contracts_svc.in_force(session, task_id=task_id)
        known = {int(a["number"]) for a in revision.assertions} if revision is not None else set()
        if unknown := named - known:
            raise UnprocessableError(
                MessageCode.TASK_HANDOFF_ASSERTION_UNKNOWN,
                numbers=", ".join(str(n) for n in sorted(unknown)),
            )
    language = (
        await session.execute(select(User.language).where(User.id == actor_id))
    ).scalar_one_or_none()
    locale = language or DEFAULT_LOCALE
    body = compose(handoff, locale)
    read_back = parse(body)
    if read_back is None or read_back.outside != tuple(handoff.outside):
        # A code fence left open swallows the headings after it.
        raise UnprocessableError(MessageCode.TASK_HANDOFF_UNREADABLE)
    part = await parts_svc.create_part(
        session,
        org_id=org_id,
        actor_id=actor_id,
        note_id=await _note_to_write(session, org_id=org_id, actor_id=actor_id, task_id=task_id),
        title=render(MessageCode.HANDOFF_TITLE, locale),
        body=body,
        for_task_id=task_id,
    )
    written = await _find(session, org_id=org_id, task_id=task_id, where=NotePart.id == part.id)
    if written is None:
        raise UnprocessableError(MessageCode.TASK_HANDOFF_UNREADABLE)
    # The revision the part's creation has just written: the note as it stands
    # with the handoff in it, whatever is edited afterwards.
    revision_id = (
        await session.execute(
            select(EntityRevision.id)
            .where(
                EntityRevision.entity_kind == "note",
                EntityRevision.entity_id == part.note_id,
                EntityRevision.snapshot.contains({"parts": [{"id": str(part.id)}]}),
            )
            .order_by(EntityRevision.last_edit_at.desc(), EntityRevision.id)
            .limit(1)
        )
    ).scalar_one()
    session.add(
        WorkHandoffBasis(
            org_id=org_id, part_id=part.id, note_revision_id=revision_id, memory_ids=memory_ids
        )
    )
    await session.flush()
    return written


# ---------------------------------------------------------------------------
# The gate
# ---------------------------------------------------------------------------


async def assert_written(
    session: AsyncSession, *, org_id: uuid.UUID, task_id: uuid.UUID, worker_id: uuid.UUID | None
) -> None:
    """Refuse a model that leaves the task with no handoff of its own in this
    round. Asked where a model passes work on for checking
    (``tasks.set_state``) or gives a task back (``task_leases.release``,
    ``agent_workers.close_worker``). A person and the system are not asked.

    Its own: written by ``worker_id``, read from the activity row of the
    part's creation. Editing somebody else's does not make it one's own. A
    model with no worker (none was asked of it) is matched by its credential,
    so it is never asked for something it has no way to write.

    When a handoff nobody's stands in the task's notes the refusal names it:
    whoever typed it there believes it is written."""
    caller = await caller_svc.current(session)
    if not caller.is_model:
        return
    mine = (
        ActivityLog.worker_id == worker_id
        if worker_id is not None
        else and_(
            ActivityLog.worker_id.is_(None),
            ActivityLog.actor_kind == caller.kind,
            ActivityLog.actor_subject_id.is_not_distinct_from(caller.subject_id),
        )
    )
    await session.flush()
    found = await _find(session, org_id=org_id, task_id=task_id, where=and_(mine, _of_this_round()))
    if found is not None:
        return
    last = await latest(session, org_id=org_id, task_id=task_id)
    stray = await of_no_task(session, org_id=org_id, task_id=task_id, since=last)
    if stray is not None:
        raise ConflictError.worded(
            MessageCode.TASK_HANDOFF_MISSING,
            MessageCode.TASK_HANDOFF_MISSING_OF_NO_TASK,
            task_id=str(task_id),
            note_id=str(stray.note_id),
            part_id=str(stray.part_id),
        )
    raise ConflictError(MessageCode.TASK_HANDOFF_MISSING, task_id=str(task_id))


__all__ = [
    "ARGS_HINT",
    "Basis",
    "BasisNote",
    "DoneItem",
    "HandoffIn",
    "HandoffSection",
    "NoBasis",
    "OutsideItem",
    "Sections",
    "StrayHandoff",
    "WorkHandoff",
    "assert_written",
    "basis",
    "compose",
    "context_block",
    "from_model",
    "latest",
    "of_no_task",
    "parse",
    "write",
]
