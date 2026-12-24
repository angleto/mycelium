"""The task operations on the registry (ADR-0068): pins, the verifier and
the work digest.

A pin is a person keeping a task at hand (migration 0027). The pinned list
itself is not an operation of its own: it is the task list with
``pinned=true``, so a pinned task is drawn from the same row every other
list draws, and the filter is one more narrowing of a query that already
exists on both surfaces.

The verifier is who checks a task's work in a checking station, distinct
from its assignee (migration 0060, docs/adr/0102).

The work digest is what happened on a client's or project's tasks in a
window (``services/work_digest``), the material of a progress report.

The contract is what "done" means for a task, as numbered assertions, and
the commitment each attempt at it makes (``services/contracts``, migration
0104, docs/adr/0124): read, revised, and read back revision by revision.

The handoff is what whoever leaves a task says to whoever takes it next
(``services/work_handoff``, docs/adr/0125): written into the task's work
note, and the last one read back.

The steps are the calls an executor made with a step key in the task's
current round (``services/idempotency``), with an outcome on record or not.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import uuid
from collections.abc import Sequence
from typing import Self

from pydantic import AwareDatetime, BaseModel, Field, model_validator

from mycelium_core import text_window
from mycelium_core.i18n import MessageCode, render
from mycelium_core.models.contract import AssertionKind, ContractSection
from mycelium_core.models.dependency import TaskDependency
from mycelium_core.operations import Kind, OpCtx, operation, paging
from mycelium_core.services import contracts as contracts_svc
from mycelium_core.services import handoff_form
from mycelium_core.services import idempotency as idempotency_svc
from mycelium_core.services import task_pins as pins_svc
from mycelium_core.services import tasks as tasks_svc
from mycelium_core.services import waits as waits_svc
from mycelium_core.services import work_digest as digest_svc
from mycelium_core.services import work_handoff as handoff_svc

TASKS = "tasks"


class TaskPinIn(BaseModel):
    task_id: uuid.UUID = Field(description="The task to pin or unpin.")


class TaskPinOut(BaseModel):
    task_id: uuid.UUID
    pinned: bool
    pinned_at: dt.datetime | None = None


@operation(
    "tasks.pin",
    domain=TASKS,
    kind=Kind.WRITE,
    access="tasks:write",
    params=TaskPinIn,
    result=TaskPinOut,
)
async def pin(ctx: OpCtx, p: TaskPinIn) -> TaskPinOut:
    """Pin a task for the person this credential acts for: it is listed
    above the recent tasks, first, until it is unpinned, closed or not.
    Changes nothing on the task. Idempotent: pinning a pinned task keeps the
    original pin time. A task in the bin cannot be pinned."""
    pinned_at = await pins_svc.pin(
        ctx.session, org_id=ctx.org_id, user_id=ctx.actor_id, task_id=p.task_id
    )
    return TaskPinOut(task_id=p.task_id, pinned=True, pinned_at=pinned_at)


@operation(
    "tasks.unpin",
    domain=TASKS,
    kind=Kind.WRITE,
    access="tasks:write",
    params=TaskPinIn,
    result=TaskPinOut,
)
async def unpin(ctx: OpCtx, p: TaskPinIn) -> TaskPinOut:
    """Clear the person's pin on a task. Idempotent, and it works on any
    task, closed or in the bin, so a pin can always be removed."""
    await pins_svc.unpin(ctx.session, org_id=ctx.org_id, user_id=ctx.actor_id, task_id=p.task_id)
    return TaskPinOut(task_id=p.task_id, pinned=False)


class TaskVerifierIn(BaseModel):
    task_id: uuid.UUID = Field(description="The task whose verifier is set.")
    expected_version: int = Field(description="The task's version as last read.")
    verifier_id: uuid.UUID | None = Field(
        default=None,
        description="An identity id, or a member's user id. Leave out, with "
        "verifier_handle, to name nobody.",
    )
    verifier_handle: str | None = Field(
        default=None,
        description="A handle (angelo, @angelo) or a member's login email, instead of verifier_id.",
    )

    @model_validator(mode="after")
    def _one(self) -> Self:
        if self.verifier_id is not None and self.verifier_handle:
            raise ValueError("name the verifier by verifier_id or by verifier_handle, not both")
        return self


class TaskVerifierOut(BaseModel):
    task_id: uuid.UUID
    version: int
    verifier_id: uuid.UUID | None = None
    verifier_handle: str | None = None
    verifier_kind: str | None = None


@operation(
    "tasks.set_verifier",
    domain=TASKS,
    kind=Kind.WRITE,
    access="tasks:write",
    params=TaskVerifierIn,
    result=TaskVerifierOut,
)
async def set_verifier(ctx: OpCtx, p: TaskVerifierIn) -> TaskVerifierOut:
    """Name who checks this task's work when it reaches the checking station
    (verify), or nobody. Not the assignee, who does the work.

    With nobody named, any worker that did not author the work of this round
    checks it and closes it. A person named here asked to check it
    themselves: an agent does not close the task while they are. Name a
    person only when the person asks for it, and write on the task that they
    did. Only a person removes or replaces a person named here
    (task.verifier_person_only)."""
    version, ident = await tasks_svc.set_verifier(
        ctx.session,
        org_id=ctx.org_id,
        actor_id=ctx.actor_id,
        task_id=p.task_id,
        expected_version=p.expected_version,
        verifier_id=p.verifier_id,
        verifier_handle=p.verifier_handle,
    )
    return TaskVerifierOut(
        task_id=p.task_id,
        version=version,
        verifier_id=ident.id if ident is not None else None,
        verifier_handle=ident.handle if ident is not None else None,
        verifier_kind=str(ident.kind.value) if ident is not None else None,
    )


class WorkDigestIn(BaseModel):
    start_from: AwareDatetime = Field(
        description="Start of the window, inclusive. ISO-8601 with a UTC offset between "
        "-12:00 and +14:00 (2026-11-09T00:00:00+01:00): where a day starts is the reader's "
        "call."
    )
    start_to: AwareDatetime = Field(
        description="End of the window, exclusive, same form. At most 92 calendar days "
        "after start_from, each end read on its own offset's clock, so a quarter across a "
        "daylight-saving change is one call."
    )
    client_tag_id: uuid.UUID | None = Field(
        default=None, description="Only the tasks of this client (its client tag)."
    )
    project_tag_id: uuid.UUID | None = Field(
        default=None, description="Only the tasks of this project (its project tag)."
    )
    cursor: str | None = Field(
        default=None,
        description="The next_cursor of the previous page, with the same window and scope.",
    )

    @model_validator(mode="after")
    def _window(self) -> Self:
        if self.start_to <= self.start_from:
            raise ValueError("start_to must be after start_from")
        if not (
            digest_svc.offset_is_real(self.start_from) and digest_svc.offset_is_real(self.start_to)
        ):
            raise ValueError("each end's UTC offset must be between -12:00 and +14:00")
        if digest_svc.window_days(self.start_from, self.start_to) > digest_svc.MAX_WINDOW:
            raise ValueError(f"the window may span at most {digest_svc.MAX_WINDOW.days} days")
        return self


class DigestEventOut(BaseModel):
    at: dt.datetime
    kind: digest_svc.EventKind
    actor: str | None = None
    via_agent: bool = False
    text: str | None = None
    comment_id: uuid.UUID | None = None
    reply_to: uuid.UUID | None = None
    entry_id: uuid.UUID | None = None
    from_state: str | None = None
    to_state: str | None = None
    duration_seconds: int | None = None
    billable: bool | None = None
    running: bool = False
    count: int = 1


class TaskDigestOut(BaseModel):
    task_id: uuid.UUID
    title: str
    state: str | None = None
    state_is_terminal: bool = False
    is_archived: bool = False
    created_at: dt.datetime
    description: str | None = None
    project_tag_id: uuid.UUID | None = None
    project_name: str | None = None
    client_tag_id: uuid.UUID | None = None
    client_name: str | None = None
    seconds: int
    billable_seconds: int
    events: list[DigestEventOut]
    events_from: int = Field(
        default=0,
        description="Where in the task's events this page begins: past 0 the page "
        "continues the task the previous page began, and leaves its description out.",
    )
    events_total: int = Field(
        default=0,
        description="The task's events in the window, over every page, each description "
        "edit one: a page folds consecutive edits into one event with a count.",
    )


class WorkDigestOut(BaseModel):
    start_from: dt.datetime
    start_to: dt.datetime
    as_of: dt.datetime = Field(
        description="The instant the digest is read as of: set by the first page and "
        "carried by the cursor, so every page reads the same digest. What was recorded "
        "after it is on no page; read the digest again for it."
    )
    client_tag_id: uuid.UUID | None = None
    project_tag_id: uuid.UUID | None = None
    withheld: list[str]
    seconds: int = Field(description="The whole window's, over every page.")
    billable_seconds: int = Field(description="The whole window's, over every page.")
    tasks: list[TaskDigestOut]
    next_cursor: str | None = Field(
        default=None, description="Pass back as cursor for the next tasks; null on the last page."
    )
    truncated: bool = False


@operation(
    "tasks.work_digest",
    domain=TASKS,
    kind=Kind.READ,
    # Any of the three: each section of the answer is then filtered by the
    # key that reads it (``OpCtx.may``), and a section the caller may not
    # read is named in ``withheld`` instead of being returned.
    access=frozenset(s.value for s in digest_svc.Section),
    params=WorkDigestIn,
    result=WorkDigestOut,
)
async def work_digest(ctx: OpCtx, p: WorkDigestIn) -> WorkDigestOut:
    """What happened on the tasks of a client or project in a window: the
    material of a progress report, collected, not summarised.

    Every task with something in ``[start_from, start_to)``, each with its
    events: created, state changes, description edits (consecutive ones
    folded, ``count``), work-diary comments in full, and the time entries
    started in the window with their memo: every person's for the owner,
    the caller's own otherwise. Hours count completed entries only; a
    running timer is listed with ``running``. Tasks in the bin are left
    out, archived ones kept. Without client or project, the whole
    workspace. Sections the credential may not read (tasks, comments, time)
    are named in ``withheld``. To write the report, compose from this and
    cite each task.

    Over REST, which the web reads whole, it is one page, every task with
    all its events, most recent activity first, each task's events in the
    order they happened; a cursor there is refused, since none is issued.

    Over MCP the answer comes in pages of at most 24,000 bytes, as many
    tasks as fit: pass ``next_cursor`` back as ``cursor`` for the next,
    until it is null. The pages list the tasks in the order they were
    created, each task's events in the order they were recorded, an order
    no write moves. The first page fixes ``as_of`` and the cursor carries
    it: every page reads the digest as of that instant, so every event
    recorded by then is on exactly one page, whatever is written during the
    walk, and what is recorded after it is on none. The hours are the whole
    window's on every page. A task whose events do not fit one page goes on
    over the next: ``events_total`` says how many it has, and the page that
    continues it says ``events_from`` and leaves out the description it
    already gave. A page folds the consecutive description edits it
    carries, never across two pages. One event larger than a page is a page of its own, and
    its texts are cut to fit: a text cut says ``<field>_truncated`` and its
    whole ``<field>_bytes``, and read_text with its ``<field>_cursor`` reads
    on."""
    readable = frozenset(s for s in digest_svc.Section if ctx.may(s.value))
    paged = ctx.page_bytes is not None
    if p.cursor and not paged:
        # Read whole, the answer issues no cursor, and its order is not the
        # one a cursor is a key in.
        raise paging.invalid("tasks.work_digest", "cursor: only a paged read issues one")
    after = _digest_after(p.cursor)
    d = await digest_svc.digest(
        ctx.session,
        org_id=ctx.org_id,
        actor_id=ctx.actor_id,
        start_from=p.start_from,
        start_to=p.start_to,
        client_tag_id=p.client_tag_id,
        project_tag_id=p.project_tag_id,
        readable=readable,
        as_of=after.as_of if after else None,
        paged=paged,
    )
    units = _digest_units(d.tasks, after)
    out = WorkDigestOut.model_validate(dataclasses.replace(d, tasks=[]), from_attributes=True)
    beside = text_window.wire_size(out.model_dump(mode="json"))
    if units and units[0][1] > 0:
        # The page resumes inside a task: its head again, without what the
        # page that began it gave.
        beside += text_window.wire_size(_digest_head(units[0][0], resumed=True))
    items, out.next_cursor, out.truncated = text_window.page(
        units,
        budget=ctx.page_bytes,
        as_written=lambda u: _digest_unit(*u),
        key=lambda u: [d.as_of, u[0].created_at, u[0].task_id, *u[0].events[u[1]].key],
        beside=beside,
    )
    out.tasks = _digest_rows(items)
    return out


@dataclasses.dataclass(frozen=True, slots=True)
class _DigestAfter:
    """Where a page of the digest resumes: the instant the walk reads the
    digest as of, the task the page before ended in, and the last of its
    events that page gave, each by the key no later write changes."""

    as_of: dt.datetime
    task: tuple[dt.datetime, str]
    event: tuple[dt.datetime, str]


def _digest_after(cursor: str | None) -> _DigestAfter | None:
    if not cursor:
        return None
    as_of, created, task_id, recorded, event_id = paging.keyset(
        "tasks.work_digest", cursor, dt.datetime, dt.datetime, uuid.UUID, dt.datetime, str
    )
    return _DigestAfter(as_of, (created, str(task_id)), (recorded, event_id))


def _digest_units(
    tasks: list[digest_svc.TaskDigest], after: _DigestAfter | None
) -> list[tuple[digest_svc.TaskDigest, int]]:
    """The digest as the units it is paged by, each event of each task in
    the digest's order, from after ``after``.

    The unit is the event, not the task: a task with 250 comments in the
    window was measured at 80,134 bytes as one row, past any page, and
    what made it so long was its events' ids and times, which no text cut
    shortens."""
    units = [(t, i) for t in tasks for i in range(len(t.events))]
    if after is None:
        return units
    return [
        (t, i)
        for t, i in units
        if (k := (t.created_at, str(t.task_id))) > after.task
        or (k == after.task and t.events[i].key > after.event)
    ]


def _digest_head(task: digest_svc.TaskDigest, *, resumed: bool) -> dict[str, object]:
    """A task as a page writes it, without its events."""
    head = TaskDigestOut.model_validate(
        dataclasses.replace(task, events=[]), from_attributes=True
    ).model_dump(mode="json")
    if resumed:
        head["description"] = None
    return head


def _digest_unit(task: digest_svc.TaskDigest, index: int) -> object:
    """What one unit adds to a page: its event, and the task's head with
    the first event."""
    event = DigestEventOut.model_validate(task.events[index], from_attributes=True)
    if index:
        return event.model_dump(mode="json")
    return [_digest_head(task, resumed=False), event.model_dump(mode="json")]


def _digest_rows(units: list[tuple[digest_svc.TaskDigest, int]]) -> list[TaskDigestOut]:
    """The units of a page back into tasks, each with the events this page
    carries of it, description edits folded within the page: a fold never
    spans two pages, so each edit is counted on the one that carries it."""
    groups: list[tuple[digest_svc.TaskDigest, int, list[digest_svc.DigestEvent]]] = []
    for task, index in units:
        if groups and groups[-1][0].task_id == task.task_id:
            groups[-1][2].append(task.events[index])
        else:
            groups.append((task, index, [task.events[index]]))
    rows: list[TaskDigestOut] = []
    for task, first, events in groups:
        row = TaskDigestOut.model_validate(
            dataclasses.replace(task, events=digest_svc.fold_description_edits(events)),
            from_attributes=True,
        )
        row.events_from, row.events_total = first, len(task.events)
        if first:
            row.description = None
        rows.append(row)
    return rows


class ContractTaskIn(BaseModel):
    task_id: uuid.UUID = Field(description="The task whose contract is read.")


class ContractAssertionOut(BaseModel):
    number: int
    kind: AssertionKind = Field(
        description="command: passes when its command exits 0, read by the server. judgment: "
        "the checker decides pass, fail or inconclusive."
    )
    statement: str
    command: str | None = None


class ContractRevisionOut(BaseModel):
    revision: int
    assertions: list[ContractAssertionOut]
    sections: dict[ContractSection, str]
    author_class: str = Field(
        description="person, model, or system: the contract of a prose task, read from its "
        "description when the work was taken."
    )
    author_identity_id: uuid.UUID | None
    worker_id: uuid.UUID | None
    reason: str | None
    work_round: int
    check_round: int
    created_at: dt.datetime


class CommitmentOut(BaseModel):
    check_round: int = Field(description="The attempt: the task's check_round.")
    work_round: int
    state: str = Field(
        description="conditional, detached (taken: the contract is frozen), pending (a person "
        "is asked), satisfied, violated, expired or terminated. The last four have no exit."
    )
    contract_revision: int | None = Field(description="The revision frozen at the detach.")
    base_sha: str | None
    repository: str | None
    detached_at: dt.datetime | None
    detached_by_worker_id: uuid.UUID | None
    ended_at: dt.datetime | None
    verification_id: uuid.UUID | None = Field(description="The check that ended it.")


class CompletenessOut(BaseModel):
    score: int
    of: int
    missing: list[str] = Field(
        description="The sections it does not say (goal, scope, io, data, edge_cases, "
        "constraints, non_changes) and acceptance, when no assertion was written. Informs; "
        "refuses nothing."
    )


class ContractOut(BaseModel):
    task_id: uuid.UUID
    contract: ContractRevisionOut | None = Field(
        description="The revision in force; null when none was written."
    )
    implicit: bool = Field(
        description="No revision was written and the task is a person's prose: its contract is "
        "one judgment, the acceptance its description states, written when it is taken."
    )
    ready: bool = Field(description="Whether an agent may take it: it has a contract.")
    commitment: CommitmentOut | None = Field(description="The current attempt's commitment.")
    completeness: CompletenessOut


def _revision_out(r: object) -> ContractRevisionOut:
    return ContractRevisionOut.model_validate(r, from_attributes=True)


def _commitment_out(c: object) -> CommitmentOut:
    return CommitmentOut.model_validate(c, from_attributes=True)


async def _contract_out(ctx: OpCtx, task_id: uuid.UUID) -> ContractOut:
    view = await contracts_svc.read(
        ctx.session, org_id=ctx.org_id, actor_id=ctx.actor_id, task_id=task_id
    )
    return ContractOut(
        task_id=task_id,
        contract=_revision_out(view.revision) if view.revision is not None else None,
        implicit=view.implicit,
        ready=view.revision is not None or view.implicit,
        commitment=_commitment_out(view.commitment) if view.commitment is not None else None,
        completeness=CompletenessOut(
            score=view.completeness.score,
            of=view.completeness.of,
            missing=view.completeness.missing,
        ),
    )


@operation(
    "tasks.contract_get",
    domain=TASKS,
    kind=Kind.READ,
    access="tasks:read",
    params=ContractTaskIn,
    result=ContractOut,
)
async def contract_get(ctx: OpCtx, p: ContractTaskIn) -> ContractOut:
    """The task's contract: its numbered assertions, each a command that
    passes by exiting 0 or a judgment; the current attempt's commitment (the
    contract frozen when the work was taken, with its base commit); and how
    complete it is. A checker reports the check of every assertion, by
    number, in the report of the move that ends its check."""
    return await _contract_out(ctx, p.task_id)


class ContractSetIn(BaseModel):
    task_id: uuid.UUID = Field(description="The task whose contract is revised.")
    assertions: list[contracts_svc.ContractAssertion] = Field(
        min_length=1,
        max_length=100,
        description="Numbered assertions: kind command binds the command it passes by "
        "(exit 0), kind judgment the checker decides.",
    )
    sections: dict[ContractSection, str] = Field(
        default_factory=dict,
        description="Optional: goal, scope, io, data, edge_cases, constraints, non_changes.",
    )
    reason: str | None = Field(
        default=None, max_length=4000, description="Why it changes, kept with the revision."
    )


@operation(
    "tasks.contract_set",
    domain=TASKS,
    kind=Kind.WRITE,
    access="tasks:write",
    params=ContractSetIn,
    result=ContractOut,
)
async def contract_set(ctx: OpCtx, p: ContractSetIn) -> ContractOut:
    """Write a revision of the task's contract: numbered assertions, each a
    command (passes by exiting 0) or a judgment, and optionally the
    sections (goal, scope, io, data, edge_cases, constraints, non_changes).
    Every revision is kept, with who wrote it. Once the work is taken the
    contract is frozen: a person revises it, and an agent only under a
    worker that is no author of the round and does not hold it in a
    checking station (task.contract_frozen); a worker that revises it then
    does not close that attempt."""
    await contracts_svc.revise(
        ctx.session,
        org_id=ctx.org_id,
        actor_id=ctx.actor_id,
        task_id=p.task_id,
        contract=contracts_svc.ContractIn(assertions=p.assertions, sections=p.sections),
        reason=p.reason,
    )
    return await _contract_out(ctx, p.task_id)


class ContractHistoryOut(BaseModel):
    task_id: uuid.UUID
    revisions: list[ContractRevisionOut]
    commitments: list[CommitmentOut]


@operation(
    "tasks.contract_history",
    domain=TASKS,
    kind=Kind.READ,
    access="tasks:read",
    params=ContractTaskIn,
    result=ContractHistoryOut,
)
async def contract_history(ctx: OpCtx, p: ContractTaskIn) -> ContractHistoryOut:
    """Every revision of the task's contract, with who wrote it and when,
    and the commitment of every attempt at it, oldest first."""
    revisions, commitments = await contracts_svc.history(
        ctx.session, org_id=ctx.org_id, actor_id=ctx.actor_id, task_id=p.task_id
    )
    return ContractHistoryOut(
        task_id=p.task_id,
        revisions=[_revision_out(r) for r in revisions],
        commitments=[_commitment_out(c) for c in commitments],
    )


class TaskStepsIn(BaseModel):
    task_id: uuid.UUID = Field(description="The task whose steps are read.")
    cursor: str | None = Field(default=None, description="The next_cursor of the previous page.")


class TaskStepOut(BaseModel):
    id: uuid.UUID
    key: str = Field(description="The idempotency key the call was made with.")
    step: str
    call: int
    operation: str = Field(description="The operation the key was claimed for.")
    started_at: dt.datetime
    answered: bool = Field(
        description="Whether its outcome is on record. false: repeat the call with its key, "
        "when it is yours, and it is applied once."
    )
    yours: bool = Field(
        description="Whether the account you act for claimed it: another's key, repeated under "
        "yours, would be applied a second time."
    )


class TaskStepsOut(BaseModel):
    task_id: uuid.UUID
    check_round: int = Field(description="The round they were made in: the task's current one.")
    key_form: str = Field(description="How a step's key is written in this round.")
    items: list[TaskStepOut]
    next_cursor: str | None = Field(
        default=None, description="Pass back as cursor for the next steps; null on the last page."
    )
    truncated: bool = False


@operation(
    "tasks.steps",
    domain=TASKS,
    kind=Kind.READ,
    access="tasks:read",
    params=TaskStepsIn,
    result=TaskStepsOut,
)
async def steps(ctx: OpCtx, p: TaskStepsIn) -> TaskStepsOut:
    """The calls made with a step key in the task's current round, oldest
    first: which step each is, when it began, and whether its outcome is on
    record. One without an outcome was started and nobody knows how it ended:
    do it first, repeating the call with its key. What the context of a take
    leaves out of its steps is here."""
    task = await tasks_svc.get_task(ctx.session, org_id=ctx.org_id, task_id=p.task_id)
    claims = await idempotency_svc.round_claims(
        ctx.session, task_id=task.id, check_round=task.check_round
    )
    after = paging.moment_and_id("tasks.steps", p.cursor)
    rows = [
        TaskStepOut(
            id=c.id,
            key=key.raw,
            step=key.step,
            call=key.call,
            operation=c.endpoint,
            started_at=c.created_at,
            answered=c.response_snapshot is not None,
            yours=c.actor_id == ctx.actor_id,
        )
        for key, c in claims
        if after is None or (c.created_at, c.id) > after
    ]
    out = TaskStepsOut(
        task_id=task.id,
        check_round=task.check_round,
        key_form=idempotency_svc.step_key_form(task.id, task.check_round),
        items=[],
    )
    out.items, out.next_cursor, out.truncated = text_window.page(
        rows,
        budget=ctx.page_bytes,
        as_written=lambda r: r.model_dump(mode="json"),
        key=lambda r: [r.started_at, r.id],
        beside=text_window.wire_size(out.model_dump(mode="json")),
    )
    return out


class TaskHoldsIn(BaseModel):
    task_id: uuid.UUID = Field(description="The task whose waits are read.")
    cursor: str | None = Field(default=None, description="The next_cursor of the previous page.")


class TaskHoldOut(waits_svc.Why):
    """One wait that keeps the task from starting now."""

    dependency_id: uuid.UUID = Field(description="What ending the wait takes.")
    predecessor_id: uuid.UUID = Field(description="The task waited for.")
    predecessor_title: str
    predecessor_state: str


class TaskHoldsOut(BaseModel):
    task_id: uuid.UUID
    items: list[TaskHoldOut]
    next_cursor: str | None = Field(
        default=None, description="Pass back as cursor for the next waits; null on the last page."
    )
    truncated: bool = False


@operation(
    "tasks.holds",
    domain=TASKS,
    kind=Kind.READ,
    access="tasks:read",
    params=TaskHoldsIn,
    result=TaskHoldsOut,
)
async def holds(ctx: OpCtx, p: TaskHoldsIn) -> TaskHoldsOut:
    """What keeps a task from starting now, newest wait first: each task it
    waits for, why, who set the wait and the ``dependency_id`` that ends it.
    The ``held_back_by`` of a task, read on where an answer names too many to
    say each whole."""
    # It has the fields ``held_back_by`` has and no more, so that the scope a
    # task is read with is enough: ``list_dependencies``, which the cut named
    # before, asks for ``dependencies:read``, and a caller with ``tasks:read``
    # alone lost the reason and the id of 300 waits it was shown whole until
    # then. Rejected: opening ``list_dependencies`` to ``tasks:read``, which
    # gives such a caller the whole graph of the workspace.
    task = await tasks_svc.get_task(ctx.session, org_id=ctx.org_id, task_id=p.task_id)
    rows = await waits_svc.read(
        ctx.session,
        org_id=ctx.org_id,
        where=TaskDependency.successor_id == task.id,
        holding_only=True,
        after=paging.moment_and_id("tasks.holds", p.cursor),
    )
    out = TaskHoldsOut(task_id=task.id, items=[])
    out.items, out.next_cursor, out.truncated = text_window.page(
        [TaskHoldOut(dependency_id=w.id, **w.model_dump(include=_HOLD_FIELDS)) for w in rows],
        budget=ctx.page_bytes,
        as_written=lambda r: r.model_dump(mode="json"),
        key=lambda r: [r.set_at, r.dependency_id],
        beside=text_window.wire_size(out.model_dump(mode="json")),
    )
    return out


_HOLD_FIELDS = set(TaskHoldOut.model_fields) - {"dependency_id"}


class WorkHandoffTaskIn(BaseModel):
    task_id: uuid.UUID = Field(description="The task whose last handoff is read.")


class _HandoffTask(BaseModel):
    task_id: uuid.UUID = Field(description="The task the handoff is about.")


class WorkHandoffWriteIn(handoff_form.HandoffIn, _HandoffTask):
    """The task first: a field declared here would come after the form's
    optional ones, and a tool's signature takes the fields in their order."""


