"""Task service: CRUD, tags/assignees, comments, workflow state
transitions (FR-6). RBAC, optimistic concurrency, i18n, audit
(docs/adr/0002, docs/adr/0017).
"""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import Sequence
from decimal import Decimal
from typing import Any

from sqlalchemy import Select, and_, case, delete, func, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer

from mycelium_core.concurrency import optimistic_update, raise_stale_version
from mycelium_core.config import get_settings
from mycelium_core.errors import ConflictError, DomainError, ForbiddenError, NotFoundError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.agent_token import AgentToken
from mycelium_core.models.annotation import Annotation
from mycelium_core.models.classification_job import ClassificationJob
from mycelium_core.models.identity import Identity, IdentityKind
from mycelium_core.models.index_scope import IndexScope
from mycelium_core.models.membership import Role
from mycelium_core.models.tag import TAG_DISPLAY_ORDER, Tag, TagKind
from mycelium_core.models.task import ExecKind, Necessity, Task
from mycelium_core.models.task_collaborator import TaskCollaborator
from mycelium_core.models.task_lease import LeaseRelease
from mycelium_core.models.task_tag import TaskTag
from mycelium_core.models.user import User
from mycelium_core.models.verification import FailureCause, VerificationOutcome
from mycelium_core.models.workflow import CloseEvidence, WorkflowState
from mycelium_core.services import agent_workers as workers_svc
from mycelium_core.services import annotations as _annotations
from mycelium_core.services import (
    audit,
    economics,
    idempotency,
    lifecycle,
    outbound_events,
    tag_assignment,
    text_patch,
)
from mycelium_core.services import caller as caller_svc
from mycelium_core.services import contracts as _contracts
from mycelium_core.services import entity_revisions as _revisions
from mycelium_core.services import escalations as _escalations
from mycelium_core.services import identities as identities_svc
from mycelium_core.services import readiness as _readiness
from mycelium_core.services import takeable as _takeable
from mycelium_core.services import task_search as _task_search
from mycelium_core.services import verifications as _verifications
from mycelium_core.services import work_handoff as _handoffs
from mycelium_core.services import workflow as wf
from mycelium_core.services.economics import EconomicGrant
from mycelium_core.services.rbac import require_role
from mycelium_core.timewindow import end_of_day, resolve_tz


async def _promote_due(
    session: AsyncSession,
    value: dt.date | dt.datetime | None,
    *,
    owner_id: uuid.UUID,
) -> dt.datetime | None:
    """Resolve a due-date input to a stored timestamptz. A date-only due
    (a plain ``date`` == "due that day, no specific time") is promoted to
    end-of-day in the OWNER's configured timezone -- the single place
    that decides the time-of-day for "no time specified", so the SPA, the
    MCP and the HTTP API all agree and a date-only deadline expires at
    the end of the owner's calendar day. A real ``datetime`` is an
    explicit instant and is stored unchanged."""
    if value is None:
        return None
    if isinstance(value, dt.datetime):
        return value
    name = (
        await session.execute(select(User.timezone).where(User.id == owner_id))
    ).scalar_one_or_none()
    return end_of_day(value, resolve_tz(name))


def derive_priority(importance: int, urgency: int) -> int:
    """Eisenhower: importance and urgency are 1..5 where 1 is the most
    pressing (1 = Critical / Now, 5 = Trivial / Whenever). priority =
    importance*urgency, so it runs 1 (most prioritary: Critical+Now)
    .. 25 (least: Trivial+Whenever). 1 is highest and the default task
    / scheduler ordering is ascending (ADR-0004), so the smallest
    number is always done first. importance/urgency are persisted so
    the matrix round-trips."""
    return max(1, min(25, importance * urgency))


_UPDATABLE = frozenset(
    {
        "title",
        "description",
        # ``priority`` is intentionally absent: since migration 0102
        # every task carries Eisenhower axes (Low/Low by default), and
        # the service derives ``priority`` from importance x urgency.
        # Letting callers patch ``priority`` directly would re-introduce
        # the duplication this enforces against.
        "importance",
        "urgency",
        "start_date",
        "due_date",
        "estimate_effort_h",
        "assignee_id",
        "owner_id",
        "required_capabilities",
        "parent_task_id",
        "monetary_cost",
        "location",
        "necessity",
        "budget_id",
        "billable",
        # The write path for the indexing opt-out has to be this one:
        # ``update_task`` marks the task dirty afterwards, and the
        # ``after_update`` mapper listener does not fire for the Core
        # UPDATE that ``optimistic_update`` issues.
        "index_scope",
        # Appointment unification (migration 0094, ADR-0008 addendum).
        # ``start_at`` + ``duration_minutes`` are paired (CHECK
        # constraint); ``recurrence`` is independent.
        "start_at",
        "duration_minutes",
        "recurrence",
    }
)


def _validate_event_pairing(start_at: Any, duration_minutes: Any) -> None:
    """Enforce the ``(start_at, duration_minutes)`` pairing before the
    DB CHECK does (so the API returns 422 with a clean message rather
    than a generic IntegrityError). Either both set or both NULL."""
    if (start_at is None) != (duration_minutes is None):
        raise DomainError(MessageCode.DOMAIN_ERROR)


async def _tag_kind(session: AsyncSession, tag_id: uuid.UUID) -> TagKind:
    """The tag's kind, or TAG_NOT_FOUND. RLS hides another workspace's
    tags, so a foreign id simply reads as missing -- the same existence
    check the tag endpoints have always made, folded into the lookup
    the structural dispatch (attach_tag / detach_tag) needs anyway."""
    kind = (await session.execute(select(Tag.kind).where(Tag.id == tag_id))).scalar_one_or_none()
    if kind is None:
        raise NotFoundError(MessageCode.TAG_NOT_FOUND)
    return kind


async def get_task(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    task_id: uuid.UUID,
    include_deleted: bool = False,
) -> Task:
    task = (await session.execute(select(Task).where(Task.id == task_id))).scalar_one_or_none()
    if task is None or (task.deleted_at is not None and not include_deleted):
        raise NotFoundError(MessageCode.TASK_NOT_FOUND)
    return task


async def _hold_at_version(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    task_id: uuid.UUID,
    expected_version: int,
    also_hold: uuid.UUID | None = None,
) -> Task:
    """The task at ``expected_version``, its row held until the transaction
    ends; the stale-version conflict if it has moved on.

    Held, because what is checked next reads the task's state, its lease and
    its round in statements of their own: another move committed between two
    of them would have this one refused for what that move did. Whoever
    comes second waits here and is told the task changed. The lock is the one
    the write at the end takes anyway (FOR NO KEY UPDATE, so a comment or a
    link being written on the task is not in its way), and it is taken
    before the lease's, in the order ``task_leases`` takes the two.

    When ``also_hold`` names another task (a duplicate close's target), both
    rows are locked upfront in ``ORDER BY Task.id`` order so concurrent closes
    in a cycle cannot deadlock after holding only ``task_id`` before
    ``task_leases._close_evidence`` reads the target.

    The row, not the instance the session may hold: a session that read the
    task before somebody else's write compared the version it remembered,
    which refuses the version the caller was just given and lets the stale
    one through."""
    if also_hold is not None and also_hold != task_id:
        stmt = (
            select(Task)
            .where(Task.id.in_((task_id, also_hold)))
            .order_by(Task.id)
            .with_for_update(of=Task, key_share=True)
            .execution_options(populate_existing=True)
        )
        rows = (await session.execute(stmt)).scalars().all()
        task = next((r for r in rows if r.id == task_id), None)
    else:
        stmt = (
            select(Task)
            .where(Task.id == task_id)
            .with_for_update(of=Task, key_share=True)
            .execution_options(populate_existing=True)
        )
        task = (await session.execute(stmt)).scalar_one_or_none()
    if task is None or task.deleted_at is not None:
        raise NotFoundError(MessageCode.TASK_NOT_FOUND)
    if task.version != expected_version:
        raise_stale_version(task.version)
    return task


async def _log_task_revision(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    task_id: uuid.UUID,
    version_from: int,
    version_to: int,
    changed_fields: list[str],
    channel: str,
    edit_session_id: str | None,
    restored_from: uuid.UUID | None = None,
) -> None:
    """Persist a recovery-history entry for a task mutation.

    Reads the task back so the snapshot reflects the post-update
    state (the Core UPDATE in ``optimistic_update`` bypasses the ORM
    mapper, so any in-memory copy is stale). ``include_deleted=True``
    is required for the soft-delete path: the row exists, just with
    ``deleted_at`` set.

    ``restored_from`` chains a restore revision back to the source
    revision so the timeline shows ``restored from #abcd1234`` next
    to the new sealed row.
    """
    fresh = await get_task(session, org_id=org_id, task_id=task_id, include_deleted=True)
    snapshot = await _revisions.snapshot_task(session, fresh)
    await _revisions.append(
        session,
        org_id=org_id,
        entity_kind=_revisions.ENTITY_KIND_TASK,
        entity_id=task_id,
        actor_id=actor_id,
        snapshot=snapshot,
        changed_fields=changed_fields,
        channel=channel,
        version_from=version_from,
        version_to=version_to,
        edit_session_id=edit_session_id,
        restored_from=restored_from,
    )


