"""An agent accepts a suggestion only on a decision a person took (task f49138f7).

The plain accept stays out of an assistant credential's reach: agents
propose, people dispose. ``accept_suggestion_on_decision`` is how an agent
carries out a decision already taken, and everything here is about the
one property that makes it more than a formality: the server, not the
agent, establishes that a person decided. Each refusal below is a way an
agent could otherwise have approved itself.

Sessions are opened with the actor kind the transports publish: a person's
own bearer over REST is ``human_api`` with no subject, an agent token over
MCP is ``mcp_token`` with the token id as subject.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession
from tests_helpers import open_agent_worker

from mycelium_core.db import admin_session, tenant_session
from mycelium_core.errors import ConflictError, DomainError, ForbiddenError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.activity_log import ActivityLog
from mycelium_core.models.ai_assistant import AiAssistant
from mycelium_core.models.annotation import Annotation
from mycelium_core.models.note import NoteKind
from mycelium_core.models.task import Task
from mycelium_core.services import annotations as anno
from mycelium_core.services import identities
from mycelium_core.services import note_parts as np
from mycelium_core.services import notes as nt
from mycelium_core.services import tasks as tasks_svc
from mycelium_core.services.auth import signup


class _World:
    def __init__(self, org: uuid.UUID, user: uuid.UUID, agent: uuid.UUID) -> None:
        self.org, self.user, self.agent = org, user, agent
        self.token = uuid.uuid4()
        self.worker: uuid.UUID | None = None

    def person(self) -> AbstractAsyncContextManager[AsyncSession]:
        return tenant_session(str(self.org), str(self.user), actor_kind="human_api")

    @asynccontextmanager
    async def through_agent(self) -> AsyncIterator[AsyncSession]:
        """As the agent's token, writing as a worker it opened, as a model
        with a credential of its own must (docs/adr/0115)."""
        if self.worker is None:
            self.worker = await open_agent_worker(self.org, self.user, self.token)
        async with tenant_session(
            str(self.org),
            str(self.user),
            actor_kind="mcp_token",
            actor_subject_id=str(self.token),
            worker_id=self.worker,
        ) as s:
            yield s


async def _world() -> _World:
    async with admin_session() as s:
        r = await signup(
            s,
            email=f"{uuid.uuid4().hex[:10]}@example.test",
            password="pw-strong-123",
            org_name="DECIDE",
        )
    async with tenant_session(str(r.org_id), str(r.user_id)) as s:
        a = AiAssistant(
            org_id=r.org_id,
            user_id=r.user_id,
            label="Claude",
            handle=f"claude-{uuid.uuid4().hex[:8]}",
            scope=["comments:write", "tasks:write", "notes:write"],
            is_active=True,
        )
        s.add(a)
        await s.flush()
        ident = await identities.ensure_for_ai_assistant(s, org_id=r.org_id, assistant_id=a.id)
    return _World(r.org_id, r.user_id, ident.id)


async def _task_with_suggestion(w: _World) -> tuple[uuid.UUID, Annotation]:
    async with w.person() as s:
        t = await tasks_svc.create_task(
            s, org_id=w.org, actor_id=w.user, title="t", description="ship on friday"
        )
    async with w.through_agent() as s:
        sug = await anno.propose_suggestion(
            s,
            org_id=w.org,
            actor_id=w.user,
            doc_kind="task_description",
            doc_id=t.id,
            original_text="friday",
            proposed_text="monday",
            author_identity_id=w.agent,
        )
    return t.id, sug


async def _comment(
    w: _World,
    doc_id: uuid.UUID,
    body: str,
    *,
    by_agent: bool = False,
    author: uuid.UUID | None = None,
    doc_kind: str = "task_description",
) -> Annotation:
    async with w.through_agent() if by_agent else w.person() as s:
        return await anno.create_comment(
            s,
            org_id=w.org,
            actor_id=w.user,
            doc_kind=doc_kind,
            doc_id=doc_id,
            body=body,
            author_identity_id=author,
        )


async def _execute(w: _World, sug: Annotation, decision: uuid.UUID) -> int:
    async with w.through_agent() as s:
        return await anno.accept_suggestion_on_decision(
            s,
            org_id=w.org,
            actor_id=w.user,
            annotation_id=sug.id,
            expected_version=sug.version,
            decision_comment_id=decision,
            executed_by_identity_id=w.agent,
            granted_scopes=["comments:write", "tasks:write"],
        )


async def _refused(w: _World, sug: Annotation, decision: uuid.UUID) -> str:
    with pytest.raises(DomainError) as e:
        await _execute(w, sug, decision)
    assert e.value.code == MessageCode.SUGGESTION_DECISION_INVALID
    reason = e.value.params["reason"]
    assert isinstance(reason, str)
    return reason


async def _description(w: _World, task_id: uuid.UUID) -> str:
    async with w.person() as s:
        t = (await s.execute(select(Task).where(Task.id == task_id))).scalar_one()
        return t.description or ""


async def test_a_persons_decision_is_carried_out_and_both_roles_are_recorded() -> None:
    w = await _world()
    task_id, sug = await _task_with_suggestion(w)
    dec = await _comment(w, task_id, f"looks right\naccept {sug.id.hex[:8]}")

    await _execute(w, sug, dec.id)

    assert await _description(w, task_id) == "ship on monday"
    async with w.person() as s:
        row = (await s.execute(select(Annotation).where(Annotation.id == sug.id))).scalar_one()
        audit = (
            await s.execute(
                select(ActivityLog).where(
                    ActivityLog.entity_id == sug.id, ActivityLog.action == "accept"
                )
            )
        ).scalar_one()
    assert row.status == "accepted"
    assert row.resolved_by_identity_id == w.agent
    assert row.decided_by_identity_id == dec.author_identity_id
    assert row.decided_by_identity_id != w.agent
    assert row.decision_comment_id == dec.id
    assert audit.diff is not None
    assert audit.diff["decision_comment_id"] == str(dec.id)
    assert audit.diff["executed_by_identity_id"] == str(w.agent)


async def test_the_comment_a_suggestion_was_accepted_on_becomes_a_record() -> None:
    """The accept marks the comment it was carried out on, and from then on
    its author may not rewrite or delete it (task 8a7df3a9); a comment no
    decision cites stays the author's to change."""
    w = await _world()
    task_id, sug = await _task_with_suggestion(w)
    dec = await _comment(w, task_id, f"accept {sug.id}")
    other = await _comment(w, task_id, "a remark nobody decided on")

    await _execute(w, sug, dec.id)

    async with w.person() as s:
        row = await anno.get_annotation(s, org_id=w.org, annotation_id=dec.id)
        assert anno.is_decision_record(row)
        with pytest.raises(ForbiddenError) as edited:
            await anno.edit(
                s,
                org_id=w.org,
                actor_id=w.user,
                annotation_id=dec.id,
                body="reject it",
                expected_version=row.version,
            )
    assert edited.value.code == MessageCode.ANNOTATION_DECISION_RECORD
    async with w.person() as s:
        row = await anno.get_annotation(s, org_id=w.org, annotation_id=dec.id)
        with pytest.raises(ForbiddenError) as deleted:
            await anno.soft_delete(
                s,
                org_id=w.org,
                actor_id=w.user,
                annotation_id=dec.id,
                expected_version=row.version,
            )
    assert deleted.value.code == MessageCode.ANNOTATION_DECISION_RECORD
    async with w.person() as s:
        await anno.edit(
            s,
            org_id=w.org,
            actor_id=w.user,
            annotation_id=other.id,
            body="a remark, reworded",
            expected_version=other.version,
        )