class WorkHandoffOut(BaseModel):
    # First on purpose, as in the task's context: the one section that goes
    # stale by itself.
    outside: list[handoff_form.OutsideItem] = Field(
        description="What lives outside Mycelium, each with its state when written and the "
        "command that reads it again."
    )
    outside_text: str = Field(
        description="The same section as written, with any entry that is not in that form."
    )
    reread_first: str | None = Field(
        description="What to do with those states before acting; null when there is nothing "
        "outside."
    )
    done: str
    remaining: str
    decided: str
    doubts: str
    task_id: uuid.UUID
    note_id: uuid.UUID = Field(description="The work note it is in.")
    part_id: uuid.UUID = Field(description="The part of the note it is.")
    written_at: dt.datetime
    updated_at: dt.datetime
    worker_id: uuid.UUID | None = Field(
        description="The worker that wrote it, as the server recorded it; null for a person."
    )
    worker_label: str | None
    this_round: bool = Field(
        description="Written since the work last left a checking station or was reopened."
    )
    memory_ids: list[uuid.UUID] = Field(
        default_factory=list,
        description="The memories it relies on, as its author named them; empty when none, or "
        "not recorded.",
    )


class StrayHandoffOut(BaseModel):
    """A part in the task's notes with the form of a handoff and no task."""

    note_id: uuid.UUID
    part_id: uuid.UUID
    message: str = Field(description="Why it is not read as this task's, and what to do.")