async def create_task(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    title: str,
    description: str | None = None,
    # Eisenhower axes drive ``priority``. Low/Low (4/4) is the default
    # since migration 0102 --- ``priority`` is never settable by the
    # caller, the service derives it through ``derive_priority``.
    importance: int = 4,
    urgency: int = 4,
    start_date: dt.date | None = None,
    # A date-only due (a plain ``date``) is promoted to end-of-day in the
    # owner's configured timezone by ``_promote_due`` below; a real
    # ``datetime`` is an explicit instant stored as-is. Migration 0005:
    # due_date is a TIMESTAMPTZ.
    due_date: dt.date | dt.datetime | None = None,
    billable: bool | None = None,
    parent_task_id: uuid.UUID | None = None,
    # docs/adr/0028: pass either ``assignee_id`` (uuid into identities)
    # or ``assignee_handle`` (we resolve it to the identity in this
    # org). The two are mutually exclusive; if both are passed,
    # ``assignee_id`` wins. ``executor_kind`` is still accepted as a
    # convenience for callers that previously routed by kind without
    # picking a specific assignee (it sets the human/agent intent
    # before any identity exists); resolution happens via Identity.
    assignee_id: uuid.UUID | None = None,
    assignee_handle: str | None = None,
    executor_kind: ExecKind = ExecKind.human,
    owner_id: uuid.UUID | None = None,
    estimate_effort_h: Decimal | None = None,
    required_capabilities: Sequence[str] | None = None,
    monetary_cost: Decimal | None = None,
    location: str | None = None,
    necessity: Necessity = Necessity.should,
    index_scope: IndexScope = IndexScope.org,
    budget_id: uuid.UUID | None = None,
    tag_ids: Sequence[uuid.UUID] = (),
    assignee_ids: Sequence[uuid.UUID] = (),
    # Who created it: the identity (docs/adr/0028, migration 0091) and the
    # agent token (migration 0093). Left out, they are the caller's own
    # (``_calling_agent``, else the actor's user identity); named by the
    # server when it copies a task for whoever created the first.
    created_by_identity_id: uuid.UUID | None = None,
    created_by_token_id: uuid.UUID | None = None,
    # Appointment unification (migration 0094, ADR-0008 addendum).
    # ``start_at`` + ``duration_minutes`` together promote the task to
    # a calendar appointment subject to no-overlap on assignee.
    start_at: dt.datetime | None = None,
    duration_minutes: int | None = None,
    recurrence: dict[str, Any] | None = None,
    # Recovery history: the channel this create came in through, plus
    # an optional editing-session id when the SPA wants the first
    # snapshot to be attributable to the same session as the upcoming
    # edits. Default ``"api"`` for callers that don't know.
    channel: str = "api",
    edit_session_id: str | None = None,
    # The server's own copy of an economic value (a recurring task's
    # template): a ``system_grant`` naming it. A caller's write asks the
    # caller's grant instead (docs/adr/0109).
    economic_grant: EconomicGrant | None = None,
    # A caller that retries a create whose answer it lost passes the same
    # key and gets the first task back (services/idempotency, task 35f3f3a9).
    idempotency_key: str | None = None,
    # What done means, written with the task (docs/adr/0124): the first
    # revision of its contract, attributed to who creates it. A task a model
    # creates without one is taken by no model until somebody writes it, and
    # the surfaces say so (``takeable.why_not``).
    contract: _contracts.ContractIn | None = None,
) -> Task:
    # First, before anything is read: a cost or a budget is the owner's to
    # write, and a refusal must not depend on what the task points at.
    await economics.grant_to_write(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="task",
        written=[
            n
            for n, v in (("monetary_cost", monetary_cost), ("budget_id", budget_id))
            if v is not None
        ],
        grant=economic_grant,
    )
    _validate_event_pairing(start_at, duration_minutes)
    if description is not None:
        text_patch.assert_body_within_cap(description, max_bytes=get_settings().note_body_max_bytes)
    await require_role(session, org_id, actor_id, Role.member)
    # The request is what the task will be, not who files it or through
    # which surface: ``channel`` and the creator's identity and token stay
    # out, so a retry through another surface replays instead of clashing.
    claimed = await idempotency.claim_create(
        session,
        org_id=org_id,
        actor_id=actor_id,
        operation="tasks.create",
        idempotency_key=idempotency_key,
        request={
            "title": title,
            "description": description,
            "importance": importance,
            "urgency": urgency,
            "start_date": start_date,
            "due_date": due_date,
            "billable": billable,
            "parent_task_id": parent_task_id,
            "assignee_id": assignee_id,
            "assignee_handle": assignee_handle,
            "executor_kind": executor_kind,
            "owner_id": owner_id,
            "estimate_effort_h": estimate_effort_h,
            "required_capabilities": sorted(required_capabilities or ()),
            "monetary_cost": monetary_cost,
            "location": location,
            "necessity": necessity,
            "index_scope": index_scope,
            "budget_id": budget_id,
            "tag_ids": sorted(str(t) for t in tag_ids),
            "assignee_ids": sorted(str(a) for a in assignee_ids),
            "start_at": start_at,
            "duration_minutes": duration_minutes,
            "recurrence": recurrence,
            # Named only when given, so a create without one keeps the digest
            # it had before the argument, and a retry sent across the upgrade
            # finds its task.
            **({"contract": contract.model_dump(mode="json")} if contract is not None else {}),
        },
    )
    if claimed is not None and claimed.created_id is not None:
        return await get_task(session, org_id=org_id, task_id=claimed.created_id)
    if parent_task_id is not None:
        await _assert_parent_allowed(session, org_id=org_id, task_id=None, parent_id=parent_task_id)
    # Structural tags are resolved by the choke-point (docs/adr/0003,
    # services/tag_assignment): it picks THE project out of the
    # requested bag and derives the client from it, so the task carries
    # the client tag explicitly (every per-client filter / report /
    # focus stays a flat ``WHERE tag_id = <client>`` instead of joining
    # task_tags -> project_profile) without this service deciding what
    # "the" project is. ``entity="task"`` never resolves to a NULL
    # project -- no orphan tasks: it falls back to the default
    # "General" project under "Personal" -- so the workflow lookup
    # below always has a project to key on. Resolving BEFORE the insert
    # also means an unknown tag id is rejected without leaving a task
    # row behind.
    structural = await tag_assignment.resolve_structural(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="task",
        requested=tag_ids,
    )
    workflow = await wf.resolve_effective_workflow(session, org_id, structural.project_tag_id)
    initial = await wf.get_initial_state(session, workflow.id)
    priority = derive_priority(importance, urgency)
    # docs/adr/0028 Stage C: resolve assignee through identities.
    # Either an explicit ``assignee_id`` or a handle to look up.
    if assignee_id is None and assignee_handle:
        identity = await identities_svc.lookup_by_handle(
            session, org_id=org_id, handle=assignee_handle
        )
        if identity is None:
            raise DomainError(MessageCode.DOMAIN_ERROR)
        assignee_id = identity.id
    elif assignee_id is not None:
        # Resolve to an identity id, accepting either an identity id or a
        # member's user id (task 2d3abdc3), and validate org membership.
        assignee_id = await identities_svc.resolve_assignee(
            session, org_id=org_id, assignee_id=assignee_id
        )
    # ``owner_id`` defaults to the creator. Same rule as the
    # migration backfill: every task has an explicit human owner.
    #
    # Validated when stated: it is a bare FK to ``users``, so without
    # this an owner from another workspace is accepted and every later
    # patch reads that stranger's timezone. Not validated when it falls
    # back to ``actor_id``, which require_role already established as a
    # member two lines up.
    effective_owner = owner_id or actor_id
    if owner_id is not None:
        await identities_svc.require_owner_user(session, org_id=org_id, user_id=owner_id)
    # A date-only due is anchored to end-of-day in the owner's timezone.
    due_date = await _promote_due(session, due_date, owner_id=effective_owner)
    # Who created it is read from the credential of the call, here and for
    # every surface. The MCP adapter resolved it and the others did not, so a
    # task an agent wrote over REST, or from a note, was recorded as its
    # person's, and the rule that lets a person's prose stand for a contract
    # (``contracts.ready``) handed it out with nothing saying what done means
    # (task 34b9f3e4). A caller that names a creator is copying one
    # (``recurrence``).
    if created_by_identity_id is None and created_by_token_id is None:
        created_by_identity_id, created_by_token_id = await _calling_agent(session, org_id=org_id)
    if created_by_identity_id is None:
        user_ident = (
            await session.execute(
                select(Identity.id).where(
                    Identity.org_id == org_id,
                    Identity.user_id == actor_id,
                    Identity.kind == IdentityKind.user,
                )
            )
        ).scalar_one_or_none()
        created_by_identity_id = user_ident
    # Default assignee = creator. When the caller leaves both
    # ``assignee_id`` and ``assignee_handle`` unset, the task is
    # auto-assigned to whoever created it: the user identity for
    # human-driven calls, the ai_assistant identity for MCP/agent
    # calls (the MCP layer resolves ``created_by_identity_id`` to the
    # assistant). Callers that want an unassigned task (e.g. to feed
    # the autonomous-dispatch queue from ADR-0025) must pass an
    # explicit value distinct from the creator.
    if assignee_id is None and created_by_identity_id is not None:
        assignee_id = created_by_identity_id
        # Align ``executor_kind`` with the resolved identity so the
        # persisted routing hint stays coherent with the assignee. An
        # assistant that runs OUTSIDE this system gets ``human``: the
        # hint answers "which pool routes this if nobody is assigned",
        # and nothing here can start such an assistant.
        #
        # This line closes nothing on its own. ``assignee_id`` is set
        # two lines above and is never NULL on this path, so the hint
        # is not read for these tasks at all (ADR-0028: when an
        # assignee is set the kind comes from the joined identity).
        # The trap is closed at the three sites that read the identity.
        creator = (
            await session.execute(select(Identity).where(Identity.id == created_by_identity_id))
        ).scalar_one_or_none()
        creator_kind = creator.kind if creator is not None else None
        if creator_kind == IdentityKind.ai_assistant:
            if await identities_svc.is_internal_agent_identity(session, ident=creator):
                executor_kind = ExecKind.llm_agent
            else:
                executor_kind = ExecKind.human
        elif creator_kind == IdentityKind.user:
            executor_kind = ExecKind.human
    # docs/adr/0028: ``executor_kind`` is the routing hint used only
    # when ``assignee_id`` is NULL; when an assignee is set the kind
    # is derived from the joined identity. Persisted regardless so
    # the unassigned-fallback path keeps working.
    task = Task(
        org_id=org_id,
        title=title,
        description=description,
        priority=priority,
        importance=importance,
        urgency=urgency,
        start_date=start_date,
        due_date=due_date,
        billable=billable,
        state_id=initial.id,
        parent_task_id=parent_task_id,
        owner_id=effective_owner,
        assignee_id=assignee_id,
        executor_kind=executor_kind,
        estimate_effort_h=estimate_effort_h,
        required_capabilities=list(required_capabilities or []),
        monetary_cost=monetary_cost,
        location=location,
        necessity=necessity,
        index_scope=index_scope,
        budget_id=budget_id,
        created_by_identity_id=created_by_identity_id,
        created_by_token_id=created_by_token_id,
        start_at=start_at,
        duration_minutes=duration_minutes,
        recurrence=recurrence,
    )
    session.add(task)
    try:
        # Savepoint so the outer transaction survives an overlap
        # rejection (the test / caller can keep using the session).
        async with session.begin_nested():
            await session.flush()
    except IntegrityError as exc:
        # Detach the half-inserted task if the savepoint rollback did
        # not already evict it. Some SQLAlchemy versions leave the
        # Python instance attached and that trips later flushes.
        if task in session:
            session.expunge(task)
        # The GiST EXCLUDE on task_participants (migration 0096) rejects
        # an appointment that would put any identity in two overlapping
        # windows. Migration 0094 originally lived on tasks
        # (no_overlap_event_tasks_per_assignee); both names are matched
        # so a manual rollback to 0095 still surfaces a clean 409.
        if "no_overlap_event_tasks_per_assignee" in str(
            exc.orig
        ) or "no_overlap_task_participants" in str(exc.orig):
            raise ConflictError(MessageCode.EVENT_OVERLAP) from exc
        raise
    # The client/project pair is written by the choke-point (which also
    # logs the attach audit); the free-form facets go in one by one so a
    # tag repeated in ``tag_ids`` stays idempotent instead of raising an
    # unhandled IntegrityError on the junction primary key.
    await tag_assignment.set_structural(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="task",
        entity_id=task.id,
        structural=structural,
        on_create=True,
    )
    for tag_id in structural.generic_ids:
        await tag_assignment.attach_generic(
            session,
            org_id=org_id,
            actor_id=actor_id,
            entity="task",
            entity_id=task.id,
            tag_id=tag_id,
            on_create=True,
        )
    assignees = dict.fromkeys(assignee_ids)
    await identities_svc.require_assignees(session, org_id=org_id, user_ids=assignees)
    for user_id in assignees:
        session.add(TaskCollaborator(org_id=org_id, task_id=task.id, user_id=user_id))
    await session.flush()
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="task",
        entity_id=task.id,
        action="create",
    )
    # Recovery-history baseline: a sealed revision at the moment of
    # creation. Lets the timeline show the task's starting point and
    # gives a non-empty restore target for the very first edit.
    await _log_task_revision(
        session,
        org_id=org_id,
        actor_id=actor_id,
        task_id=task.id,
        version_from=task.version,
        version_to=task.version,
        changed_fields=["_create"],
        channel=channel,
        edit_session_id=edit_session_id,
    )
    # On-create auto-classify (ADR-0042 D5): same-transaction enqueue, drained
    # by the garden worker. Gated off by default; for TASKS it also requires
    # the unified-task-graph flag (classify_node accepts a task only then).
    _cfg = get_settings()
    if _cfg.garden_autoclassify_on_creation_enabled and _cfg.garden_unified_task_graph_enabled:
        session.add(ClassificationJob(org_id=org_id, node_kind="task", node_id=task.id))
    # Workspace webhooks (ADR-0090): after the tags, so the event names the
    # project. Never fails the write.
    await outbound_events.task_created(session, org_id=org_id, task_id=task.id)
    if contract is not None:
        await _contracts.revise(
            session, org_id=org_id, actor_id=actor_id, task_id=task.id, contract=contract
        )
    await idempotency.record_created(session, claimed, task.id)
    return task