_WAIT_LIMIT = 15.0


async def _wait_blocked_by(pid: int, stopped: asyncio.Event) -> None:
    """Hold the first transaction open until PostgreSQL reports the second
    waiting behind its backend pid (or the second exits early), instead of
    sleeping a fixed duration."""
    end = asyncio.get_running_loop().time() + _WAIT_LIMIT
    while asyncio.get_running_loop().time() < end:
        if stopped.is_set():
            return
        async with admin_session() as probe:
            n = (
                await probe.execute(
                    text(
                        "SELECT count(*) FROM pg_stat_activity "
                        "WHERE :pid = ANY(pg_blocking_pids(pid))"
                    ),
                    {"pid": pid},
                )
            ).scalar_one()
        if int(n) > 0:
            return
        await asyncio.sleep(0.02)
    raise TimeoutError(f"no transaction blocked on backend pid {pid} within {_WAIT_LIMIT}s")


async def _record(w: _World, comment_id: uuid.UUID) -> tuple[str, bool]:
    async with w.person() as s:
        row = await anno.get_annotation(s, org_id=w.org, annotation_id=comment_id)
        return row.body, anno.is_decision_record(row)


async def test_an_edit_read_before_the_decision_was_recorded_does_not_apply() -> None:
    """The person's edit reads the comment while the agent's acceptance on it
    is still uncommitted: the edit sees no mark, passes the guard and waits
    on the row. When the acceptance commits, the edit must not apply, or the
    record would say the opposite of what was carried out.

    Observed failing at 492361c2 (verification comment e66501fc on task
    8a7df3a9): the edit applied, and the marked record read
    ``actually do NOT accept``. ``record_decision`` set the mark without
    moving ``version``, so the edit's version still matched."""
    w = await _world()
    task_id, sug = await _task_with_suggestion(w)
    dec = await _comment(w, task_id, f"accept {sug.id}")
    recorded = asyncio.Event()
    edit_done = asyncio.Event()

    async def carry_out() -> None:
        async with w.through_agent() as s:
            await anno.accept_suggestion_on_decision(
                s,
                org_id=w.org,
                actor_id=w.user,
                annotation_id=sug.id,
                expected_version=sug.version,
                decision_comment_id=dec.id,
                executed_by_identity_id=w.agent,
                granted_scopes=["comments:write", "tasks:write"],
            )
            pid = int((await s.execute(text("SELECT pg_backend_pid()"))).scalar_one())
            recorded.set()
            await _wait_blocked_by(pid, edit_done)

    async def edit() -> None:
        await recorded.wait()
        try:
            async with w.person() as s:
                await anno.edit(
                    s,
                    org_id=w.org,
                    actor_id=w.user,
                    annotation_id=dec.id,
                    body="actually do NOT accept",
                    expected_version=dec.version,
                )
        finally:
            edit_done.set()

    carried, edited = await asyncio.gather(carry_out(), edit(), return_exceptions=True)
    assert carried is None, carried
    assert isinstance(edited, ConflictError), edited
    assert await _record(w, dec.id) == (f"accept {sug.id}", True)
    assert await _description(w, task_id) == "ship on monday"


