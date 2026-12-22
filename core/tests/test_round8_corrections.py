"""The rules the eighth verification of tasks b871a510, f17b0650 and 17559804
added, each with the case that holds it (docs/adr/0102, 0104).

- A task taken out of a checking station by a change of its workflow is a
  send-back, cause ``realigned``, which no checker reports.
- A model does not delete, archive or soft-delete a task in a checking
  station in a round only a person may close; a person does.
- Which assistant is the workspace runtime is fixed at its insert; the
  runtime is never deleted through the service.
- A person's decision names the person writing it, and nobody else.
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from test_escalation import asking  # type: ignore[import-not-found]
from test_task_close_check import (  # type: ignore[import-not-found]
    AGENT,
    PERSON,
    _agent_identity,
    _assistant_session,
    _embedder,
    _Org,
    _org,
)
from test_verify_round6_attacks import _run_moves_into_station  # type: ignore[import-not-found]
from tests_helpers import refusal_params

from mycelium_core.errors import ConflictError, DomainError
from mycelium_core.i18n import MessageCode, render
from mycelium_core.models.ai_assistant import AiAssistant
from mycelium_core.models.identity import Identity
from mycelium_core.models.project_profile import ProjectProfile
from mycelium_core.models.verification import FailureCause, Verification
from mycelium_core.services import ai_assistants as assistants_svc
from mycelium_core.services import decision_requests as requests_svc
from mycelium_core.services import escalations as escalations_svc
from mycelium_core.services import identities as identities_svc
from mycelium_core.services import person_notify
from mycelium_core.services import tasks as tasks_svc
from mycelium_core.services import workflow as wf_svc
from mycelium_core.services.taxonomy import create_project
from mycelium_core.services.verifications import CheckReport

__all__ = ["_embedder"]


async def _plain_project(o: _Org) -> uuid.UUID:
    """A project whose workflow has no checking station."""
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        plain = (
            await wf_svc.create_workflow(
                s,
                org_id=o.org,
                actor_id=o.user,
                name=f"plain-{uuid.uuid4().hex[:8]}",
                states=[
                    wf_svc.StateSpec(name="queued", ord=0, is_initial=True),
                    wf_svc.StateSpec(name="working", ord=1),
                    wf_svc.StateSpec(name="closed", ord=2, is_terminal=True),
                ],
                transitions=[("queued", "working"), ("working", "closed")],
            )
        ).id
        aside = await create_project(s, org_id=o.org, actor_id=o.user, name=uuid.uuid4().hex[:8])
        version = (
            await s.execute(select(ProjectProfile.version).where(ProjectProfile.tag_id == aside.id))
        ).scalar_one()
        await wf_svc.set_project_workflow(
            s,
            org_id=o.org,
            actor_id=o.user,
            project_tag_id=aside.id,
            workflow_id=plain,
            expected_version=version,
        )
    return aside.id


async def _checks(o: _Org, task_id: uuid.UUID) -> list[Verification]:
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        return list(
            (
                await s.execute(
                    select(Verification)
                    .where(Verification.task_id == task_id)
                    .order_by(Verification.recorded_at)
                )
            ).scalars()
        )


# ----- leaving a station by a change of workflow ----------------------------


async def test_leaving_a_station_by_a_change_of_workflow_is_a_send_back(
    _embedder: None,
) -> None:
    """Whoever moves the task to a project whose workflow has no station,
    the work left the station unclosed: one check, outcome ``todo``, cause
    ``realigned``, counted. A move that keeps it in a station, or that
    leaves from a state that is not one, records nothing."""
    o = await _org()
    aside = await _plain_project(o)
    in_station = await o.task()
    author = await o.worker("author")
    await o.move(PERSON, in_station, "working")
    await o.take(AGENT, in_station, author)
    await o.move(AGENT, in_station, "checking", author)
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        await tasks_svc.attach_tag(
            s, org_id=o.org, actor_id=o.user, task_id=in_station, tag_id=aside
        )
    [row] = await _checks(o, in_station)
    assert (row.outcome, row.cause, row.checker_class) == ("todo", "realigned", "person")
    assert row.from_state_id == o.states["checking"]
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        st = await escalations_svc.state_of(s, org_id=o.org, actor_id=o.user, task_id=in_station)
    assert st.failures == 1

    elsewhere = await o.task()
    await o.move(PERSON, elsewhere, "working")
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        await tasks_svc.attach_tag(
            s, org_id=o.org, actor_id=o.user, task_id=elsewhere, tag_id=aside
        )
    assert await _checks(o, elsewhere) == []


async def test_no_checker_reports_the_server_s_cause(_embedder: None) -> None:
    o = await _org()
    task_id = await o.task()
    author, checker = await o.worker("author"), await o.worker("checker")
    await o.move(PERSON, task_id, "working")
    await o.take(AGENT, task_id, author)
    await o.move(AGENT, task_id, "checking", author)
    await o.take(AGENT, task_id, checker)
    for who, worker in ((AGENT, checker), (PERSON, None)):
        with pytest.raises(DomainError) as exc:
            await o.move(
                who, task_id, "working", worker, report=CheckReport(cause=FailureCause.realigned)
            )
        assert exc.value.params == {"reason": "cause_is_the_servers"}


async def test_the_threshold_reached_by_a_change_of_workflow_returns_the_task(
    _embedder: None,
) -> None:
    """The send-back recorded for a change of workflow reaches the threshold
    like any other, and needs no request from the model that moved it:
    nobody checked to write one, so the question is the server's own."""
    o = await _org()
    aside = await _plain_project(o)
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        home = await create_project(s, org_id=o.org, actor_id=o.user, name=uuid.uuid4().hex[:8])
    task_id = await o.task()
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        await tasks_svc.attach_tag(
            s, org_id=o.org, actor_id=o.user, task_id=task_id, tag_id=home.id
        )
        wid = (await wf_svc.effective_workflow_for_task(s, o.org, task_id)).id
        await escalations_svc.set_threshold(
            s, org_id=o.org, actor_id=o.user, workflow_id=wid, failures=1
        )
    await o.move(PERSON, task_id, "working")
    await o.move(PERSON, task_id, "checking")
    bot, _ = await _assistant_session(o, "bot")
    async with o.session(bot, await o.worker("bot", bot)) as s:  # type: ignore[attr-defined]
        await tasks_svc.attach_tag(s, org_id=o.org, actor_id=o.user, task_id=task_id, tag_id=aside)
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        esc = await escalations_svc.open_for(s, task_id=task_id)
        assert esc is not None and esc.reason == "rounds"
        asked = await requests_svc.of_escalation(s, esc.id)
        lang = await person_notify.language_of(s, asked.person_id)
    assert asked.context == render(MessageCode.DECISION_CTX_REALIGNED, lang)