# order_by whitelist (task 39e98a30): a strict name->ORM-column map so the
# sort key can never be raw-string-interpolated. ``necessity`` sorts by
# MoSCoW rank (must < should < could), not the alphabetical enum value.
_TASK_ORDER: dict[str, Any] = {
    "priority": Task.priority,
    "due_date": Task.due_date,
    "start_date": Task.start_date,
    "created_at": Task.created_at,
    "updated_at": Task.updated_at,
    "necessity": case(
        (Task.necessity == Necessity.must, 0),
        (Task.necessity == Necessity.should, 1),
        else_=2,
    ),
}


def _apply_task_filters(
    stmt: Select[Any],
    *,
    ids: Sequence[uuid.UUID] | None,
    state_id: uuid.UUID | None,
    tag_id: uuid.UUID | None,
    assignee_id: uuid.UUID | None,
    assignee_kind: IdentityKind | None,
    assignee_handles: Sequence[str] | None,
    owner_handles: Sequence[str] | None,
    parent_task_id: uuid.UUID | None,
    include_archived: bool,
    include_deleted: bool,
    open_only: bool,
    not_takeable: _takeable.NotTakeable | None,
    q: str | None,
    due_from: dt.datetime | None,
    due_to: dt.datetime | None,
    start_from: dt.date | None,
    start_to: dt.date | None,
    updated_since: dt.datetime | None,
) -> Select[Any]:
    """Apply the shared WHERE/JOIN predicates that ``list_tasks`` and
    ``count_tasks`` agree on: one filter vocabulary, two projections (the
    row set vs its count). All joins are anchored on ``Task`` so the same
    clauses compose onto ``select(Task)`` or ``select(count(distinct(id)))``.
    """
    if not include_deleted:
        stmt = stmt.where(Task.deleted_at.is_(None))
    if not include_archived:
        stmt = stmt.where(Task.is_archived.is_(False))
    if open_only:
        # 'open' == the task's workflow state is non-terminal. Resolved via
        # WorkflowState.is_terminal (RLS-scoped to the org), so the caller
        # never has to look up a non-terminal state uuid first. ``state_id``
        # is NOT NULL, so the IN-subquery is exact.
        stmt = stmt.where(
            Task.state_id.in_(select(WorkflowState.id).where(WorkflowState.is_terminal.is_(False)))
        )
    if not_takeable is not None:
        stmt = stmt.where(_takeable.is_not_takeable(not_takeable))
    if ids is not None:
        # An explicit set of rows, for a caller that already knows which
        # ones it wants: hydrating N search hits costs one query instead
        # of N. An EMPTY sequence means "these zero rows" and returns
        # nothing -- distinct from None, which means "no id filter". A
        # caller that folds the two together turns a filtered-to-nothing
        # page into the whole workspace.
        stmt = stmt.where(Task.id.in_(list(ids)))
    if state_id is not None:
        stmt = stmt.where(Task.state_id == state_id)
    if parent_task_id is not None:
        stmt = stmt.where(Task.parent_task_id == parent_task_id)
    if tag_id is not None:
        stmt = stmt.join(TaskTag, TaskTag.task_id == Task.id).where(TaskTag.tag_id == tag_id)
    if assignee_id is not None:
        stmt = stmt.join(TaskCollaborator, TaskCollaborator.task_id == Task.id).where(
            TaskCollaborator.user_id == assignee_id
        )
    # docs/adr/0028: identity-axis filters on Task.assignee_id (FK to
    # identities) and Task.owner_id (FK to users). ``assignee_kind``
    # narrows the assignee polymorphism (human vs llm_agent); the
    # ``*_handles`` lists are multi-select. NULL assignee never matches
    # an identity filter (unassigned tasks are excluded from those
    # facets by design).
    if assignee_kind is not None or assignee_handles:
        stmt = stmt.join(Identity, Identity.id == Task.assignee_id)
        if assignee_kind is not None:
            stmt = stmt.where(Identity.kind == assignee_kind)
        if assignee_handles:
            stmt = stmt.where(Identity.handle.in_(list(assignee_handles)))
    if owner_handles:
        stmt = stmt.join(User, User.id == Task.owner_id).where(User.handle.in_(list(owner_handles)))
    if q is not None:
        # Free-text filter mirroring notes.list_notes: each whitespace term
        # must match the task title, its description, any checklist item
        # text, or a tag name (terms ANDed, fields ORed, case-insensitive).
        # Applied server-side over the whole RLS-scoped set BEFORE any
        # caller-side row cap, so it is not limited to the newest rows the
        # way a client-side filter would be. Sub-SELECTs (not joins) keep it
        # composable with the tag_id/assignee joins above without row fan-out.
        from mycelium_core.models.task_checklist_item import TaskChecklistItem

        for term in (w for w in q.split() if w.strip()):
            like = f"%{term}%"
            checklist_tasks = select(TaskChecklistItem.task_id).where(
                TaskChecklistItem.text.ilike(like)
            )
            tag_tasks = (
                select(TaskTag.task_id)
                .join(Tag, Tag.id == TaskTag.tag_id)
                .where(Tag.name.ilike(like))
            )
            stmt = stmt.where(
                or_(
                    Task.title.ilike(like),
                    Task.description.ilike(like),
                    Task.id.in_(checklist_tasks),
                    Task.id.in_(tag_tasks),
                )
            )
    # Date-window predicates (task 39e98a30). ``due_*`` are absolute instants
    # on the timestamptz ``due_date`` (the adapter expands an owner/caller-tz
    # day to bounds); ``start_*`` compare the plain Date ``start_date``. All
    # half-open ([from, to)) so adjacent windows don't double-count.
    if due_from is not None:
        stmt = stmt.where(Task.due_date >= due_from)
    if due_to is not None:
        stmt = stmt.where(Task.due_date < due_to)
    if start_from is not None:
        stmt = stmt.where(Task.start_date >= start_from)
    if start_to is not None:
        stmt = stmt.where(Task.start_date < start_to)
    if updated_since is not None:
        stmt = stmt.where(Task.updated_at >= updated_since)
    return stmt


async def list_tasks(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    ids: Sequence[uuid.UUID] | None = None,
    state_id: uuid.UUID | None = None,
    tag_id: uuid.UUID | None = None,
    assignee_id: uuid.UUID | None = None,
    assignee_kind: IdentityKind | None = None,
    assignee_handles: Sequence[str] | None = None,
    owner_handles: Sequence[str] | None = None,
    parent_task_id: uuid.UUID | None = None,
    include_archived: bool = False,
    include_deleted: bool = False,
    open_only: bool = False,
    not_takeable: _takeable.NotTakeable | None = None,
    with_description: bool = True,
    q: str | None = None,
    due_from: dt.datetime | None = None,
    due_to: dt.datetime | None = None,
    start_from: dt.date | None = None,
    start_to: dt.date | None = None,
    updated_since: dt.datetime | None = None,
    order_by: str | None = None,
    order_desc: bool = False,
    limit: int | None = None,
    after: tuple[int, dt.datetime, uuid.UUID] | None = None,
) -> list[Task]:
    stmt: Select[Any] = select(Task)
    # The list view does not need the (potentially large) description: the
    # SPA free-text search is server-side and the body is edited on the
    # detail page. Defer it so listing hundreds of tasks doesn't transfer
    # every body. Callers that read ``description`` keep the default.
    if not with_description:
        stmt = stmt.options(defer(Task.description))
    stmt = _apply_task_filters(
        stmt,
        ids=ids,
        state_id=state_id,
        tag_id=tag_id,
        assignee_id=assignee_id,
        assignee_kind=assignee_kind,
        assignee_handles=assignee_handles,
        owner_handles=owner_handles,
        parent_task_id=parent_task_id,
        include_archived=include_archived,
        include_deleted=include_deleted,
        open_only=open_only,
        not_takeable=not_takeable,
        q=q,
        due_from=due_from,
        due_to=due_to,
        start_from=start_from,
        start_to=start_to,
        updated_since=updated_since,
    )
    # Order: a whitelisted key (NULLs always last so unset dates never lead),
    # created_at as a stable tiebreak; else the default priority-first order.
    order_col = _TASK_ORDER.get(order_by) if order_by else None
    if order_col is not None:
        # Custom order: the whitelisted column (NULLs last), with id as a
        # unique final tiebreak for a TOTAL order. Keyset cursoring (``after``)
        # is offered only for the default order below -- the MCP layer never
        # emits a cursor for a custom order -- so it is ignored here.
        primary = (order_col.desc() if order_desc else order_col.asc()).nulls_last()
        stmt = stmt.order_by(primary, Task.created_at.desc(), Task.id.asc())
    else:
        # Default total order: priority asc (1 = top), created_at desc, id asc.
        # All three columns are NOT NULL, so the keyset predicate is exact (no
        # NULL-ordering hazard) -- pagination has no dupes/gaps (task c20c6351).
        if after is not None:
            ap, ac, ai = after
            stmt = stmt.where(
                or_(
                    Task.priority > ap,
                    and_(Task.priority == ap, Task.created_at < ac),
                    and_(Task.priority == ap, Task.created_at == ac, Task.id > ai),
                )
            )
        stmt = stmt.order_by(Task.priority.asc(), Task.created_at.desc(), Task.id.asc())
    # Push the row cap into SQL (task c20c6351): the list view used to
    # materialize the whole RLS-scoped table and slice in Python.
    if limit is not None and limit > 0:
        stmt = stmt.limit(limit)
    return list((await session.execute(stmt)).scalars().unique().all())