async def test_a_decision_whose_comment_changed_after_its_check_is_not_carried_out() -> None:
    """The reverse order: the person's edit is uncommitted when the agent
    checks the decision, so the check reads the text before the edit; the
    edit then commits before the decision is recorded. The acceptance must
    fail and change nothing, or the decision would be carried out on a text
    the record no longer holds.

    Observed failing at 492361c2, before ``record_decision`` marked through
    the version the decision was checked on: the acceptance went through and
    the record held the edited text."""
    w = await _world()
    task_id, sug = await _task_with_suggestion(w)
    dec = await _comment(w, task_id, f"accept {sug.id}")
    edited = asyncio.Event()
    carry_done = asyncio.Event()
    changed = f"accept {sug.id}\nbut only after the review"

    async def edit() -> None:
        async with w.person() as s:
            await anno.edit(
                s,
                org_id=w.org,
                actor_id=w.user,
                annotation_id=dec.id,
                body=changed,
                expected_version=dec.version,
            )
            pid = int((await s.execute(text("SELECT pg_backend_pid()"))).scalar_one())
            edited.set()
            await _wait_blocked_by(pid, carry_done)

    async def carry_out() -> None:
        await edited.wait()
        try:
            await _execute(w, sug, dec.id)
        finally:
            carry_done.set()

    done_edit, carried = await asyncio.gather(edit(), carry_out(), return_exceptions=True)
    assert done_edit is None, done_edit
    assert isinstance(carried, ConflictError), carried
    assert await _record(w, dec.id) == (changed, False)
    assert await _description(w, task_id) == "ship on friday"
    async with w.person() as s:
        row = await anno.get_annotation(s, org_id=w.org, annotation_id=sug.id)
    assert row.status == "open"