# ----- a model does not hide a round only a person closes ---------------------


async def test_a_model_does_not_purge_a_round_only_a_person_closes(_embedder: None) -> None:
    """The trigger refuses a hard delete as it refuses the soft one and the
    archive (the round-eight attack covers those); the person may do all
    three, and a model may still move the task.

    theory/Escalate.sym, ``MODEL_ARCHIVES_NO_ROUND`` for a purge: observed failing on
    2026-12-08 with trg_tasks_waiting_guard disabled.
    """
    o = await _org()
    task_id = await o.task()
    await _run_moves_into_station(o, task_id, None)
    bot, _ = await _assistant_session(o, "bot")
    with pytest.raises(ConflictError) as exc:
        async with o.session(bot, await o.worker("bot", bot)) as s:  # type: ignore[attr-defined]
            await s.execute(text("DELETE FROM tasks WHERE id = :t"), {"t": task_id})
    assert exc.value.code == MessageCode.TASK_CLOSE_NEEDS_PERSON
    with pytest.raises(ConflictError) as exc:
        async with o.session(bot, await o.worker("bot", bot)) as s:  # type: ignore[attr-defined]
            await s.execute(
                text("UPDATE tasks SET is_archived = true WHERE id = :t"), {"t": task_id}
            )
    assert exc.value.code == MessageCode.TASK_CLOSE_NEEDS_PERSON
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        await tasks_svc.archive_task(
            s,
            org_id=o.org,
            actor_id=o.user,
            task_id=task_id,
            expected_version=await o.version(task_id),
        )
        shown = await escalations_svc.waiting_for_a_person(s, org_id=o.org, actor_id=o.user)
    # Archived, it still waits: the view lists it.
    assert [(t.id, t.is_archived) for t, _, _ in shown] == [(task_id, True)]