async def count_tasks(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    ids: Sequence[uuid.UUID] | None = None,
    state_id: uuid.UUID | None = None,
    tag_id: uuid.UUID | None = None,
    assignee_id: uuid.UUID | None = None,
    assignee_kind: IdentityKind | None = None,
    assignee_handles: Sequence[str] | None = None,
    owner_handles: Sequence[str] | None = None,
    parent_task_id: uuid.UUID | None = None,
    include_archived: bool = False,
    include_deleted: bool = False,
    open_only: bool = False,
    not_takeable: _takeable.NotTakeable | None = None,
    q: str | None = None,
    due_from: dt.datetime | None = None,
    due_to: dt.datetime | None = None,
    start_from: dt.date | None = None,
    start_to: dt.date | None = None,
    updated_since: dt.datetime | None = None,
) -> int:
    """Count tasks matching the same filter vocabulary as ``list_tasks`` with
    one ``COUNT`` query (O(index)), so 'how many open tasks' never fetches the
    whole RLS-scoped table to ``len()`` it. ``distinct(Task.id)`` keeps the
    tag/assignee joins from inflating the count."""
    stmt: Select[Any] = select(func.count(func.distinct(Task.id))).select_from(Task)
    stmt = _apply_task_filters(
        stmt,
        ids=ids,
        state_id=state_id,
        tag_id=tag_id,
        assignee_id=assignee_id,
        assignee_kind=assignee_kind,
        assignee_handles=assignee_handles,
        owner_handles=owner_handles,
        parent_task_id=parent_task_id,
        include_archived=include_archived,
        include_deleted=include_deleted,
        open_only=open_only,
        not_takeable=not_takeable,
        q=q,
        due_from=due_from,
        due_to=due_to,
        start_from=start_from,
        start_to=start_to,
        updated_since=updated_since,
    )
    return int((await session.execute(stmt)).scalar_one())


async def tags_by_task(
    session: AsyncSession, *, task_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, list[Tag]]:
    """Batched task -> tags (for showing tag chips in the task list
    without an N+1).

    ORDER BY is not cosmetic here: without it Postgres returns the join
    in whatever order the plan happens to produce, so the same task's
    chips could come back in a different order on two consecutive reads
    of the same page -- and a caller that renders only the first N would
    show a different N each time.
    """
    out: dict[uuid.UUID, list[Tag]] = {}
    if not task_ids:
        return out
    rows = await session.execute(
        select(TaskTag.task_id, Tag)
        .join(Tag, Tag.id == TaskTag.tag_id)
        .where(TaskTag.task_id.in_(task_ids))
        .order_by(*TAG_DISPLAY_ORDER)
    )
    for tid, tag in rows.all():
        out.setdefault(tid, []).append(tag)
    return out


async def list_collaborators(
    session: AsyncSession, *, org_id: uuid.UUID, task_id: uuid.UUID
) -> list[dict[str, str]]:
    """A task's collaborators (ADR-0028: people involved beyond the
    assignee) as ``{user_id, handle}`` rows, sorted by handle. Read-back
    helper for MCP get_task (task 2d3abdc3): the M:N table stores user
    ids, so resolve to handles to confirm what was set."""
    rows = (
        await session.execute(
            select(TaskCollaborator.user_id, User.handle)
            .join(User, User.id == TaskCollaborator.user_id)
            .where(
                TaskCollaborator.org_id == org_id,
                TaskCollaborator.task_id == task_id,
            )
            .order_by(User.handle)
        )
    ).all()
    return [{"user_id": str(uid), "handle": handle} for uid, handle in rows]


async def collaborator_counts(
    session: AsyncSession, *, org_id: uuid.UUID, task_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, int]:
    """Collaborator count per task id (one GROUP BY, no N+1). Feeds the
    lean list_tasks row (task 2d3abdc3) without per-row handle lookups."""
    if not task_ids:
        return {}
    rows = (
        await session.execute(
            select(TaskCollaborator.task_id, func.count())
            .where(
                TaskCollaborator.org_id == org_id,
                TaskCollaborator.task_id.in_(list(task_ids)),
            )
            .group_by(TaskCollaborator.task_id)
        )
    ).all()
    return {tid: int(n) for tid, n in rows}


async def apply_patch_to_description(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    task_id: uuid.UUID,
    expected_version: int,
    patch: str,
    base_sha256: str,
    channel: str = "api",
    edit_session_id: str | None = None,
) -> int:
    """Apply a strict unified diff to a task's ``description`` and persist
    via :func:`update_task`. Symmetric to
    :func:`mycelium_core.services.note_parts.apply_patch_to_part`: sha256 base
    gate (409 PATCH_STALE on drift) plus the version gate in
    ``update_task``'s ``optimistic_update``, all in one transaction."""
    task = await get_task(session, org_id=org_id, task_id=task_id)
    new_body = text_patch.apply_patch_text(
        task.description or "",
        patch,
        expected_sha256=base_sha256,
        max_result_bytes=get_settings().note_body_max_bytes,
    )
    return await update_task(
        session,
        org_id=org_id,
        actor_id=actor_id,
        task_id=task_id,
        expected_version=expected_version,
        values={"description": new_body},
        channel=channel,
        edit_session_id=edit_session_id,
    )


async def _calling_agent(
    session: AsyncSession, *, org_id: uuid.UUID
) -> tuple[uuid.UUID | None, uuid.UUID | None]:
    """The assistant and the agent token this call was made with, each None
    when there is none. A bare token has no assistant and is an agent all the
    same: its name is what the interface shows. A subject that is not a token
    (a capability) names no creator."""
    token_id = (await caller_svc.current(session)).token_id
    if token_id is None or await session.get(AgentToken, token_id) is None:
        return None, None
    return (
        await workers_svc.assistant_identity(session, org_id=org_id, token_id=token_id),
        token_id,
    )


async def _assert_parent_allowed(
    session: AsyncSession, *, org_id: uuid.UUID, task_id: uuid.UUID | None, parent_id: uuid.UUID
) -> None:
    """A task's parent must be another live task of the workspace that is
    not one of its own descendants. ``task_id`` None: the task is being
    created, so it has no descendant to be found among. Measured on 2026-11-25: ``update_task``
    accepted any value, so a task could be made its own parent, or the
    parent of its parent, and every walk up or down the tree (the subtask
    list, the connections panel of ADR-0077) would loop. The walk up from
    the proposed parent is bounded by the tree's depth."""
    if parent_id == task_id:
        raise DomainError(MessageCode.TASK_PARENT_CYCLE)
    await get_task(session, org_id=org_id, task_id=parent_id)
    if task_id is None:
        return
    seen: set[uuid.UUID] = set()
    cursor: uuid.UUID | None = parent_id
    while cursor is not None and cursor not in seen:
        if cursor == task_id:
            raise DomainError(MessageCode.TASK_PARENT_CYCLE)
        seen.add(cursor)
        cursor = await session.scalar(
            select(Task.parent_task_id).where(Task.id == cursor, Task.org_id == org_id)
        )


async def update_task(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    task_id: uuid.UUID,
    expected_version: int,
    values: dict[str, Any],
    # Recovery history (channel-aware coalescing). When ``channel='web'``
    # and ``edit_session_id`` is set, consecutive PATCH calls that share
    # the session id coalesce into a single open revision; otherwise a
    # sealed revision is appended per call.
    channel: str = "api",
    edit_session_id: str | None = None,
    restored_from: uuid.UUID | None = None,
    economic_grant: EconomicGrant | None = None,
) -> int:
    # First, before the task is read: a key present in ``values`` is a
    # write whatever its value (docs/adr/0109), an absent one is not.
    await economics.grant_to_write(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="task",
        written=values.keys(),
        grant=economic_grant,
    )
    # ``assignee_handle`` is a convenience input that we resolve to
    # ``assignee_id`` below; it is not a column itself but we tolerate
    # it here so callers don't have to do the lookup themselves.
    unknown = set(values) - _UPDATABLE - {"assignee_handle"}
    if unknown:
        raise DomainError(MessageCode.DOMAIN_ERROR)
    if values.get("parent_task_id") is not None:
        await _assert_parent_allowed(
            session, org_id=org_id, task_id=task_id, parent_id=values["parent_task_id"]
        )
    if values.get("description") is not None:
        text_patch.assert_body_within_cap(
            values["description"], max_bytes=get_settings().note_body_max_bytes
        )
    await require_role(session, org_id, actor_id, Role.member)
    current = await get_task(session, org_id=org_id, task_id=task_id)
    if values.get("owner_id") is not None:
        await identities_svc.require_owner_user(session, org_id=org_id, user_id=values["owner_id"])
    elif "owner_id" in values:
        # Explicit null. A task always has a human accountable for it
        # (the column is NOT NULL); clearing it is not a legal edit.
        raise DomainError(MessageCode.TASK_OWNER_NOT_MEMBER)
    if "due_date" in values:
        # Same date-only -> end-of-day-in-owner's-tz promotion as create
        # (the owner is the task's existing owner).
        values["due_date"] = await _promote_due(
            session, values["due_date"], owner_id=current.owner_id
        )
    if "importance" in values or "urgency" in values:
        # importance/urgency are NOT NULL since migration 0102, so the
        # service can re-derive ``priority`` unconditionally from the
        # patched axes (or the row's current value when one is left
        # untouched). ``priority`` is never patched directly --- see
        # _UPDATABLE.
        imp = values.get("importance", current.importance)
        urg = values.get("urgency", current.urgency)
        values["priority"] = derive_priority(imp, urg)
    # docs/adr/0028 Stage C: a caller can either pass ``assignee_id``
    # directly (uuid into identities) or ``assignee_handle`` (a
    # convenience we resolve here). Both are merged onto the single
    # authoritative ``assignee_id`` column.
    if "assignee_handle" in values:
        handle = values.pop("assignee_handle")
        if handle:
            identity = await identities_svc.lookup_by_handle(session, org_id=org_id, handle=handle)
            if identity is None:
                raise NotFoundError(
                    MessageCode.IDENTITY_NOT_FOUND,
                    passed=handle,
                    expected="handle, @handle, or member login email",
                    valid_handles=await identities_svc.list_handles(session, org_id=org_id),
                )
            values["assignee_id"] = identity.id
        else:
            values["assignee_id"] = None
    if "assignee_id" in values and values["assignee_id"] is not None:
        # Resolve to an identity id, accepting either an identity id or a
        # member's user id (task 2d3abdc3); validates org membership and
        # raises an informative not-found otherwise.
        values["assignee_id"] = await identities_svc.resolve_assignee(
            session, org_id=org_id, assignee_id=values["assignee_id"]
        )
    # Pre-validate the event pairing using current + patched values, so
    # callers can patch one of the two as long as the other is already
    # set on the row. (Both NULL after patch = revert to plain task;
    # both non-NULL after patch = appointment; mixed = 422.)
    if "start_at" in values or "duration_minutes" in values:
        eff_start = values.get("start_at", current.start_at)
        eff_dur = values.get("duration_minutes", current.duration_minutes)
        _validate_event_pairing(eff_start, eff_dur)
    previous_assignee_id = current.assignee_id
    try:
        async with session.begin_nested():
            new_version = await optimistic_update(
                session,
                Task,
                pk=task_id,
                expected_version=expected_version,
                values=values,
            )
    except IntegrityError as exc:
        if "no_overlap_event_tasks_per_assignee" in str(
            exc.orig
        ) or "no_overlap_task_participants" in str(exc.orig):
            raise ConflictError(MessageCode.EVENT_OVERLAP) from exc
        raise
    # Core UPDATE bypasses the mapper-level event listeners that the
    # task-search resync would otherwise pick up; mark the task dirty
    # so the pre-commit flush re-indexes the blob.
    _task_search.mark_task_dirty(session, task_id)
    if "index_scope" in values:
        # The task's comments are indexed only while the task is, and the
        # scope lives here, where no comment listener sees it (docs/adr/0120).
        from mycelium_core.services import comment_search as _comment_search

        await _comment_search.mark_comments_of_task_dirty(session, task_id=task_id)
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="task",
        entity_id=task_id,
        action="update",
        diff={k: str(v) for k, v in values.items()},
    )
    await _log_task_revision(
        session,
        org_id=org_id,
        actor_id=actor_id,
        task_id=task_id,
        version_from=expected_version,
        version_to=new_version,
        changed_fields=list(values.keys()),
        channel=channel,
        edit_session_id=edit_session_id,
        restored_from=restored_from,
    )
    new_assignee_id = values.get("assignee_id", previous_assignee_id)
    if new_assignee_id is not None and new_assignee_id != previous_assignee_id:
        await outbound_events.task_assigned(
            session,
            org_id=org_id,
            task_id=task_id,
            previous_assignee_id=previous_assignee_id,
            version=new_version,
        )
    return new_version


