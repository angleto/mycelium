"""A person assigned through an email's task who then leaves the workspace
(task 638b8b73, third check)."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import delete, select
from test_email_derivation_once import (  # type: ignore[import-not-found]
    _message,
    _workspace,
)

from mycelium_core.db import tenant_session
from mycelium_core.errors import DomainError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.membership import Membership, Role
from mycelium_core.models.task_collaborator import TaskCollaborator
from mycelium_core.services import email as svc
from mycelium_core.services import tasks as tasks_svc


async def test_a_former_member_already_assigned() -> None:
    org, user = await _workspace()
    _other_org, other = await _workspace()
    async with tenant_session(str(org), str(user)) as s:
        s.add(Membership(org_id=org, user_id=other, role=Role.member))
    mid = await _message(org, user, f"Former {uuid.uuid4().hex[:6]}")
    async with tenant_session(str(org), str(user)) as s:
        task = await svc.email_to_task(
            s, org_id=org, actor_id=user, message_id=mid, assignee_ids=[other]
        )
    async with tenant_session(str(org), str(user)) as s:
        await s.execute(
            delete(Membership).where(Membership.org_id == org, Membership.user_id == other)
        )
    # A repeat that asks nothing more is answered.
    async with tenant_session(str(org), str(user)) as s:
        assert await svc.email_to_task(s, org_id=org, actor_id=user, message_id=mid) == task
    # Naming the former member again is refused by name, on the email and on the task.
    for call in ("email", "assign"):
        with pytest.raises(DomainError) as refused:
            async with tenant_session(str(org), str(user)) as s:
                if call == "email":
                    await svc.email_to_task(
                        s, org_id=org, actor_id=user, message_id=mid, assignee_ids=[other]
                    )
                else:
                    await tasks_svc.assign(
                        s, org_id=org, actor_id=user, task_id=task, user_id=other
                    )
        assert refused.value.code is MessageCode.TASK_ASSIGNEE_NOT_MEMBER
    async with tenant_session(str(org), str(user)) as s:
        left = (
            (
                await s.execute(
                    select(TaskCollaborator.user_id).where(TaskCollaborator.task_id == task)
                )
            )
            .scalars()
            .all()
        )
    assert list(left) == [other]  # the earlier assignment is not touched
