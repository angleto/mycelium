"""Eighth adversarial verification of tasks b871a510, f17b0650 and 17559804.

Written by a verifier that is not an author of the change and did not run the
seven earlier verifications. Each test states what the task, or the seventh
correction, requires, and fails when the delivery does not hold it. A test
that passes is an attack that found nothing.
"""

from __future__ import annotations

import asyncio
import uuid

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from test_task_close_check import (  # type: ignore[import-not-found]
    AGENT,
    PERSON,
    _assistant_session,
    _embedder,
    _org,
    _words_decide_nothing,
)
from test_verify_round6_attacks import _run_moves_into_station  # type: ignore[import-not-found]

from mycelium_core.errors import ConflictError, DomainError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.escalation import EscalationReason, TaskEscalation
from mycelium_core.models.project_profile import ProjectProfile
from mycelium_core.services import escalations as escalations_svc
from mycelium_core.services import task_leases as leases_svc
from mycelium_core.services import tasks as tasks_svc
from mycelium_core.services import workflow as wf_svc
from mycelium_core.services.taxonomy import create_project

__all__ = ["_embedder"]


# ----- footnotes: the web shows a footnote, the server reads own words -------


@pytest.mark.parametrize(
    "body",
    [
        # A footnote definition on the continuation of an ordered list item
        # whose content starts at column 4 ("10. "): indented four spaces.
        "10. we keep it[^n]\n\n    [^n]: drop it @{code}\n",
        # The same under a nested bullet item (content at column 4).
        "- a\n  - we keep it[^n]\n\n    [^n]: drop it @{code}\n",
    ],
    ids=["ordered-item-10", "nested-bullet"],
)
async def test_a_footnote_inside_a_list_item_is_never_the_persons_decision(
    _embedder: None, body: str
) -> None:
    """The seventh correction: "every footnote definition is left out of the
    decision check, quoted or not". Measured on d09b5985: remark-gfm renders
    both bodies with ``drop it @code`` in the Footnotes section, and the
    server's reading of the comment kept the ``@``. Rewritten for the
    decision as an act (eighth correction, comment 30edb764): no text is
    read; a comment with this body, or a person's decision about another
    task with it as its reason, closes nothing, and no model decides."""
    o = await _org()
    await _words_decide_nothing(o, body)


# ----- one escalation per reason under concurrency ---------------------------


async def test_two_raises_of_one_reason_at_once_do_not_fail(_embedder: None) -> None:
    """The partial unique index holds one open escalation per (task, reason).
    Two writers that both find the budget spent (the sweep ending one
    possession while a release ends another, both calling ``after_spend``)
    each read "none open" and insert: the second must get the open one back,
    not a unique violation that rolls back its transaction (a 500 on a
    request, the whole batch on the sweep)."""
    o = await _org()
    task_id = await o.task()
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        await escalations_svc.set_budget(
            s, org_id=o.org, actor_id=o.user, task_id=task_id, tokens=10, credits=None, seconds=None
        )
        # Nothing is spent yet, so set_budget opened nothing. A budget of 0
        # tokens is reached by the 0 spent: both writers find it spent.
        await s.execute(
            text("UPDATE tasks SET budget_tokens = 0 WHERE id = :t"), {"t": str(task_id)}
        )
    first_inserted = asyncio.Event()
    release_first = asyncio.Event()
    errors: list[BaseException] = []

    async def first() -> None:
        async with o.session(PERSON) as s:  # type: ignore[attr-defined]
            await escalations_svc.after_spend(
                s, org_id=o.org, actor_id=o.user, task_id=task_id, worker_id=None
            )
            first_inserted.set()
            await release_first.wait()

    async def second() -> None:
        await first_inserted.wait()
        try:
            async with o.session(PERSON) as s:  # type: ignore[attr-defined]
                await escalations_svc.after_spend(
                    s, org_id=o.org, actor_id=o.user, task_id=task_id, worker_id=None
                )
        except BaseException as exc:  # what the second writer gets
            errors.append(exc)

    async def let_go() -> None:
        await first_inserted.wait()
        await asyncio.sleep(0.5)  # the second writer is now blocked on the index
        release_first.set()

    await asyncio.gather(first(), second(), let_go())
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        open_budget = (
            (
                await s.execute(
                    select(TaskEscalation).where(
                        TaskEscalation.task_id == task_id,
                        TaskEscalation.reason == EscalationReason.budget.value,
                        TaskEscalation.resolved_at.is_(None),
                    )
                )
            )
            .scalars()
            .all()
        )
    assert len(open_budget) == 1
    assert not errors, f"the second writer failed: {errors[0]!r}"
    assert not any(isinstance(e, IntegrityError) for e in errors)


# ----- the send-back that is not counted: a model's rehome out of the station --


