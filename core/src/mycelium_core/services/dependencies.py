"""Dependency service (FR-3, docs/adr/0004 for the working-time
inequalities): typed edges, cycle detection before insert, DAG graph
query, derived blocked overlay. CPM scheduling consumes these in F3.
"""

from __future__ import annotations

import unicodedata
import uuid
from typing import Any

from sqlalchemy import delete, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core.errors import ConflictError, DomainError, NotFoundError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.dependency import (
    REASON_MAX,
    DependencyType,
    RemovedDependency,
    TaskDependency,
)
from mycelium_core.models.membership import Role
from mycelium_core.models.task import Task
from mycelium_core.models.task_tag import TaskTag
from mycelium_core.models.workflow import WorkflowState
from mycelium_core.services import audit, readiness
from mycelium_core.services.rbac import require_role
from mycelium_core.services.tasks import get_task


async def _adjacency(
    session: AsyncSession,
) -> dict[uuid.UUID, set[uuid.UUID]]:
    rows = (
        await session.execute(
            select(
                TaskDependency.predecessor_id,
                TaskDependency.successor_id,
            )
        )
    ).all()
    adj: dict[uuid.UUID, set[uuid.UUID]] = {}
    for pred, succ in rows:
        adj.setdefault(pred, set()).add(succ)
    return adj


def _reachable(
    adj: dict[uuid.UUID, set[uuid.UUID]],
    start: uuid.UUID,
    target: uuid.UUID,
) -> bool:
    seen: set[uuid.UUID] = set()
    stack = [start]
    while stack:
        node = stack.pop()
        if node == target:
            return True
        if node in seen:
            continue
        seen.add(node)
        stack.extend(adj.get(node, ()))
    return False


#: Characters Unicode files as letters or symbols and that draw nothing: the
#: Hangul fillers and the blank Braille pattern.
_BLANK_GLYPHS = frozenset("\u115f\u1160\u2800\u3164\uffa0")


def _says_something(words: str) -> bool:
    """Whether ``words`` has a character a reader sees. ``str.strip`` takes
    away white space only, so a zero-width space alone passed for a reason
    and every surface then showed an empty one. Marks count for nothing
    alone: they draw on the character before them."""
    return any(unicodedata.category(c)[0] in "LNPS" and c not in _BLANK_GLYPHS for c in words)


async def add_dependency(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    predecessor_id: uuid.UUID,
    successor_id: uuid.UUID,
    type: DependencyType,
    reason: str | None,
    lag_working_minutes: int = 0,
) -> TaskDependency:
    """Make the successor wait for the predecessor, for ``reason``: whoever
    later meets the wait decides about it from those words, so a dependency
    without them is refused (docs/adr/0129)."""
    why = (reason or "").strip()
    if not _says_something(why) or len(why) > REASON_MAX:
        raise DomainError(MessageCode.DEPENDENCY_REASON, limit=REASON_MAX)
    dep = TaskDependency(
        org_id=org_id,
        predecessor_id=predecessor_id,
        successor_id=successor_id,
        type=type,
        lag_working_minutes=lag_working_minutes,
        reason=why,
    )
    return await _insert(session, org_id=org_id, actor_id=actor_id, dep=dep, action="create")


async def _insert(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    dep: TaskDependency,
    action: str,
) -> TaskDependency:
    """Put ``dep`` in the graph: what a new dependency and one put back are
    both checked for."""
    await require_role(session, org_id, actor_id, Role.member)
    predecessor_id, successor_id = dep.predecessor_id, dep.successor_id
    if predecessor_id == successor_id:
        raise DomainError(MessageCode.DEPENDENCY_CYCLE)
    await get_task(session, org_id=org_id, task_id=predecessor_id)
    await get_task(session, org_id=org_id, task_id=successor_id)
    # The check below is exactly what keeps the graph acyclic, but only if
    # nothing is added between reading the graph and inserting: two
    # additions that read the same graph (0 -> 1 and 1 -> 0) would each find
    # no walk back and together close a cycle (theory/Deps.sym,
    # CONCURRENT_ADDS_BREAK). A transaction-scoped lock on this workspace's
    # graph makes read-then-insert one step; it is released at commit.
    # Removal takes no lock: removing an edge cannot close a cycle.
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"),
        {"k": f"task_dependencies:{org_id}"},
    )
    adj = await _adjacency(session)
    if _reachable(adj, successor_id, predecessor_id):
        raise DomainError(MessageCode.DEPENDENCY_CYCLE)
    twin = (
        await session.execute(
            select(TaskDependency.id).where(
                TaskDependency.predecessor_id == predecessor_id,
                TaskDependency.successor_id == successor_id,
                TaskDependency.type == dep.type,
            )
        )
    ).scalar_one_or_none()
    if twin is not None:
        raise ConflictError(MessageCode.DEPENDENCY_EXISTS, dependency_id=str(twin))
    try:
        async with session.begin_nested():
            session.add(dep)
            await session.flush()
    except IntegrityError as exc:
        raise DomainError(MessageCode.DOMAIN_ERROR) from exc
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="dependency",
        entity_id=dep.id,
        action=action,
    )
    return dep