async def test_an_agents_own_comment_is_not_a_decision() -> None:
    w = await _world()
    task_id, sug = await _task_with_suggestion(w)
    dec = await _comment(w, task_id, f"accept {sug.id}", by_agent=True, author=w.agent)
    assert await _refused(w, sug, dec.id) == "author_not_a_person"
    assert await _description(w, task_id) == "ship on friday"


async def test_a_comment_signed_as_the_person_but_written_through_an_agent_is_refused() -> None:
    """The forge the author column alone would let through: an agent token
    with no assistant bound writes as the person's own identity."""
    w = await _world()
    task_id, sug = await _task_with_suggestion(w)
    dec = await _comment(w, task_id, f"accept {sug.id}", by_agent=True)
    assert await _refused(w, sug, dec.id) == "written_through_an_agent"


async def test_a_persons_comment_rewritten_by_an_agent_is_refused() -> None:
    """An agent on an owner's token passes the admin override on edit, so
    it can turn the owner's comment into an accept. Every write counts."""
    w = await _world()
    task_id, sug = await _task_with_suggestion(w)
    dec = await _comment(w, task_id, "let me think about it")
    async with w.through_agent() as s:
        await anno.edit(
            s,
            org_id=w.org,
            actor_id=w.user,
            annotation_id=dec.id,
            body=f"accept {sug.id}",
            expected_version=dec.version,
            actor_identity_id=w.agent,
        )
    assert await _refused(w, sug, dec.id) == "written_through_an_agent"


async def test_the_decision_must_name_the_suggestion_on_an_accept_line() -> None:
    w = await _world()
    task_id, sug = await _task_with_suggestion(w)
    for body in (
        "yes, go ahead",
        f"do not accept {sug.id.hex[:8]}",
        f"accept {sug.id.hex[:7]}",
        f"accept {uuid.uuid4().hex[:8]}",
    ):
        dec = await _comment(w, task_id, body)
        assert await _refused(w, sug, dec.id) == "suggestion_not_named", body


async def test_a_decision_cannot_predate_what_it_decides() -> None:
    w = await _world()
    async with w.person() as s:
        t = await tasks_svc.create_task(
            s, org_id=w.org, actor_id=w.user, title="t", description="ship on friday"
        )
    early = await _comment(w, t.id, "accept everything")
    async with w.through_agent() as s:
        sug = await anno.propose_suggestion(
            s,
            org_id=w.org,
            actor_id=w.user,
            doc_kind="task_description",
            doc_id=t.id,
            original_text="friday",
            proposed_text="monday",
            author_identity_id=w.agent,
        )
    # Even an edit that adds the id later does not move its creation.
    async with w.person() as s:
        await anno.edit(
            s,
            org_id=w.org,
            actor_id=w.user,
            annotation_id=early.id,
            body=f"accept {sug.id}",
            expected_version=early.version,
        )
    assert await _refused(w, sug, early.id) == "before_suggestion"


async def test_a_decision_on_another_document_is_refused() -> None:
    w = await _world()
    _task_id, sug = await _task_with_suggestion(w)
    async with w.person() as s:
        other = await tasks_svc.create_task(s, org_id=w.org, actor_id=w.user, title="other")
    dec = await _comment(w, other.id, f"accept {sug.id}")
    assert await _refused(w, sug, dec.id) == "other_document"