async def test_an_agent_loop_through_another_project_still_comes_back_to_the_person(
    _embedder: None,
) -> None:
    """Criterion (a) of f17b0650: three rounds verify->todo bring the task back
    to the person, and "no task goes past the threshold staying in an agent
    loop". A checker that finds the work wrong may, instead of sending it
    back (counted), move the task to a project whose workflow has no checking
    station: ``realign_state`` puts it in the initial state, out of the
    station, and nothing is counted. The author moves it back and hands it in
    again. Four such rounds, with the default threshold of 3, and no person
    has been asked anything."""
    o = await _org()
    task_id = await o.task()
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
        home = await create_project(s, org_id=o.org, actor_id=o.user, name=uuid.uuid4().hex[:8])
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
        await tasks_svc.attach_tag(
            s, org_id=o.org, actor_id=o.user, task_id=task_id, tag_id=home.id
        )
    author = await o.worker("author")
    checker_session, _ = await _assistant_session(o, "checker")
    # The checker has a session of its own; a change of project takes no
    # worker, so it is not passed below.
    await o.worker("checker", checker_session)

    refused = False
    for _ in range(4):
        # The author does the work and hands it into the station.
        await o.take(AGENT, task_id, author)
        await o.move(AGENT, task_id, "working", author)
        await o.take(AGENT, task_id, author)
        await o.move(AGENT, task_id, "checking", author)
        # The checker finds it wrong and moves it aside, not back.
        try:
            async with o.session(checker_session) as s:  # type: ignore[attr-defined]
                await tasks_svc.attach_tag(
                    s, org_id=o.org, actor_id=o.user, task_id=task_id, tag_id=aside.id
                )
        except (ConflictError, DomainError):
            refused = True
            break
        # The author brings it home (initial state of the default workflow).
        # Adapted in the eighth correction: once the task waits for the
        # person, no model moves it, so the loop ends here too.
        try:
            async with o.session(AGENT) as s:  # type: ignore[attr-defined]
                await tasks_svc.attach_tag(
                    s, org_id=o.org, actor_id=o.user, task_id=task_id, tag_id=home.id
                )
        except ConflictError as exc:
            assert exc.code == MessageCode.TASK_ESCALATED
            break
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        state = await escalations_svc.state_of(s, org_id=o.org, actor_id=o.user, task_id=task_id)
    waiting = any(e.resolved_at is None for e in state.escalations)
    assert refused or waiting, (
        f"four rounds out of the station by a model, none counted "
        f"(failures={state.failures} of {state.threshold}), and the person was asked nothing"
    )


# ----- a model hides the round only a person closes --------------------------


@pytest.mark.parametrize("how", ["archive", "delete"])
async def test_a_model_does_not_hide_a_round_only_a_person_closes(
    _embedder: None, how: str
) -> None:
    """``unattributed`` is open while the task sits in the station in a round
    only a person may close, and "ends with the round, when a person closes
    the task or the task leaves the station" (ADR-0104). It stops no model,
    so a model may archive or delete the task: the escalation stays open on
    a task no list shows, and the round no model may close is gone from the
    person's view without anyone deciding it.

    theory/Escalate.sym, ``MODEL_ARCHIVES_NO_ROUND``: observed failing on 2026-12-08, for
    archive and delete, with trg_tasks_waiting_guard disabled.
    """
    o = await _org()
    task_id = await o.task()
    await _run_moves_into_station(o, task_id, None)
    # Adapted in the eighth correction: the round is shown by the derived
    # view, not by an ``unattributed`` row.
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        assert await escalations_svc.round_is_a_persons(s, task_id=task_id)
    bot, _ = await _assistant_session(o, "bot")
    hidden = True
    try:
        async with o.session(bot) as s:  # type: ignore[attr-defined]
            if how == "archive":
                await tasks_svc.archive_task(
                    s,
                    org_id=o.org,
                    actor_id=o.user,
                    task_id=task_id,
                    expected_version=await o.version(task_id),
                )
            else:
                await tasks_svc.soft_delete_task(
                    s,
                    org_id=o.org,
                    actor_id=o.user,
                    task_id=task_id,
                    expected_version=await o.version(task_id),
                )
    except (ConflictError, DomainError):
        hidden = False
    assert not hidden, f"a model could {how} a task whose round only a person may close"