async def get_dependency(
    session: AsyncSession, *, org_id: uuid.UUID, dependency_id: uuid.UUID
) -> TaskDependency:
    """The dependency ``dependency_id`` of ``org_id``, or ``NotFoundError``:
    the one answer to "no such dependency" for every door that names one."""
    dep = (
        await session.execute(
            select(TaskDependency).where(
                TaskDependency.id == dependency_id, TaskDependency.org_id == org_id
            )
        )
    ).scalar_one_or_none()
    if dep is None:
        raise NotFoundError(MessageCode.DOMAIN_ERROR)
    return dep


async def remove_dependency(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    dependency_id: uuid.UUID,
) -> None:
    """Remove a dependency, keeping what it takes to put it back. A model is
    refused by the database when it holds back a task that has not started
    (``task_dependencies_release_guard``, migration 0088), before anything
    is taken out."""
    await require_role(session, org_id, actor_id, Role.member)
    dep = (
        await session.execute(
            # Taken out in one statement: of two calls at once one has the
            # row and the other is told there is none. Read first and deleted
            # after, both had it, and the second broke on the kept row's key.
            delete(TaskDependency)
            .where(TaskDependency.id == dependency_id, TaskDependency.org_id == org_id)
            .returning(TaskDependency)
        )
    ).scalar_one_or_none()
    if dep is None:
        raise NotFoundError(MessageCode.DOMAIN_ERROR)
    session.add(
        RemovedDependency(
            id=dep.id,
            org_id=org_id,
            predecessor_id=dep.predecessor_id,
            successor_id=dep.successor_id,
            type=dep.type,
            lag_working_minutes=dep.lag_working_minutes,
            reason=dep.reason,
            set_at=dep.created_at,
        )
    )
    await session.flush()
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="dependency",
        entity_id=dependency_id,
        action="delete",
    )


async def restore_dependency(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    dependency_id: uuid.UUID,
) -> TaskDependency:
    """Put back a dependency that was removed, as it was: the same id, so
    the log still names who set it, the same reason and the same date. It is
    checked as a new one is, since the graph may have changed meanwhile.

    Whoever may set a dependency may put one back, an agent included, also
    one a person ended: it could set the same one anew. The ``restore``
    entry this writes is what every surface names them from (``waits``)."""
    await require_role(session, org_id, actor_id, Role.member)
    removed = (
        await session.execute(
            # Taken out in one statement, so of two calls at once only one
            # has the row to put back.
            delete(RemovedDependency)
            .where(RemovedDependency.id == dependency_id, RemovedDependency.org_id == org_id)
            .returning(RemovedDependency)
        )
    ).scalar_one_or_none()
    if removed is None:
        raise NotFoundError(MessageCode.DEPENDENCY_NOT_REMOVED)
    dep = TaskDependency(
        id=removed.id,
        org_id=org_id,
        predecessor_id=removed.predecessor_id,
        successor_id=removed.successor_id,
        type=removed.type,
        lag_working_minutes=removed.lag_working_minutes,
        reason=removed.reason,
        created_at=removed.set_at,
    )
    return await _insert(session, org_id=org_id, actor_id=actor_id, dep=dep, action="restore")


async def _blocked_ids(session: AsyncSession, node_ids: set[uuid.UUID]) -> set[uuid.UUID]:
    """Derived overlay (FR-3): the tasks among ``node_ids`` that a dependency
    still holds back, by the rule in ``readiness``. Non-persistent."""
    if not node_ids:
        return set()
    rows = (
        (
            await session.execute(
                select(Task.id).where(Task.id.in_(node_ids), readiness.held_back(Task.id))
            )
        )
        .scalars()
        .all()
    )
    return set(rows)


async def blocked_task_ids(
    session: AsyncSession, *, org_id: uuid.UUID, node_ids: set[uuid.UUID]
) -> set[uuid.UUID]:
    """Public view of the derived blocked overlay (consumed by the
    advisory layer, F4b): the tasks a dependency still holds back."""
    return await _blocked_ids(session, node_ids)


async def graph(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    project_tag_id: uuid.UUID | None = None,
) -> dict[str, Any]:
    stmt = select(Task).where(Task.deleted_at.is_(None))
    if project_tag_id is not None:
        stmt = stmt.join(TaskTag, TaskTag.task_id == Task.id).where(
            TaskTag.tag_id == project_tag_id
        )
    tasks = list((await session.execute(stmt)).scalars().unique().all())
    node_ids = {t.id for t in tasks}
    state_ids = {t.state_id for t in tasks}
    state_names: dict[uuid.UUID, str] = {}
    if state_ids:
        for sid, name in (
            await session.execute(
                select(WorkflowState.id, WorkflowState.name).where(WorkflowState.id.in_(state_ids))
            )
        ).all():
            state_names[sid] = name
    blocked = await _blocked_ids(session, node_ids)
    deps = (
        (
            await session.execute(
                select(TaskDependency).order_by(TaskDependency.created_at.desc(), TaskDependency.id)
            )
        )
        .scalars()
        .all()
    )
    edges = [
        {
            "predecessor": str(d.predecessor_id),
            "successor": str(d.successor_id),
            "type": d.type.value,
            "lag_working_minutes": d.lag_working_minutes,
        }
        for d in deps
        if d.predecessor_id in node_ids and d.successor_id in node_ids
    ]
    nodes = [
        {
            "id": str(t.id),
            "title": t.title,
            "state": state_names.get(t.state_id, ""),
            "blocked": t.id in blocked,
        }
        for t in tasks
    ]
    return {"nodes": nodes, "edges": edges}