class LastWorkHandoffOut(BaseModel):
    handoff: WorkHandoffOut | None = Field(
        description="The last handoff on the task, of whichever round; null when nobody wrote one."
    )
    of_no_task: StrayHandoffOut | None = Field(
        default=None,
        description="A later handoff in the task's notes that is recorded as no task's, when "
        "there is one: it is not the one above, and may be this task's.",
    )


def _handoff_out(
    h: handoff_svc.WorkHandoff, memory_ids: Sequence[uuid.UUID] = ()
) -> WorkHandoffOut:
    texts = handoff_svc.texts(h.sections)
    return WorkHandoffOut(
        **texts,
        reread_first=render(MessageCode.HANDOFF_REREAD_FIRST) if texts["outside_text"] else None,
        task_id=h.task_id,
        note_id=h.note_id,
        part_id=h.part_id,
        written_at=h.written_at,
        updated_at=h.updated_at,
        worker_id=h.worker_id,
        worker_label=h.worker_label,
        this_round=h.this_round,
        memory_ids=list(memory_ids),
    )


@operation(
    "tasks.handoff_get",
    domain=TASKS,
    kind=Kind.READ,
    access="tasks:read",
    params=WorkHandoffTaskIn,
    result=LastWorkHandoffOut,
)
async def handoff_get(ctx: OpCtx, p: WorkHandoffTaskIn) -> LastWorkHandoffOut:
    """The last handoff written on a task: read it when you take the task.
    What lives outside Mycelium comes first (processes, CI, deploys, pushes,
    clusters), each with its state when written and the command that reads it
    again: run those before acting, after checking that they only read. Then
    what was done, what remains, what was decided and the doubts. It is there
    whether its author released the task, moved it on or lost it by expiry,
    in which case it may be partial. Not the messages between dependent
    tasks, which are task_handoffs_list."""
    await tasks_svc.get_task(ctx.session, org_id=ctx.org_id, task_id=p.task_id)
    found = await handoff_svc.latest(ctx.session, org_id=ctx.org_id, task_id=p.task_id)
    stray = await handoff_svc.of_no_task(
        ctx.session, org_id=ctx.org_id, task_id=p.task_id, since=found
    )
    named = (
        await handoff_svc.memories_named(ctx.session, part_id=found.part_id)
        if found is not None
        else []
    )
    return LastWorkHandoffOut(
        handoff=_handoff_out(found, named) if found is not None else None,
        of_no_task=None
        if stray is None
        else StrayHandoffOut(
            note_id=stray.note_id,
            part_id=stray.part_id,
            message=render(
                MessageCode.TASK_HANDOFF_OF_NO_TASK,
                note_id=stray.note_id,
                part_id=stray.part_id,
            ),
        ),
    )


@operation(
    "tasks.handoff_write",
    domain=TASKS,
    kind=Kind.WRITE,
    access="tasks:write",
    params=WorkHandoffWriteIn,
    result=WorkHandoffOut,
)
async def handoff_write(ctx: OpCtx, p: WorkHandoffWriteIn) -> WorkHandoffOut:
    """Write your handoff on a task, as a part of its work note: what was
    done with its proof (sha, command and exit code, contract assertion),
    what remains, what was decided, the doubts, and what lives outside
    Mycelium with the command that reads its state again. A model must have
    written one in this round, under its own worker, before it moves the task
    into a checking station, releases it or closes the worker that holds it
    (task.handoff_missing). Write a partial one whenever you want, in the
    same form: if your session dies or its lease expires, the last one you
    wrote is all the next worker has. Each call adds one; the last is read."""
    await tasks_svc.get_task(ctx.session, org_id=ctx.org_id, task_id=p.task_id)
    written = await handoff_svc.write(
        ctx.session,
        org_id=ctx.org_id,
        actor_id=ctx.actor_id,
        task_id=p.task_id,
        handoff=p,
    )
    return _handoff_out(written, p.memory_ids)