async def test_a_prefix_that_names_two_suggestions_is_refused() -> None:
    w = await _world()
    task_id, sug = await _task_with_suggestion(w)
    twin = uuid.UUID(sug.id.hex[:8] + uuid.uuid4().hex[8:])
    async with w.person() as s:
        s.add(
            Annotation(
                id=twin,
                org_id=w.org,
                doc_kind="task_description",
                task_id=task_id,
                kind="suggestion",
                body="",
                original_text="ship",
                proposed_text="send",
                author_identity_id=w.agent,
            )
        )
    dec = await _comment(w, task_id, f"accept {sug.id.hex[:8]}")
    assert await _refused(w, sug, dec.id) == "ambiguous_id"


async def test_one_comment_decides_several_suggestions_across_a_notes_parts() -> None:
    w = await _world()
    async with w.person() as s:
        note = await nt.create_note(
            s, org_id=w.org, actor_id=w.user, kind=NoteKind.text, text="alpha one"
        )
        second = await np.create_part(
            s, org_id=w.org, actor_id=w.user, note_id=note.id, body="beta two"
        )
        parts = await np.list_parts(s, org_id=w.org, note_id=note.id)
    first_id = next(p.id for p in parts if p.id != second.id)
    sugs = []
    async with w.through_agent() as s:
        for part_id, old, new in ((first_id, "one", "1"), (second.id, "two", "2")):
            sugs.append(
                await anno.propose_suggestion(
                    s,
                    org_id=w.org,
                    actor_id=w.user,
                    doc_kind="note_part",
                    doc_id=part_id,
                    original_text=old,
                    proposed_text=new,
                    author_identity_id=w.agent,
                )
            )
    dec = await _comment(
        w,
        first_id,
        f"accept {sugs[0].id.hex[:8]} {sugs[1].id}",
        doc_kind="note_part",
    )
    for sug in sugs:
        async with w.through_agent() as s:
            await anno.accept_suggestion_on_decision(
                s,
                org_id=w.org,
                actor_id=w.user,
                annotation_id=sug.id,
                expected_version=sug.version,
                decision_comment_id=dec.id,
                executed_by_identity_id=w.agent,
                granted_scopes=None,
            )
    async with w.person() as s:
        bodies = {p.id: p.body for p in await np.list_parts(s, org_id=w.org, note_id=note.id)}
    assert bodies == {first_id: "alpha 1", second.id: "beta 2"}


async def test_a_decided_suggestion_still_needs_write_on_the_document() -> None:
    w = await _world()
    task_id, sug = await _task_with_suggestion(w)
    dec = await _comment(w, task_id, f"accept {sug.id}")
    with pytest.raises(Exception) as e:
        async with w.through_agent() as s:
            await anno.accept_suggestion_on_decision(
                s,
                org_id=w.org,
                actor_id=w.user,
                annotation_id=sug.id,
                expected_version=sug.version,
                decision_comment_id=dec.id,
                executed_by_identity_id=w.agent,
                granted_scopes=["comments:write"],
            )
    assert getattr(e.value, "code", None) == MessageCode.AGENT_SCOPE_DENIED
    assert await _description(w, task_id) == "ship on friday"


async def test_the_agent_reaches_this_tool_and_still_not_the_plain_accept() -> None:
    from mycelium_mcp.server import _PRINCIPAL_SCOPE, _scope_permits, mcp

    tok = _PRINCIPAL_SCOPE.set(["comments:write", "notes:write"])
    try:
        assert _scope_permits("accept_suggestion_on_decision")
    finally:
        _PRINCIPAL_SCOPE.reset(tok)
    # The plain accept is a person's: listed as a proposal, which these keys
    # do not reach (task 6568cd4d).
    listed = {t.name for t in await mcp.list_tools()}
    tok = _PRINCIPAL_SCOPE.set(["comments:write", "notes:write"])
    try:
        for name in ("accept_suggestion", "reject_suggestion"):
            assert name in listed and not _scope_permits(name), name
    finally:
        _PRINCIPAL_SCOPE.reset(tok)