async def append_to_description(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    task_id: uuid.UUID,
    text: str,
    separator: str = "\n\n",
    expected_version: int | None = None,
    dedupe_if_tail_matches: bool = False,
    channel: str = "api",
) -> tuple[int, int]:
    """Append ``text`` to ``task.description`` without reading the body
    first (task 4ac39ecf). Mirror of ``notes.append_to_note_field``;
    returns ``(new_version, appended_chars)``.

    ``expected_version=None`` -> use the just-loaded version (append on
    current state; concurrent writers surface as stale_version).
    ``dedupe_if_tail_matches=True`` -> no-op when the body already ends
    with ``text``. ``BODY_LIMIT_EXCEEDED`` when the resulting body
    would exceed ``settings.note_body_max_bytes`` (the same cap as
    notes; description is the symmetric long-form field).
    """
    from mycelium_core.config import get_settings as _get_settings
    from mycelium_core.services.notes import _collapsed_concat as _concat

    task = await get_task(session, org_id=org_id, task_id=task_id)
    current = task.description or ""
    if dedupe_if_tail_matches and current and current.rstrip().endswith(text.rstrip()):
        return task.version, 0
    new_value = _concat(current, separator, text)
    text_patch.assert_body_within_cap(new_value, max_bytes=_get_settings().note_body_max_bytes)
    eff_version = expected_version if expected_version is not None else task.version
    values: dict[str, Any] = {"description": new_value}
    new_version = await optimistic_update(
        session,
        Task,
        pk=task_id,
        expected_version=eff_version,
        values=values,
    )
    _task_search.mark_task_dirty(session, task_id)
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="task",
        entity_id=task_id,
        action="description.append",
        diff={"description_appended_chars": str(len(text))},
    )
    await _log_task_revision(
        session,
        org_id=org_id,
        actor_id=actor_id,
        task_id=task_id,
        version_from=eff_version,
        version_to=new_version,
        changed_fields=["description"],
        channel=channel,
        edit_session_id=None,
        restored_from=None,
    )
    return new_version, len(text)


async def prepend_to_description(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    task_id: uuid.UUID,
    text: str,
    separator: str = "\n\n",
    expected_version: int | None = None,
    dedupe_if_head_matches: bool = False,
    channel: str = "api",
) -> tuple[int, int]:
    """Prepend ``text`` to the FRONT of ``task.description`` without
    reading the body first (task 5662a07f; mirror of
    ``append_to_description``). Returns ``(new_version, prepended_chars)``.

    ``expected_version=None`` -> prepend onto the current version.
    ``dedupe_if_head_matches=True`` -> no-op when the body already starts
    with ``text``. ``BODY_LIMIT_EXCEEDED`` past the body cap.
    """
    from mycelium_core.config import get_settings as _get_settings
    from mycelium_core.services.notes import _collapsed_concat as _concat

    task = await get_task(session, org_id=org_id, task_id=task_id)
    current = task.description or ""
    if dedupe_if_head_matches and current and current.lstrip().startswith(text.lstrip()):
        return task.version, 0
    # Swap the concat order vs append: text goes BEFORE the current body.
    new_value = _concat(text, separator, current)
    text_patch.assert_body_within_cap(new_value, max_bytes=_get_settings().note_body_max_bytes)
    eff_version = expected_version if expected_version is not None else task.version
    new_version = await optimistic_update(
        session,
        Task,
        pk=task_id,
        expected_version=eff_version,
        values={"description": new_value},
    )
    _task_search.mark_task_dirty(session, task_id)
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="task",
        entity_id=task_id,
        action="description.prepend",
        diff={"description_prepended_chars": str(len(text))},
    )
    await _log_task_revision(
        session,
        org_id=org_id,
        actor_id=actor_id,
        task_id=task_id,
        version_from=eff_version,
        version_to=new_version,
        changed_fields=["description"],
        channel=channel,
        edit_session_id=None,
        restored_from=None,
    )
    return new_version, len(text)


def _coerce_task_restore_values(payload: dict[str, Any]) -> dict[str, Any]:
    """JSON snapshot values come back as strings (Decimal, date,
    datetime, UUID) per ``_json_safe`` in entity_revisions; coerce
    them back to Python types the service layer / SQLAlchemy expect.
    Unknown keys are filtered upstream by ``restorable_payload``.
    """
    out: dict[str, Any] = {}
    for key, value in payload.items():
        if value is None:
            out[key] = None
            continue
        if key in {"importance", "urgency", "duration_minutes"}:
            out[key] = int(value)
        elif key == "start_date":
            out[key] = dt.date.fromisoformat(value) if isinstance(value, str) else value
        elif key in {"due_date", "start_at"}:
            out[key] = dt.datetime.fromisoformat(value) if isinstance(value, str) else value
        elif key in {"estimate_effort_h", "monetary_cost"}:
            out[key] = Decimal(value) if not isinstance(value, Decimal) else value
        elif key in {"parent_task_id", "budget_id"}:
            out[key] = uuid.UUID(value) if isinstance(value, str) else value
        elif key == "necessity":
            out[key] = Necessity(value) if not isinstance(value, Necessity) else value
        elif key == "required_capabilities":
            out[key] = list(value)
        else:
            out[key] = value
    return out


async def replace_in_description(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    task_id: uuid.UUID,
    find: str,
    replace: str,
    expected_version: int | None = None,
    count: int = 0,
    channel: str = "api",
) -> tuple[int, int]:
    """Anchored find/replace inside ``task.description`` without
    resending it. The task-description twin of
    ``note_parts.replace_in_part`` and ``annotations.replace_in_body``:
    the description was the one markdown document of the three that could
    be appended and prepended to but never amended in place.

    ``count`` <= 0 replaces every occurrence, a positive ``count`` only
    the first N. Returns ``(new_version, replacements)``. A no-op --
    ``find`` empty or absent -- returns ``(current_version, 0)`` WITHOUT
    bumping the version and without asserting ``expected_version``
    (nothing changed, so nothing to race). ``expected_version=None``
    replaces on the current version, matching the blind-write contract of
    the append/prepend twins. ``BODY_LIMIT_EXCEEDED`` past the body cap.
    """
    from mycelium_core.config import get_settings as _get_settings

    await require_role(session, org_id, actor_id, Role.member)
    task = await get_task(session, org_id=org_id, task_id=task_id)
    body = task.description or ""
    occurrences = body.count(find) if find else 0
    if occurrences == 0:
        return task.version, 0
    n = occurrences if count <= 0 else min(count, occurrences)
    new_body = body.replace(find, replace) if count <= 0 else body.replace(find, replace, count)
    text_patch.assert_body_within_cap(new_body, max_bytes=_get_settings().note_body_max_bytes)
    eff_version = expected_version if expected_version is not None else task.version
    new_version = await optimistic_update(
        session,
        Task,
        pk=task_id,
        expected_version=eff_version,
        values={"description": new_body},
    )
    _task_search.mark_task_dirty(session, task_id)
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="task",
        entity_id=task_id,
        action="description.replace",
        diff={"replacements": str(n)},
    )
    await _log_task_revision(
        session,
        org_id=org_id,
        actor_id=actor_id,
        task_id=task_id,
        version_from=eff_version,
        version_to=new_version,
        changed_fields=["description"],
        channel=channel,
        edit_session_id=None,
        restored_from=None,
    )
    return new_version, n


async def restore_revision(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    task_id: uuid.UUID,
    revision_id: uuid.UUID,
    expected_version: int,
    fields: Sequence[str] | None = None,
) -> int:
    """Revert a task's restorable fields to the snapshot stored in
    ``revision_id``. Produces a NEW sealed revision on the
    ``restore`` channel with ``restored_from = revision_id``; the
    source revision is never mutated.

    ``fields=None`` restores every field allowed by
    ``restorable_payload``; a non-empty ``fields`` narrows the
    subset and rejects non-restorable names (DomainError) so a
    caller can't sneak owner/state through.

    The task's cost and budget are the owner's to write (docs/adr/0109): a
    non-owner naming them is refused before anything is read; restoring
    everything restores, for a non-owner, everything else, and leaves the
    economic fields as they are, which it could not read anyway.
    """
    if fields is not None:
        await economics.grant_to_write(
            session, org_id=org_id, actor_id=actor_id, entity="task", written=fields
        )
    grant = await economics.grant_if_reader(session, org_id=org_id, actor_id=actor_id)
    revision = await _revisions.get_revision(
        session,
        revision_id=revision_id,
        entity_kind=_revisions.ENTITY_KIND_TASK,
        entity_id=task_id,
    )
    payload = _revisions.restorable_payload(revision, fields=fields)
    if grant is None:
        payload = {k: v for k, v in payload.items() if k not in economics.ECONOMIC_INPUTS["task"]}
    values = _coerce_task_restore_values(payload)
    if not values:
        raise DomainError(MessageCode.DOMAIN_ERROR)
    return await update_task(
        session,
        org_id=org_id,
        actor_id=actor_id,
        task_id=task_id,
        expected_version=expected_version,
        values=values,
        channel="restore",
        edit_session_id=None,
        restored_from=revision_id,
        economic_grant=grant,
    )