async def test_a_round_out_of_the_station_is_still_no_model_s_to_archive(
    _embedder: None,
) -> None:
    """Out of the station the round is still the person's (ninth
    verification of f17b0650): a model's archive is refused. Once a person
    closed the work nothing waits, and a model archives it.

    theory/Escalate.sym, ``MODEL_ARCHIVES_NO_ROUND`` out of a station: observed failing on
    2026-12-08 with trg_tasks_waiting_guard disabled.
    """
    o = await _org()
    task_id = await o.task()
    await _run_moves_into_station(o, task_id, None)
    await o.move(PERSON, task_id, "working")
    bot, _ = await _assistant_session(o, "bot")

    async def archive() -> None:
        async with o.session(bot, await o.worker("bot", bot)) as s:  # type: ignore[attr-defined]
            await tasks_svc.archive_task(
                s,
                org_id=o.org,
                actor_id=o.user,
                task_id=task_id,
                expected_version=await o.version(task_id),
            )

    with pytest.raises(ConflictError) as exc:
        await archive()
    assert exc.value.code == MessageCode.TASK_CLOSE_NEEDS_PERSON
    await o.move(PERSON, task_id, "checking")
    await o.move(PERSON, task_id, "closed")
    # The same write after the refused one returns the new version: before
    # the ninth correction it returned the task's id there (the ORM's
    # synchronisation in concurrency.optimistic_update), and the revision
    # written from it failed.
    before = await o.version(task_id)
    async with o.session(bot, await o.worker("bot", bot)) as s:  # type: ignore[attr-defined]
        after = await tasks_svc.archive_task(
            s, org_id=o.org, actor_id=o.user, task_id=task_id, expected_version=before
        )
    assert after == before + 1


# ----- the workspace runtime -------------------------------------------------


async def _runtime(o: _Org) -> uuid.UUID:
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        ident = await identities_svc.workspace_runtime(s, org_id=o.org, owner_id=o.user)
        found = (
            await s.execute(select(Identity.ai_assistant_id).where(Identity.id == ident))
        ).scalar_one()
    assert found is not None
    return found


async def test_which_assistant_is_the_runtime_is_fixed_at_its_insert(_embedder: None) -> None:
    """From the application's own role: an assistant made the runtime by an
    UPDATE, with or without a token, and the runtime made an ordinary
    assistant (then given a token), are refused alike."""
    o = await _org()
    runtime = await _runtime(o)
    _, plain = await _assistant_session(o, "plain")
    for target, value in ((plain, True), (runtime, False)):
        with pytest.raises(DBAPIError, match="fixed at its insert"):
            async with o.session(PERSON) as s:  # type: ignore[attr-defined]
                await s.execute(
                    text(
                        "UPDATE ai_assistants SET scope = '[]'::jsonb, "
                        "is_workspace_runtime = :v WHERE id = :a"
                    ),
                    {"a": target, "v": value},
                )


async def test_a_runtime_is_inserted_only_for_an_assistant_with_no_token(
    _embedder: None,
) -> None:
    """The insert of a runtime is admitted, from the application's role, for
    an assistant no token names; the token then is refused. A token cannot
    name an assistant before its row exists (the foreign key), so the
    insert's own check is the line kept if that key is ever deferred."""
    import os

    import sqlalchemy as sa

    from mycelium_core.services import agent_tokens as tokens_svc

    o = await _org()
    # Room for a second runtime: the old one goes as a migration would take
    # it, from the owner's connection, which arms no caller; no session of
    # the application deletes it (trigger of migration 0063).
    engine = sa.create_engine(os.environ["MYCELIUM_DATABASE_URL_SYNC"], future=True)
    try:
        with engine.begin() as conn:
            conn.execute(
                sa.text("DELETE FROM ai_assistants WHERE is_workspace_runtime AND org_id = :o"),
                {"o": o.org},
            )
    finally:
        engine.dispose()
    fresh = uuid.uuid4()
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        await s.execute(
            text(
                "INSERT INTO ai_assistants (id, org_id, user_id, label, handle, scope, "
                "is_active, runtime, is_workspace_runtime) VALUES (:a, :o, :u, 'runtime', "
                "'runtime-again', '[]'::jsonb, true, 'internal', true)"
            ),
            {"a": fresh, "o": o.org, "u": o.user},
        )
    with pytest.raises(DBAPIError, match="takes no token"):
        async with o.session(PERSON) as s:  # type: ignore[attr-defined]
            await tokens_svc.mint(s, org_id=o.org, actor_id=o.user, name="rt", assistant_id=fresh)