# ── the suggestion is its own decision (ADR-0066 amendment, 2026-11-26) ────
#
# Observed on the service of 396d63e4 (2026-11-26): all four tests below
# failed, each refused as ``not_a_comment`` (no comment cited), so a person who
# wrote a suggestion had to approve it again in a second comment, and the
# refusals of the other three named the missing comment rather than the
# clause the suggestion itself fails.


async def _suggestion(
    w: _World, *, through_agent: bool, author: uuid.UUID | None = None
) -> tuple[uuid.UUID, Annotation]:
    async with w.person() as s:
        t = await tasks_svc.create_task(
            s, org_id=w.org, actor_id=w.user, title="t", description="ship on friday"
        )
    async with w.through_agent() if through_agent else w.person() as s:
        sug = await anno.propose_suggestion(
            s,
            org_id=w.org,
            actor_id=w.user,
            doc_kind="task_description",
            doc_id=t.id,
            original_text="friday",
            proposed_text="monday",
            author_identity_id=author,
        )
    return t.id, sug


async def _carry_out(w: _World, sug: Annotation) -> int:
    async with w.through_agent() as s:
        return await anno.accept_suggestion_on_decision(
            s,
            org_id=w.org,
            actor_id=w.user,
            annotation_id=sug.id,
            expected_version=sug.version,
            decision_comment_id=None,
            executed_by_identity_id=w.agent,
            granted_scopes=["comments:write", "tasks:write"],
        )


async def _carry_out_refused(w: _World, sug: Annotation) -> str:
    with pytest.raises(DomainError) as e:
        await _carry_out(w, sug)
    assert e.value.code == MessageCode.SUGGESTION_DECISION_INVALID
    reason = e.value.params["reason"]
    assert isinstance(reason, str)
    return reason


async def test_a_suggestion_a_person_wrote_is_accepted_without_a_comment() -> None:
    w = await _world()
    task_id, sug = await _suggestion(w, through_agent=False)

    await _carry_out(w, sug)

    assert await _description(w, task_id) == "ship on monday"
    async with w.person() as s:
        row = (await s.execute(select(Annotation).where(Annotation.id == sug.id))).scalar_one()
        audit = (
            await s.execute(
                select(ActivityLog).where(
                    ActivityLog.entity_id == sug.id, ActivityLog.action == "accept"
                )
            )
        ).scalar_one()
    assert row.status == "accepted"
    assert row.resolved_by_identity_id == w.agent
    assert row.decided_by_identity_id == sug.author_identity_id != w.agent
    assert row.decision_comment_id is None
    assert audit.diff is not None
    assert audit.diff["decided_in"] == "suggestion"
    assert audit.diff["decision_comment_id"] is None


async def test_a_suggestion_an_assistant_wrote_still_needs_a_persons_comment() -> None:
    w = await _world()
    task_id, sug = await _suggestion(w, through_agent=True, author=w.agent)
    assert await _carry_out_refused(w, sug) == "author_not_a_person"
    assert await _description(w, task_id) == "ship on friday"


async def test_a_suggestion_signed_as_the_person_but_written_with_an_agent_token_is_refused() -> (
    None
):
    """Clause 2 applied to the suggestion: an agent token with no assistant
    bound writes as the person's own identity, and the log says who wrote."""
    w = await _world()
    task_id, sug = await _suggestion(w, through_agent=True)
    assert await _carry_out_refused(w, sug) == "written_through_an_agent"
    assert await _description(w, task_id) == "ship on friday"


async def test_a_persons_suggestion_edited_by_an_agent_is_refused() -> None:
    w = await _world()
    task_id, sug = await _suggestion(w, through_agent=False)
    async with w.through_agent() as s:
        v = await anno.edit(
            s,
            org_id=w.org,
            actor_id=w.user,
            annotation_id=sug.id,
            body="the agent's rationale",
            expected_version=sug.version,
        )
    async with w.person() as s:
        sug = (await s.execute(select(Annotation).where(Annotation.id == sug.id))).scalar_one()
    assert sug.version == v
    assert await _carry_out_refused(w, sug) == "written_through_an_agent"
    assert await _description(w, task_id) == "ship on friday"