_SCHEDULE_FIELDS = frozenset(
    {
        "schedule_mode",
        "constraint_kind",
        "constraint_date",
        "remaining_effort_h",
        "actual_start",
        "is_milestone",
    }
)


async def set_schedule_fields(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    task_id: uuid.UUID,
    expected_version: int,
    values: dict[str, Any],
) -> int:
    """Write-back of scheduler pins/constraints (FR-4, docs/adr/0004).
    The next recompute reads these; manual/constraint survive it."""
    if not values:
        raise DomainError(MessageCode.DOMAIN_ERROR)
    unknown = set(values) - _SCHEDULE_FIELDS
    if unknown:
        raise DomainError(MessageCode.DOMAIN_ERROR)
    await require_role(session, org_id, actor_id, Role.member)
    await get_task(session, org_id=org_id, task_id=task_id)
    new_version = await optimistic_update(
        session,
        Task,
        pk=task_id,
        expected_version=expected_version,
        values=values,
    )
    # Scheduler write-back doesn't touch ``title``/``description``/
    # checklist, so the resync either short-circuits on the unchanged
    # content_hash or, on a task at ``index_scope='none'``, repeats an
    # already-idempotent delete; no embed is paid on either branch. The
    # mark is still required so the listener path doesn't go stale on a
    # future combined update.
    _task_search.mark_task_dirty(session, task_id)
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="task",
        entity_id=task_id,
        action="set_schedule",
        diff={k: str(v) for k, v in values.items()},
    )
    return new_version


async def set_verifier(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    task_id: uuid.UUID,
    expected_version: int,
    verifier_id: uuid.UUID | None = None,
    verifier_handle: str | None = None,
) -> tuple[int, Identity | None]:
    """Name who checks the task's work in a checking station, or nobody.
    Returns the new version and the verifier.

    The verifier is not the assignee: the assignee does the work, and
    reading it as the checker would stop every task a person was assigned
    during the work (migration 0060). With nobody named, any worker that is
    not an author of the round checks it (``authorship.round_author``).

    A person named here asked to check the work themselves, and a model does
    not close the task while they are (``task_leases.assert_may_close``).
    So a person is named by the person or by an agent the person asked to,
    and removed or replaced only by a person: a model that could clear the
    name could clear its way to the close. Naming an agent identity, or
    nobody in place of one, is open to any member.

    ``verifier_id`` takes an identity id or a member's user id, and
    ``verifier_handle`` a handle, as the assignee does
    (``identities.resolve_assignee``, ``identities.lookup_by_handle``)."""
    await require_role(session, org_id, actor_id, Role.member)
    task = await get_task(session, org_id=org_id, task_id=task_id)
    current = (
        await session.get(Identity, task.verifier_id) if task.verifier_id is not None else None
    )
    new: Identity | None = None
    if verifier_handle:
        new = await identities_svc.lookup_by_handle(session, org_id=org_id, handle=verifier_handle)
        if new is None:
            raise NotFoundError(
                MessageCode.IDENTITY_NOT_FOUND,
                passed=verifier_handle,
                expected="identity handle",
                valid_handles=await identities_svc.list_handles(session, org_id=org_id),
            )
        new = await identities_svc.require_bindable_identity(session, org_id=org_id, ident=new)
    elif verifier_id is not None:
        new = await session.get(
            Identity,
            await identities_svc.resolve_assignee(session, org_id=org_id, assignee_id=verifier_id),
        )
    new_id = new.id if new is not None else None
    if (
        current is not None
        and current.kind == IdentityKind.user
        and current.id != new_id
        and (await caller_svc.current(session)).is_model
    ):
        raise ForbiddenError(MessageCode.TASK_VERIFIER_PERSON_ONLY)
    version = await optimistic_update(
        session,
        Task,
        pk=task_id,
        expected_version=expected_version,
        values={"verifier_id": new_id},
    )
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="task",
        entity_id=task_id,
        action="set_verifier",
        diff={
            "from": str(current.id) if current is not None else None,
            "to": str(new_id) if new_id is not None else None,
        },
    )
    await _log_task_revision(
        session,
        org_id=org_id,
        actor_id=actor_id,
        task_id=task_id,
        version_from=expected_version,
        version_to=version,
        changed_fields=["verifier_id"],
        channel="system",
        edit_session_id=None,
    )
    return version, new


def reopens(*, was_ending: bool, now_ending: bool) -> bool:
    """Whether a move starts a new round of the task's work: out of a state
    that ends the work (terminal, or ``closes_work``) into one that does not.
    One statement of it, read by every write that moves a task."""
    return was_ending and not now_ending