async def test_a_restored_task_in_a_round_only_a_person_closes_is_in_front_of_the_person(
    _embedder: None,
) -> None:
    """ROUND_STAYS_IN_FRONT_OF_THE_PERSON: whatever was moved or edited, a task
    in a station in a round only a person closes has ``unattributed`` open.
    ``update_workflow`` syncs only the tasks not deleted when a state becomes
    a station, and restoring a task syncs nothing. A run nobody can name
    works the task, a checker sends it back to ``working``, a model deletes
    it (``unattributed`` stops no model), a person makes ``working`` a
    station, the task is restored: it sits in a station, its round needs a
    person, no model may close it, the queue skips it, and nothing is open.

    theory/Escalate.sym, ``RESTORED_IS_SHOWN``: observed failing on 2026-12-08 with the
    person's view reading only open escalations.
    """
    from mycelium_core.models.task import Task
    from mycelium_core.models.workflow import WorkflowState
    from mycelium_core.services.verifications import CheckReport, FailureCause

    o = await _org()
    task_id = await o.task()
    await _run_moves_into_station(o, task_id, None)
    checker_session, _ = await _assistant_session(o, "checker")
    checker = await o.worker("checker", checker_session)
    await o.take(checker_session, task_id, checker)
    await o.move(
        checker_session,
        task_id,
        "working",
        checker,
        report=CheckReport(cause=FailureCause.implementation),
    )
    # Adapted in the ninth correction: a model no longer deletes a task in a
    # round only a person closes, in any state (the ninth verification found
    # this very delete taking the round off the person's view). The person
    # deletes it; what this test measures, the task shown once restored
    # after the workflow changed under it, is unchanged.
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        await tasks_svc.soft_delete_task(
            s,
            org_id=o.org,
            actor_id=o.user,
            task_id=task_id,
            expected_version=await o.version(task_id),
        )
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        wid = (
            await s.execute(
                select(WorkflowState.workflow_id).where(WorkflowState.id == o.states["working"])
            )
        ).scalar_one()
        states = await wf_svc.get_states(s, wid)
        names = {st.id: st.name for st in states}
        edits = [
            wf_svc.StateEdit(
                id=st.id,
                name=st.name,
                ord=st.ord,
                is_initial=st.is_initial,
                is_terminal=st.is_terminal,
                closes_work=st.closes_work,
                checks_work=True if st.name == "working" else st.checks_work,
                close_evidence=st.close_evidence,
            )
            for st in states
        ]
        transitions = [
            (names[t.from_state_id], names[t.to_state_id])
            for t in await wf_svc.list_transitions(s, wid)
        ]
        await wf_svc.update_workflow(
            s,
            org_id=o.org,
            actor_id=o.user,
            workflow_id=wid,
            name="stations",
            states=edits,
            transitions=transitions,
        )
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        deleted_version = (
            await tasks_svc.get_task(s, org_id=o.org, task_id=task_id, include_deleted=True)
        ).version
        await tasks_svc.restore_task(
            s,
            org_id=o.org,
            actor_id=o.user,
            task_id=task_id,
            expected_version=deleted_version,
        )
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        needs_person = (
            await s.execute(select(leases_svc.round_needs_person()).where(Task.id == task_id))
        ).scalar_one()
        # Adapted in the eighth correction: what is in front of the person is
        # the list of tasks waiting for them, derived from the moves.
        shown = task_id in {
            t.id
            for t, _, _ in await escalations_svc.waiting_for_a_person(
                s, org_id=o.org, actor_id=o.user
            )
        }
    assert needs_person, "precondition: the round still needs a person"
    assert shown, (
        "a restored task sits in a station in a round only a person closes, and nothing shows it"
    )


# ----- the workspace runtime against SQL of the application role -------------


async def test_the_database_gives_the_workspace_runtime_no_token_whatever_the_order(
    _embedder: None,
) -> None:
    """Migration 0063: "nothing outside the server acts as it: a CHECK keeps
    its scope empty and a trigger on ``agent_tokens`` refuses it a token".
    The trigger fires on a token inserted for, or re-pointed to, the runtime.
    It does not fire when the assistant a live token already names becomes
    the runtime: one UPDATE of ``ai_assistants``, in the application's own
    tenant session, and the runtime holds a working credential."""
    from mycelium_core.models.agent_token import AgentToken
    from mycelium_core.models.ai_assistant import AiAssistant

    o = await _org()
    _, assistant_id = await _assistant_session(o, "soon-the-runtime")
    refused = False
    try:
        async with o.session(PERSON) as s:  # type: ignore[attr-defined]
            await s.execute(
                text(
                    "UPDATE ai_assistants SET scope = '[]'::jsonb, is_workspace_runtime = true "
                    "WHERE id = :a"
                ),
                {"a": str(assistant_id)},
            )
    except Exception:  # any refusal by the database is what is asked for
        refused = True
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        live = (
            await s.execute(
                select(AgentToken.id)
                .join(AiAssistant, AiAssistant.id == AgentToken.assistant_id)
                .where(AiAssistant.is_workspace_runtime.is_(True), AgentToken.revoked_at.is_(None))
            )
        ).all()
    assert refused or not live, "the workspace runtime holds a live token"