async def test_the_runtime_is_not_deleted_through_the_service(_embedder: None) -> None:
    o = await _org()
    runtime = await _runtime(o)
    with pytest.raises(DomainError) as exc:
        async with o.session(PERSON) as s:  # type: ignore[attr-defined]
            await assistants_svc.delete_assistant(
                s, org_id=o.org, actor_id=o.user, assistant_id=runtime
            )
    assert exc.value.code == MessageCode.AI_ASSISTANT_WORKSPACE_RUNTIME
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        assert await s.get(AiAssistant, runtime) is not None


# ----- a person's decision names the person writing it -----------------------


async def test_a_person_writes_a_decision_only_in_their_own_name(_embedder: None) -> None:
    """A person's session naming another identity as who decided, an
    assistant's included, is refused: who decided is who writes."""
    o = await _org()
    task_id = await o.task()
    for decider in (await _agent_identity(o), uuid.uuid4()):
        with pytest.raises(DBAPIError, match="written by the person who decides"):
            async with o.session(PERSON) as s:  # type: ignore[attr-defined]
                await s.execute(
                    text(
                        "INSERT INTO person_decisions (id, org_id, decided_by_identity_id, kind, "
                        "reason) VALUES (gen_random_uuid(), :o, :p, 'wontfix', 'drop')"
                    ),
                    {"o": o.org, "p": decider},
                )
    assert task_id is not None


async def test_a_decision_s_tasks_are_added_only_by_its_person(_embedder: None) -> None:
    """In the very transaction that recorded a person's decision, a write
    armed for anyone else (here a person relayed through Telegram, whom the
    server does not take for the person) adds no task to it: the time and
    the workspace matching are not enough, who decided has to be who
    writes."""
    from mycelium_core.models.person_decision import DecisionKind
    from mycelium_core.services import person_decisions as decisions_svc

    o = await _org()
    listed, smuggled = await o.task(), await o.task()
    with pytest.raises(DBAPIError, match="written with it"):
        async with o.session(PERSON) as s:  # type: ignore[attr-defined]
            d = await decisions_svc.decide(
                s,
                org_id=o.org,
                actor_id=o.user,
                kind=DecisionKind.wontfix,
                task_ids=[listed],
                reason="drop it",
            )
            # Armed as ``db.with_actor`` arms it, without its restore, which
            # would run in the transaction the refusal aborted.
            await s.execute(
                text(
                    "SELECT set_config('app.current_actor_kind', 'human_telegram', true),"
                    " set_config('app.current_actor_subject', 'tg-1', true)"
                )
            )
            await s.execute(
                text(
                    "INSERT INTO person_decision_tasks (org_id, decision_id, task_id) "
                    "VALUES (:o, :d, :t)"
                ),
                {"o": o.org, "d": d.row.id, "t": smuggled},
            )


async def test_a_waiting_task_is_still_refused_to_a_model_after_the_view_change(
    _embedder: None,
) -> None:
    """Every escalation stops the models now that none is ``unattributed``:
    a model's archive of a task waiting on any reason is refused."""
    from mycelium_core.models.escalation import EscalationReason

    o = await _org()
    task_id = await o.task()
    checker = await o.worker("checker")
    await o.move(PERSON, task_id, "working")
    await o.take(AGENT, task_id, checker)
    async with o.session(AGENT) as s:  # type: ignore[attr-defined]
        await escalations_svc.escalate(
            s,
            org_id=o.org,
            actor_id=o.user,
            task_id=task_id,
            reason=EscalationReason.scope,
            request=asking("drop half"),
            worker_id=checker,
        )
    with pytest.raises(ConflictError) as exc:
        async with o.session(AGENT) as s:  # type: ignore[attr-defined]
            await tasks_svc.archive_task(
                s,
                org_id=o.org,
                actor_id=o.user,
                task_id=task_id,
                expected_version=await o.version(task_id),
            )
    assert exc.value.code == MessageCode.TASK_ESCALATED


