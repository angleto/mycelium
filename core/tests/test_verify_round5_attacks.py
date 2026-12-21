"""Fifth adversarial verification of tasks b871a510, f17b0650 and 17559804.

Written by a verifier that is not an author of the change and did not run the
four earlier verifications. Each test states what the task, or a correction
asked by an earlier verification, requires, and fails when the delivery does
not hold it. A test that passes is an attack that found nothing.
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select, update
from test_task_close_check import (  # type: ignore[import-not-found]
    AGENT,
    PERSON,
    TELEGRAM,
    _assistant_session,
    _close,
    _embedder,
    _org,
    _words_decide_nothing,
    as_owner,
)
from tests_helpers import a_run_nothing_started, contract_passed, handoff_if_owed

from mycelium_core.db import with_actor
from mycelium_core.errors import ConflictError, DomainError, ForbiddenError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.project_profile import ProjectProfile
from mycelium_core.models.task_lease import TaskLease
from mycelium_core.models.workflow import WorkflowState
from mycelium_core.services import agent_workers as workers_svc
from mycelium_core.services import caller as caller_svc
from mycelium_core.services import task_leases as leases_svc
from mycelium_core.services import tasks as tasks_svc
from mycelium_core.services import workflow as wf_svc
from mycelium_core.services.taxonomy import create_project

__all__ = ["_embedder"]


# ----- b871a510: work a model did with no worker and no lease ---------------


async def test_work_an_agent_run_did_makes_its_assistant_an_author(_embedder: None) -> None:
    """Task b871a510: "un autore non chiude il proprio lavoro"; correction (a)
    of the third verification: work done with no worker binds its principal.

    A dispatched agent run is a model (``caller.classify``: ``agent_run`` with
    the run as subject) that presents no token, so ``assert_may_move`` lets it
    move a task it does not hold (only a caller with a token is asked for a
    lease). The run of assistant ``bot`` does the work and moves the task
    into the station, exactly as ``agent_runtime._run_tool('set_task_state')``
    calls ``set_state`` inside ``with_actor('agent_run', run.id)``. Then
    ``bot`` opens a worker with its token and closes its own work.

    On 5ed61229 this close was refused (``missing: handoff``: the run handed
    nothing over). ``round_author`` reads only leases and the handoff, so the
    run's work names nobody."""
    o = await _org()
    task_id = await o.task()
    bot, _bot_id = await _assistant_session(o, "bot")
    await o.move(PERSON, task_id, "working")
    version = await o.version(task_id)
    # A run with no row: nothing started it, so nothing minted it a worker
    # either (``tests_helpers.a_run_nothing_started``).
    with a_run_nothing_started():
        async with o.session(PERSON) as s:  # type: ignore[attr-defined]
            run_id = str(uuid.uuid4())
            async with with_actor(s, actor_kind="agent_run", actor_subject_id=run_id):
                assert (await caller_svc.current(s)).is_model
                await handoff_if_owed(
                    s,
                    org_id=o.org,
                    actor_id=o.user,
                    task_id=task_id,
                    into_state_id=o.states["checking"],
                )
                await tasks_svc.set_state(
                    s,
                    org_id=o.org,
                    actor_id=o.user,
                    task_id=task_id,
                    expected_version=version,
                    state_id=o.states["checking"],
                    report=await contract_passed(s, task_id, o.states["checking"], None),
                )
    own = await o.worker("own", bot)
    await o.take(bot, task_id, own)
    version = await o.version(task_id)
    with pytest.raises(ConflictError) as exc:
        async with o.session(bot) as s:  # type: ignore[attr-defined]
            await tasks_svc.set_state(
                s,
                org_id=o.org,
                actor_id=o.user,
                task_id=task_id,
                expected_version=version,
                state_id=o.states["closed"],
                worker_id=own,
                report=await contract_passed(s, task_id, o.states["closed"], None),
            )
    # Any refusal: 5ed61229 answered task.close_requires_check (no handoff).
    # The run here has no row (a random subject), so since the sixth
    # verification it acts for nobody the server can name and the close is
    # a person's (task.close_needs_person); a run start_run began acts for
    # its assistant (test_task_close_check, the run of an assigned task).
    assert exc.value.code in (
        MessageCode.LEASE_SELF_VERIFICATION,
        MessageCode.TASK_CLOSE_REQUIRES_CHECK,
        MessageCode.TASK_CLOSE_NEEDS_PERSON,
    )


async def test_work_a_telegram_turn_did_makes_its_principal_an_author(_embedder: None) -> None:
    """The same door for the other model with no token: a Telegram turn
    (``mediated``) moves the task into the station holding nothing, then an
    agent token of the same person opens a worker and closes it. Both act
    for the same principal, the person, as ``round_author`` keys a
    workerless lease; the turn's work leaves no record at all."""
    o = await _org()
    task_id = await o.task()
    await o.move(PERSON, task_id, "working")
    await o.move(TELEGRAM, task_id, "checking")
    late = await o.worker("late")
    await o.take(AGENT, task_id, late)
    with pytest.raises(ConflictError) as exc:
        await _close(o, task_id, "closed", late)
    # Any refusal: 5ed61229 answered task.close_requires_check (no handoff).
    # The workspace's one checking principal is the person, whose turn did the
    # work: since migration 0104 the round waits for the person
    # (theory/Close.sym, NO_OTHER_GOES_TO_PERSON), which refuses first.
    assert exc.value.code in (
        MessageCode.LEASE_SELF_VERIFICATION,
        MessageCode.TASK_CLOSE_REQUIRES_CHECK,
        MessageCode.TASK_CLOSE_NEEDS_PERSON,
    )