async def set_state(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    task_id: uuid.UUID,
    expected_version: int,
    state_id: uuid.UUID,
    worker_id: uuid.UUID | None = None,
    duplicate_of: uuid.UUID | None = None,
    decision_id: uuid.UUID | None = None,
    report: _verifications.CheckReport | None = None,
    cost: _verifications.PossessionCost | None = None,
    _lease_checked: bool = False,
) -> int:
    """Move a task between workflow states, and end any possession of it.

    Possession (migration 0017) constrains this call in two ways, and
    both are about the same thing: a lease is held for the duration of
    ONE state.

    - A task somebody else holds cannot be moved by a third party. A task
      nobody holds can be moved by a person and by the server, which
      keeps the UI and the scheduler working. An agent credential, the
      CLI's included, must take it first (``assert_may_move``).
    - Moving a held task to a DIFFERENT state releases the lease, in this
      transaction. That is what makes "moved it to the checking station
      and carried on working" a refused write rather than a habit to be
      discouraged in prose: after the move the caller holds nothing, and
      its next write to the task says so.

    Neither rule names a state. The workflow is configuration and a
    project can override it, which is the same reason the terminal check
    below reads ``is_terminal`` instead of a state name.

    ``_lease_checked`` is set by ``task_leases.pull``, which transitions a
    task in the same breath as taking it: the lease does not exist yet at
    that point, so checking for one would be checking the state of the
    world before the call the caller is inside.

    ``duplicate_of`` and ``decision_id`` are what a move into a
    closing state names beyond the check, when the state asks for it
    (``workflow_states.close_evidence``, checked by
    ``task_leases.assert_may_close``). Named on any other move they are
    refused: nothing would record them.

    Moving out of a state that ends the work into one that does not reopens
    the task, and starts a new round of its work (``Task.work_round``): who
    authored the work before is not who authored the work being redone. The
    reopen is written onto the verification that closed the round, if one
    did (``verifications.mark_reopened``).

    A move out of a checking station into a state that is not one ends a
    check, closing the work or sending it back, and is recorded
    (``verifications.record``) with ``report``: the commit checked, the
    acceptance commands and, sending it back, the cause, which an agent
    must give. ``report`` on any other move is refused. ``cost`` is what
    the caller's own possession, which the move ends, cost it.

    A model entering a checking station has written a handoff in this round
    (``work_handoff.assert_written``, docs/adr/0125).
    """
    await require_role(session, org_id, actor_id, Role.member)
    from mycelium_core.services import task_leases as _leases

    # The call's worker, whichever door named it: the argument, the REST
    # header, a hosted execution's. Everything below that asks who is moving
    # (the close check, the release, the handoff and the record of the move)
    # reads this one value, so the move cannot be recorded under no worker
    # while its revision names one.
    worker_id = await workers_svc.call_worker(
        session, org_id=org_id, actor_id=actor_id, worker_id=worker_id
    )
    # A version somebody else's move left behind is said first, before what
    # the task is now is asked about the move: who sent it chose from a
    # state the task is no longer in, and "not allowed from here" or "take
    # it first" would be true of a move nobody asked for (task cb21b16d).
    task = await _hold_at_version(
        session,
        org_id=org_id,
        task_id=task_id,
        expected_version=expected_version,
        also_hold=duplicate_of,
    )
    if not _lease_checked:
        await _leases.assert_may_move(
            session, org_id=org_id, actor_id=actor_id, task_id=task_id, worker_id=worker_id
        )
    workflow = await wf.effective_workflow_for_task(session, org_id, task_id)
    old_state_id = task.state_id
    if not await wf.state_in_workflow(session, workflow.id, state_id):
        raise await wf.refuse_transition(session, workflow.id, old_state_id, state_id)
    if old_state_id != state_id:
        await wf.assert_transition(session, workflow.id, old_state_id, state_id)
    # Terminal detection reuses the SAME notion the scheduler uses
    # (``WorkflowState.is_terminal``), never a hardcoded state name.
    flags: dict[uuid.UUID, tuple[bool, bool, bool, str]] = {
        sid: (is_term, closes, checks, evidence)
        for sid, is_term, closes, checks, evidence in (
            await session.execute(
                select(
                    WorkflowState.id,
                    WorkflowState.is_terminal,
                    WorkflowState.closes_work,
                    WorkflowState.checks_work,
                    WorkflowState.close_evidence,
                ).where(WorkflowState.id.in_({old_state_id, state_id}))
            )
        ).all()
    }
    none = (False, False, False, CloseEvidence.check.value)
    was_terminal, was_closing, from_station, _ = flags.get(old_state_id, none)
    now_terminal, closes_work, into_station, evidence = flags.get(state_id, none)
    closing = closes_work and old_state_id != state_id
    if not closing and (duplicate_of is not None or decision_id is not None):
        raise DomainError(
            MessageCode.TASK_CLOSE_EVIDENCE_INVALID,
            reason="not_a_close",
            **await wf.move_params(session, workflow.id, old_state_id, state_id),
        )
    # A check ends when the task leaves a station for a state that is not
    # one, closing the work or sending it back; a move into a final state
    # that closes nothing is neither, and is not a check's outcome.
    ends_check = (
        old_state_id != state_id
        and from_station
        and not into_station
        and (closes_work or not now_terminal)
    )
    caller = await caller_svc.current(session)
    # A task waiting for a person's decision is not moved by a model.
    await _escalations.assert_not_waiting(session, task_id=task_id)
    # Nor is one a dependency holds back started by a model (docs/adr/0113).
    await _readiness.assert_may_start(
        session, task_id=task_id, from_state_id=old_state_id, into_state_id=state_id
    )
    outcome = (
        _verifications.outcome_of(closes_work=closes_work, close_evidence=evidence)
        if ends_check
        else None
    )
    if outcome is None and report is not None:
        raise DomainError(MessageCode.TASK_CHECK_REPORT_INVALID, reason="not_a_check")
    checked = (
        _verifications.check_report(report, outcome=outcome, caller=caller)
        if outcome is not None
        else None
    )
    # The attempt the move ends, read before the database moves it on.
    attempt_round = task.check_round
    # Whose work it was, read before the move leaves the station.
    authors = (
        await _verifications.round_authors(session, task_id=task_id) if outcome is not None else []
    )
    # Declaring the work done is checked even on the pull path
    # (``_lease_checked``): that is the path that let an agent take a task
    # and close it in one call.
    check = None
    if closing:
        try:
            check = await _leases.assert_may_close(
                session,
                org_id=org_id,
                task_id=task_id,
                into_state_id=state_id,
                worker_id=worker_id,
                duplicate_of=duplicate_of,
                decision_id=decision_id,
            )
        except DomainError as exc:
            # A refused close is a refused move, and says which: the guard
            # is asked about a target state and knows neither where the
            # task comes from nor where else it may go, so the move is
            # named here, the one place that knows it (task 774fed68). Same
            # class, code and reason: only the context is added.
            raise type(exc)(
                exc.code,
                **exc.params,
                **await wf.move_params(session, workflow.id, old_state_id, state_id),
            ) from exc
    # What the check is judged against: the task's contract and the
    # attempt's commitment (``contracts.check_close``), once the caller is
    # one that may close at all: a refusal of who closes comes before one of
    # what the report says.
    judged = (
        await _contracts.check_close(
            session,
            task=task,
            report=checked,
            outcome=outcome,
            caller=caller,
            worker_id=worker_id,
            send_backs=await _escalations.failures_since_last(session, task_id=task_id),
        )
        if outcome is not None and checked is not None
        else None
    )
    # A model passes work on for checking with its handoff written
    # (docs/adr/0125). Asked last: a refusal of who moves, or of where to,
    # comes before one of what it wrote.
    if into_station and old_state_id != state_id:
        await _handoffs.assert_written(session, org_id=org_id, task_id=task_id, worker_id=worker_id)
    # End the possession before the move is written, so the move can record
    # whether it was the holder passing the work on. Before the completion
    # fan-out below too, so a handoff notification never describes a task
    # that still reads as held by the worker who just passed it on.
    ended = (
        await _leases.release_on_transition(
            session,
            org_id=org_id,
            actor_id=actor_id,
            task_id=task_id,
            new_state_id=state_id,
            ends_work=now_terminal or closes_work,
            worker_id=worker_id,
            cost=cost,
        )
        if old_state_id != state_id
        else None
    )
    if ended is None and cost is not None:
        # A move that keeps the state ends no possession to charge.
        raise DomainError(MessageCode.TASK_CHECK_REPORT_INVALID, reason="cost_without_possession")
    released, ended_lease = ended if ended is not None else (None, None)
    reopening = old_state_id != state_id and reopens(
        was_ending=was_terminal or was_closing, now_ending=now_terminal or closes_work
    )
    values: dict[str, Any] = {"state_id": state_id}
    # Whether the move passes the task into a checking station: the holder's
    # worker on a handoff into a state that is one at the time of the move
    # (a ``handoff`` the database records with the move, ``TaskMove``).
    # Read now rather than at the close: a state flagged later would
    # otherwise turn an old pull into it into work passed on for a check.
    handed_over = released is LeaseRelease.handoff and into_station and worker_id is not None
    if old_state_id != state_id and reopening:
        values["work_round"] = Task.work_round + 1
    # Read before the write: the round the check was of, or the round the
    # reopen leaves.
    round_before = task.work_round
    checker_identity_id = (
        await workers_svc.caller_identity(
            session, org_id=org_id, actor_id=actor_id, token_id=caller.token_id
        )
        if outcome is not None or reopening
        else None
    )
    if old_state_id != state_id:
        # Who is moving it, for the record the database writes of the move.
        await _leases.arm_move(
            session,
            org_id=org_id,
            actor_id=actor_id,
            task_id=task_id,
            handed_over=handed_over,
        )
    new_version = await optimistic_update(
        session,
        Task,
        pk=task_id,
        expected_version=expected_version,
        values=values,
    )
    _task_search.mark_task_dirty(session, task_id)
    verification = (
        await _verifications.record(
            session,
            org_id=org_id,
            task_id=task_id,
            work_round=round_before,
            outcome=outcome,
            from_state_id=old_state_id,
            into_state_id=state_id,
            caller=caller,
            checker_identity_id=checker_identity_id,
            authors=authors,
            # The checker's own possession only: one somebody else held and
            # this move took away is not what the check cost.
            lease=ended_lease if released in (LeaseRelease.done, LeaseRelease.handoff) else None,
            report=checked,
            # The decision the close cited, as ``assert_may_close`` checked
            # it: what a person's move names is checked too.
            decision_id=(
                uuid.UUID(check["decision_id"])
                if check is not None and check.get("decision_id")
                else None
            ),
            commitment_id=(
                judged.commitment.id
                if judged is not None and judged.commitment is not None
                else None
            ),
            contract_revision=(
                judged.revision.revision
                if judged is not None and judged.revision is not None
                else None
            ),
        )
        if outcome is not None and checked is not None
        else None
    )
    if verification is not None and outcome is not None and judged is not None:
        await _contracts.end_check(
            session,
            commitment=judged.commitment,
            outcome=outcome,
            verification_id=verification.id,
        )
    elif old_state_id != state_id and (closes_work or now_terminal):
        # A move that ends the work with no check ends the attempt too.
        await _contracts.end_by_move(
            session, task_id=task_id, check_round=attempt_round, closes_work=closes_work
        )
    escalation = (
        await _escalations.after_check(
            session,
            org_id=org_id,
            actor_id=actor_id,
            task_id=task_id,
            verification=verification,
            request=checked.request if checked is not None else None,
        )
        if verification is not None
        else None
    )
    if old_state_id != state_id and (now_terminal or closes_work):
        await _escalations.resolve_by_move(
            session,
            org_id=org_id,
            actor_id=actor_id,
            task_id=task_id,
            into_state=(
                await session.execute(
                    select(WorkflowState.name).where(WorkflowState.id == state_id)
                )
            ).scalar_one(),
        )
    if ended is not None:
        escalation = (
            await _escalations.after_spend(
                session,
                org_id=org_id,
                actor_id=actor_id,
                task_id=task_id,
                ends_work=now_terminal or closes_work,
            )
            or escalation
        )
    reopened = (
        await _verifications.mark_reopened(
            session,
            task_id=task_id,
            closed_round=round_before,
            by_identity_id=checker_identity_id,
            cause=_verifications.ReopenCause.reopen,
        )
        if reopening
        else None
    )
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="task",
        entity_id=task_id,
        action="set_state",
        # Both ends of the move, so the log alone says what happened: the
        # work digest reads transitions from here, and ``entity_revision``,
        # which also has them, is purged after its retention window.
        diff={
            "from_state_id": str(old_state_id),
            "state_id": str(state_id),
            # Which session moved it, beside the credential the row already
            # records: several sessions share one credential.
            **({"worker_id": str(worker_id)} if worker_id is not None else {}),
            **({"check": check} if check is not None else {}),
            **({"verification_id": str(verification.id)} if verification is not None else {}),
            **({"reopens_verification_id": str(reopened)} if reopened is not None else {}),
            **({"escalation_id": str(escalation.id)} if escalation is not None else {}),
        },
    )
    await _log_task_revision(
        session,
        org_id=org_id,
        actor_id=actor_id,
        task_id=task_id,
        version_from=expected_version,
        version_to=new_version,
        changed_fields=["state_id"],
        channel="system",
        edit_session_id=None,
    )
    if old_state_id != state_id and now_terminal:
        # A function-local import: ``user_reports`` files its reports through
        # this module, as ``task_leases`` above moves tasks through it.
        from mycelium_core.services import user_reports as _reports

        await _reports.tell_ended(session, task_id=task_id, state_id=state_id, version=new_version)
    if old_state_id != state_id:
        # Workspace webhooks (ADR-0090): task.state_changed, plus task.closed
        # into a terminal state. A no-op move (same state) is not an event.
        await outbound_events.task_state_changed(
            session,
            org_id=org_id,
            task_id=task_id,
            from_state_id=old_state_id,
            version=new_version,
        )
    # Coordination handoff fan-out (docs/adr/0025, P4): fire ONLY when
    # the transition crosses INTO a terminal state from a non-terminal
    # one (re-entering the same terminal state is a no-op -- idempotent
    # by construction). ADDITIVE + NON-FATAL: a coordination failure is
    # swallowed inside the hook; the state transition above is the
    # source of truth and is never rolled back by it. Imported lazily
    # to avoid a tasks<->notifications<->coordination import cycle.
    if now_terminal and not was_terminal:
        from mycelium_core.services import coordination as _coord
        from mycelium_core.services import recurrence as _rec

        await session.refresh(task)
        await _coord.on_task_completed(session, org_id=org_id, actor_id=actor_id, task=task)
        # Recurrence spawn (migration 0094 ``tasks.recurrence``): if the
        # just-completed task carries a recurrence spec, materialise the
        # next occurrence as a fresh row in the initial state with the
        # window shifted forward. No-op when ``recurrence`` is NULL or
        # the chain has ended (past ``until``).
        await _rec.maybe_spawn_next(session, org_id=org_id, actor_id=actor_id, task=task)
    return new_version