async def test_a_decision_is_dated_by_the_server(_embedder: None) -> None:
    """A person writing a decision by SQL with a date of their own gets the
    transaction's: the date is what ties its tasks to the transaction that
    wrote it, so a decision dated ahead could take tasks later. Since the
    twelfth correction the application may not name the date at all
    (migration 0063 grants the insert of the columns the code writes), and
    the trigger of the row's birth dates it for whoever may: the owner's
    insert below."""
    o = await _org()
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        me = (
            await s.execute(
                select(Identity.id).where(
                    Identity.org_id == o.org, Identity.user_id == o.user, Identity.kind == "user"
                )
            )
        ).scalar_one()
    dated = text(
        "INSERT INTO person_decisions (id, org_id, decided_by_identity_id, kind, "
        "reason, created_at) VALUES (gen_random_uuid(), :o, :p, 'wontfix', 'drop', "
        "now() + interval '1 day') RETURNING created_at, now()"
    )
    with pytest.raises(DBAPIError, match="permission denied"):
        async with o.session(PERSON) as s:  # type: ignore[attr-defined]
            await s.execute(dated, {"o": o.org, "p": me})
    import os

    import sqlalchemy as sa

    engine = sa.create_engine(os.environ["MYCELIUM_DATABASE_URL_SYNC"])
    try:
        with engine.begin() as c:
            # The owner, armed as the person, as the trigger on the decider asks.
            c.execute(
                text(
                    "SELECT set_config('app.current_actor_kind', 'human_api', true),"
                    " set_config('app.current_actor_subject', '', true),"
                    " set_config('app.current_user', :u, true),"
                    " set_config('app.current_org', :o, true)"
                ),
                {"u": str(o.user), "o": str(o.org)},
            )
            when, now = c.execute(dated, {"o": o.org, "p": me}).one()
    finally:
        engine.dispose()
    assert when == now


async def test_a_decision_whose_person_is_gone_closes_nothing(_embedder: None) -> None:
    """Deleting a user deletes their identity, and the decision keeps no
    decider (ON DELETE SET NULL): nothing then says a person decided, so a
    model cannot close a task citing it."""
    import os

    import sqlalchemy as sa
    from test_task_close_check import (  # type: ignore[import-not-found]
        _close,
        _decide,
        _in_station_checked_by,
    )

    o = await _org()
    task_id = await o.task()
    decided = await _decide(o, PERSON, [task_id])
    # What the foreign key does when the identity goes, done by the owner:
    # the application may not update a decision.
    engine = sa.create_engine(os.environ["MYCELIUM_DATABASE_URL_SYNC"], future=True)
    try:
        with engine.begin() as conn:
            conn.execute(
                sa.text("UPDATE person_decisions SET decided_by_identity_id = NULL WHERE id = :d"),
                {"d": decided},
            )
    finally:
        engine.dispose()
    checker = await _in_station_checked_by(o, task_id)
    with pytest.raises(DomainError) as exc:
        await _close(o, task_id, "wontfix", checker, decision_id=decided)
    assert refusal_params(exc.value.params) == {"reason": "decision_not_a_persons"}


async def test_the_view_lists_escalated_tasks_and_no_deleted_one(_embedder: None) -> None:
    """The list of what waits for the person holds a task with an escalation
    open, with its reasons, as much as a round that is the person's; a task
    the person deleted is not on it, whatever was open on it."""
    from mycelium_core.models.escalation import EscalationReason

    o = await _org()
    task_id = await o.task()
    worker = await o.worker("w")
    await o.move(PERSON, task_id, "working")
    await o.take(AGENT, task_id, worker)
    async with o.session(AGENT) as s:  # type: ignore[attr-defined]
        await escalations_svc.escalate(
            s,
            org_id=o.org,
            actor_id=o.user,
            task_id=task_id,
            reason=EscalationReason.scope,
            request=asking("drop half"),
            worker_id=worker,
        )

    async def listed() -> list[tuple[uuid.UUID, list[str], bool]]:
        async with o.session(PERSON) as s:  # type: ignore[attr-defined]
            rows = await escalations_svc.waiting_for_a_person(s, org_id=o.org, actor_id=o.user)
        return [(t.id, r, p) for t, r, p in rows if t.id == task_id]

    assert await listed() == [(task_id, ["scope"], False)]
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        await tasks_svc.soft_delete_task(
            s,
            org_id=o.org,
            actor_id=o.user,
            task_id=task_id,
            expected_version=await o.version(task_id),
        )
    assert await listed() == []