# ----- b871a510: a door into a closing state that does not ask --------------


async def test_a_model_does_not_close_work_by_moving_the_task_to_another_project(
    _embedder: None,
) -> None:
    """Task b871a510, theory slice: "nessuna transizione verso uno stato
    closes_work da parte di un modello senza che il chiudente sia estraneo al
    lavoro del giro". ``closes_work`` may be set on a non-terminal state
    (``workflow._closes_work``), and ``counterpart_state`` maps a state to the
    state of the same name and terminal flag. A person's workflow B has a
    non-terminal ``working`` that closes work. The author, holding the task
    in ``working`` of the default workflow, moves it to a project on B:
    ``realign_state`` puts it in B's ``working``, a state that closes work,
    and ``assert_may_close`` is never asked."""
    o = await _org()
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        b = await wf_svc.create_workflow(
            s,
            org_id=o.org,
            actor_id=o.user,
            name=f"b-{uuid.uuid4().hex[:8]}",
            states=[
                wf_svc.StateSpec(name="queued", ord=0, is_initial=True),
                wf_svc.StateSpec(name="working", ord=1, closes_work=True),
                wf_svc.StateSpec(name="shipped", ord=2, is_terminal=True),
            ],
            transitions=[("queued", "working"), ("working", "shipped")],
        )
        project = await create_project(s, org_id=o.org, actor_id=o.user, name="b-project")
        version = (
            await s.execute(
                select(ProjectProfile.version).where(ProjectProfile.tag_id == project.id)
            )
        ).scalar_one()
        await wf_svc.set_project_workflow(
            s,
            org_id=o.org,
            actor_id=o.user,
            project_tag_id=project.id,
            workflow_id=b.id,
            expected_version=version,
        )
    task_id = await o.task()
    author = await o.worker("author")
    await o.move(PERSON, task_id, "working")
    await o.take(AGENT, task_id, author)
    moved = True
    try:
        async with o.session(AGENT) as s:  # type: ignore[attr-defined]
            await tasks_svc.attach_tag(
                s, org_id=o.org, actor_id=o.user, task_id=task_id, tag_id=project.id
            )
    except (ConflictError, DomainError, ForbiddenError):
        moved = False
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        task = await tasks_svc.get_task(s, org_id=o.org, task_id=task_id)
        closes = (
            await s.execute(
                select(WorkflowState.closes_work).where(WorkflowState.id == task.state_id)
            )
        ).scalar_one()
    assert not (moved and closes), (
        "the author's own move of project put its work into a state that closes work"
    )


# ----- b871a510: the decision and its quotes --------------------------------


async def test_a_task_named_inside_a_quote_in_a_list_is_not_the_persons_decision(
    _embedder: None,
) -> None:
    """Correction (d) of the fourth verification: "Le citazioni sono escluse
    dal controllo della decisione". In CommonMark ``- > text`` is a block
    quote inside a list item, rendered as a quote. Rewritten for the
    decision as an act (eighth verification): no text is read at all."""
    o = await _org()
    await _words_decide_nothing(o, "- > Shall I drop @{code}?\n- not yet")


# ----- deploy: a model's workerless lease taken before 2.6.4 ------------------


async def test_a_client_holding_a_workerless_lease_at_the_deploy_is_told_why(
    _embedder: None,
) -> None:
    """Effect at the deploy declared by the implementer: the workerless
    leases a model took before 2.6.4 are no longer renewable and expire
    within their TTL. The client still running renews as it did. What it is
    told should name the cause (a worker is required), not deny that it ever
    held the task: LEASE_NOT_HELD says "Acquire it first", and acquire then
    names the person as the holder of the client's own lease."""
    o = await _org()
    task_id = await o.task()
    await o.move(PERSON, task_id, "working")
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        await leases_svc.acquire(s, org_id=o.org, actor_id=o.user, task_id=task_id)
    async with o.session(AGENT) as s:  # type: ignore[attr-defined]
        token_id = (await caller_svc.current(s)).token_id
        identity_id = await workers_svc.caller_identity(
            s, org_id=o.org, actor_id=o.user, token_id=token_id
        )
    as_owner(
        update(TaskLease)
        .where(TaskLease.task_id == task_id, TaskLease.released_at.is_(None))
        .values(holder_token_id=token_id, holder_identity_id=identity_id)
    )
    with pytest.raises((ConflictError, ForbiddenError)) as exc:
        async with o.session(AGENT) as s:  # type: ignore[attr-defined]
            await leases_svc.renew(s, org_id=o.org, actor_id=o.user, task_id=task_id)
    assert exc.value.code == MessageCode.LEASE_NEEDS_WORKER, exc.value.code