async def realign_state(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    task_id: uuid.UUID,
    cause: str,
) -> bool:
    """Put a task whose state is not in its effective workflow into the
    counterpart state of that workflow (``workflow.counterpart_state``).
    Returns whether it moved; a task already in its workflow is left alone.

    Called after every write that can change a task's effective workflow:
    a move to another project (``tag_assignment.set_structural``), a
    project given another workflow, another workflow made the default.
    Before task e052b320 none of them touched the state, and a task left in
    a state of its old workflow could never move again.

    It is a consequence of the write that caused it, not a move somebody
    chose, so it asks for no transition and no expected version, and
    ``cause`` says in the audit row what caused it. Like any change of
    state it ends a possession, since a lease is held for one state: the
    holder did not hand anything on, so the release is ``preempted``.

    Taking the task out of a checking station without closing it is a
    send-back, whoever caused it: it is recorded as a check with outcome
    ``todo`` and cause ``realigned`` and counted toward the workflow's
    threshold (``escalations.after_check``). A model moving a task to a
    project whose workflow has no station and back sent the work round
    without any check counting it (eighth verification of task f17b0650).
    """
    task = await get_task(session, org_id=org_id, task_id=task_id, include_deleted=True)
    # Read now: the writes below expire the ORM copy.
    version, state_id, round_before = task.version, task.state_id, task.work_round
    attempt_round = task.check_round
    workflow = await wf.effective_workflow_for_task(session, org_id, task_id)
    if await wf.state_in_workflow(session, workflow.id, state_id):
        return False
    old = await session.get(WorkflowState, state_id)
    if old is None:
        raise DomainError(MessageCode.WORKFLOW_INVALID)
    target = await wf.counterpart_state(session, old, workflow.id)
    from mycelium_core.services import task_leases as _leases

    await _leases.release(
        session,
        org_id=org_id,
        actor_id=actor_id,
        task_id=task_id,
        reason=LeaseRelease.preempted,
        require_holder=False,
    )
    reopening = reopens(
        was_ending=old.is_terminal or old.closes_work,
        now_ending=target.is_terminal or target.closes_work,
    )
    caller = await caller_svc.current(session)
    # Out of a station is never into a state that closes work: the
    # counterpart of a state that does not close work does not either
    # (``workflow.counterpart_state``).
    leaves_station = old.checks_work and not target.checks_work
    # Whose work it was, read before the move leaves the station.
    authors = (
        await _verifications.round_authors(session, task_id=task_id) if leaves_station else None
    )
    # A change of state like any other, whoever caused it: recorded with its
    # mover by the database, for the authors of the round
    # (``authorship.round_author``).
    await _leases.arm_move(session, org_id=org_id, actor_id=actor_id, task_id=task_id)
    new_version = await optimistic_update(
        session,
        Task,
        pk=task_id,
        expected_version=version,
        values={
            "state_id": target.id,
            **({"work_round": Task.work_round + 1} if reopening else {}),
        },
    )
    _task_search.mark_task_dirty(session, task_id)
    if leaves_station:
        sent_back = await _verifications.record(
            session,
            org_id=org_id,
            task_id=task_id,
            work_round=round_before,
            outcome=VerificationOutcome.todo,
            from_state_id=old.id,
            into_state_id=target.id,
            caller=caller,
            checker_identity_id=await workers_svc.caller_identity(
                session, org_id=org_id, actor_id=actor_id, token_id=caller.token_id
            ),
            authors=authors,
            lease=None,
            report=_verifications.CheckReport(cause=FailureCause.realigned),
        )
    if leaves_station or (target.is_terminal and not target.closes_work):
        # A change of workflow ends the attempt; nobody's check did.
        await _contracts.end_by_move(
            session, task_id=task_id, check_round=attempt_round, closes_work=False
        )
    if leaves_station:
        await _escalations.after_check(
            session,
            org_id=org_id,
            actor_id=actor_id,
            task_id=task_id,
            verification=sent_back,
            request=None,
            workflow_id=old.workflow_id,
        )
    # A reopen is recorded whoever caused it: the work a check closed came
    # back, and the record of that check says so (second verification of
    # task 17559804). Caused by a person or the system changing the
    # workflow, it is a reconfiguration, not a defect the check let
    # through, and the rate of escaped defects leaves it out; caused by a
    # model, it is a reopen like any other (sixth verification).
    reopened = None
    if reopening:
        reopened = await _verifications.mark_reopened(
            session,
            task_id=task_id,
            closed_round=round_before,
            by_identity_id=await workers_svc.caller_identity(
                session, org_id=org_id, actor_id=actor_id, token_id=caller.token_id
            ),
            cause=(
                _verifications.ReopenCause.reopen
                if caller.is_model
                else _verifications.ReopenCause.reconfiguration
            ),
        )
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="task",
        entity_id=task_id,
        action="set_state",
        diff={
            "from_state_id": str(old.id),
            "state_id": str(target.id),
            "cause": cause,
            **({"reopens_verification_id": str(reopened)} if reopened is not None else {}),
        },
    )
    await _log_task_revision(
        session,
        org_id=org_id,
        actor_id=actor_id,
        task_id=task_id,
        version_from=version,
        version_to=new_version,
        changed_fields=["state_id"],
        channel="system",
        edit_session_id=None,
    )
    await outbound_events.task_state_changed(
        session, org_id=org_id, task_id=task_id, from_state_id=old.id, version=new_version
    )
    return True


async def realign_states(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    cause: str,
    project_tag_id: uuid.UUID | None = None,
) -> list[uuid.UUID]:
    """``realign_state`` for every task outside its effective workflow, or
    every such task of one project. Returns the ids of the tasks moved."""
    moved = []
    for task_id in await wf.misaligned_task_ids(session, org_id, project_tag_id=project_tag_id):
        if await realign_state(
            session, org_id=org_id, actor_id=actor_id, task_id=task_id, cause=cause
        ):
            moved.append(task_id)
    return moved


async def _set(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    task_id: uuid.UUID,
    expected_version: int,
    values: dict[str, Any],
    action: str,
) -> int:
    # Validate existence (include deleted: restore needs to see the
    # soft-deleted row). The actual flag flip + audit is shared with
    # notes via lifecycle.transition.
    await get_task(session, org_id=org_id, task_id=task_id, include_deleted=True)
    # A model does not delete, archive or restore a task waiting for a
    # person: deleting it took the task and its escalation out of the
    # person's sight (second verification of task f17b0650).
    await _escalations.assert_not_waiting(session, task_id=task_id)
    new_version = await lifecycle.transition(
        session,
        model_cls=Task,
        org_id=org_id,
        actor_id=actor_id,
        entity_id=task_id,
        expected_version=expected_version,
        values=values,
        audit_entity="task",
        audit_action=action,
    )
    # archive / soft_delete / restore -- lifecycle.transition issues a
    # Core UPDATE so the mapper listener won't fire. Mark dirty: the
    # resync re-reads the task and, for soft_delete (deleted_at set),
    # the loader returns None which triggers cleanup of pointer + blob.
    _task_search.mark_task_dirty(session, task_id)
    # Discrete lifecycle revisions land on the ``system`` channel:
    # they're not free-text edits and don't coalesce with the SPA's
    # editing session, but the timeline should still show them.
    await _log_task_revision(
        session,
        org_id=org_id,
        actor_id=actor_id,
        task_id=task_id,
        version_from=expected_version,
        version_to=new_version,
        changed_fields=[f"_{action}", *values.keys()],
        channel="system",
        edit_session_id=None,
    )
    return new_version


async def archive_task(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    task_id: uuid.UUID,
    expected_version: int,
    archived: bool = True,
) -> int:
    return await _set(
        session,
        org_id=org_id,
        actor_id=actor_id,
        task_id=task_id,
        expected_version=expected_version,
        values={"is_archived": archived},
        action="archive",
    )


async def soft_delete_task(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    task_id: uuid.UUID,
    expected_version: int,
) -> int:
    return await _set(
        session,
        org_id=org_id,
        actor_id=actor_id,
        task_id=task_id,
        expected_version=expected_version,
        values={"deleted_at": dt.datetime.now(tz=dt.UTC)},
        action="soft_delete",
    )


async def restore_task(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    task_id: uuid.UUID,
    expected_version: int,
) -> int:
    return await _set(
        session,
        org_id=org_id,
        actor_id=actor_id,
        task_id=task_id,
        expected_version=expected_version,
        values={"deleted_at": None},
        action="restore",
    )


async def attach_tag(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    task_id: uuid.UUID,
    tag_id: uuid.UUID,
) -> None:
    await require_role(session, org_id, actor_id, Role.member)
    await get_task(session, org_id=org_id, task_id=task_id)
    kind = await _tag_kind(session, tag_id)
    # Dispatch by kind; the choke-point owns the write AND its audit row
    # (docs/adr/0003, services/tag_assignment), so nothing is logged
    # here a second time.
    if kind is TagKind.project:
        # Attaching a project is a MOVE, not an error: the client
        # follows the project, so the pair is swapped atomically instead
        # of this service expanding project -> client by hand.
        await tag_assignment.move_to_project(
            session,
            org_id=org_id,
            actor_id=actor_id,
            entity="task",
            entity_id=task_id,
            project_tag_id=tag_id,
        )
    elif kind is TagKind.client:
        # A client that contradicts the attached project is refused
        # there (TAG_CLIENT_PROJECT_MISMATCH): the project is the truth.
        await tag_assignment.set_client(
            session,
            org_id=org_id,
            actor_id=actor_id,
            entity="task",
            entity_id=task_id,
            client_tag_id=tag_id,
        )
    else:
        await tag_assignment.attach_generic(
            session,
            org_id=org_id,
            actor_id=actor_id,
            entity="task",
            entity_id=task_id,
            tag_id=tag_id,
        )


async def detach_tag(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    task_id: uuid.UUID,
    tag_id: uuid.UUID,
) -> None:
    await require_role(session, org_id, actor_id, Role.member)
    kind = await _tag_kind(session, tag_id)
    if kind in (TagKind.client, TagKind.project):
        # A task is exactly-one client AND exactly-one project
        # (docs/adr/0003), so there is no legal state to detach INTO:
        # re-pointing the task is a MOVE, i.e. attaching the wanted
        # project (which drags its client along).
        raise DomainError(MessageCode.TAG_STRUCTURAL_REQUIRED)
    # Free-form facet: the choke-point deletes it and logs the audit.
    await tag_assignment.detach_generic(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="task",
        entity_id=task_id,
        tag_id=tag_id,
    )


async def assign(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    task_id: uuid.UUID,
    user_id: uuid.UUID,
) -> None:
    """Add a member to the task's assignees; one already there changes
    nothing. Only that is answered as done: every integrity error used to be
    read as "already assigned", so an unknown user was dropped in silence."""
    await require_role(session, org_id, actor_id, Role.member)
    await get_task(session, org_id=org_id, task_id=task_id)
    await identities_svc.require_assignees(session, org_id=org_id, user_ids=[user_id])
    added = (
        await session.execute(
            pg_insert(TaskCollaborator)
            .values(org_id=org_id, task_id=task_id, user_id=user_id)
            .on_conflict_do_nothing(index_elements=["task_id", "user_id"])
            .returning(TaskCollaborator.user_id)
        )
    ).scalar_one_or_none()
    if added is None:
        return
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="task",
        entity_id=task_id,
        action="assign",
    )


async def unassign(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    task_id: uuid.UUID,
    user_id: uuid.UUID,
) -> None:
    await require_role(session, org_id, actor_id, Role.member)
    await session.execute(
        delete(TaskCollaborator).where(
            TaskCollaborator.task_id == task_id,
            TaskCollaborator.user_id == user_id,
        )
    )
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="task",
        entity_id=task_id,
        action="unassign",
    )


async def add_comment(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    task_id: uuid.UUID,
    body: str,
    author_identity_id: uuid.UUID | None = None,
    idempotency_key: str | None = None,
) -> Annotation:
    """A task comment is an annotation on the task description
    (``doc_kind='task_description'``, no anchor); a task's chronological
    general comments are its work diary. Delegates to the annotation
    service so tasks and notes share one model. ``author_identity_id``
    lets the MCP layer record an ai_assistant author.

    ``idempotency_key``: a retry with the same key and body returns the
    first comment instead of writing the entry twice (task 35f3f3a9)."""
    claimed = await idempotency.claim_create(
        session,
        org_id=org_id,
        actor_id=actor_id,
        operation="tasks.comment",
        idempotency_key=idempotency_key,
        request={"task_id": str(task_id), "body": body},
    )
    if claimed is not None and claimed.created_id is not None:
        return await _annotations.get_annotation(
            session, org_id=org_id, annotation_id=claimed.created_id
        )
    comment = await _annotations.create_comment(
        session,
        org_id=org_id,
        actor_id=actor_id,
        doc_kind="task_description",
        doc_id=task_id,
        body=body,
        author_identity_id=author_identity_id,
    )
    await idempotency.record_created(session, claimed, comment.id)
    return comment


async def list_comments(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    task_id: uuid.UUID,
    limit: int | None = None,
    after: tuple[dt.datetime, uuid.UUID] | None = None,
) -> list[Annotation]:
    """A task's comments, oldest first; ``limit`` and the ``after`` keyset
    page them (``annotations.list_for_doc``)."""
    return await _annotations.list_for_doc(
        session,
        org_id=org_id,
        doc_kind="task_description",
        doc_id=task_id,
        limit=limit,
        after=after,
    )
