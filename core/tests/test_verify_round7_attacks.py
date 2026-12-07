"""Seventh adversarial verification of tasks b871a510, f17b0650 and 17559804.

Written by a verifier that is not an author of the change and did not run the
six earlier verifications. Each test states what the task, or the sixth
correction, requires, and fails when the delivery does not hold it. A test
that passes is an attack that found nothing.
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select, text
from test_task_close_check import (  # type: ignore[import-not-found]
    PERSON,
    _assistant_session,
    _embedder,
    _org,
    _words_decide_nothing,
)
from test_verify_round6_attacks import _run_moves_into_station  # type: ignore[import-not-found]

from mycelium_core.errors import ConflictError, DomainError, ForbiddenError, NotFoundError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.ai_assistant import AiAssistant
from mycelium_core.models.escalation import EscalationReason
from mycelium_core.models.identity import Identity
from mycelium_core.models.task import Task
from mycelium_core.models.task_move import TaskMove
from mycelium_core.services import ai_assistants as assistants_svc
from mycelium_core.services import escalations as escalations_svc
from mycelium_core.services import identities as identities_svc
from mycelium_core.services import task_leases as leases_svc
from mycelium_core.services import tasks as tasks_svc

__all__ = ["_embedder"]


# ----- point 3: the unattributed escalation and a reason that stops models ---


async def test_a_round_only_a_person_closes_stays_in_front_of_the_person(
    _embedder: None,
) -> None:
    """A run nobody can name moves the task into the station: the escalation
    is ``unattributed``. A checker then finds the acceptance ambiguous and
    escalates ``spec``, which takes the open escalation's place and keeps
    ``unattributed`` only in its detail. The person answers the spec question
    and resolves it. The task is still in the station, its round still needs
    a person (no model closes it, ``pull`` skips it), and nothing open tells
    the person: the sixth verification's failure ("fail-closed must not mean
    lost") is back. Either something is still open for the person, or a
    checker can take the task."""
    o = await _org()
    task_id = await o.task()
    await _run_moves_into_station(o, task_id, None)
    # Rewritten for the derived view (eighth verification): what is in front
    # of the person is the list of tasks waiting for them, read from the
    # moves, not an escalation row.
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        assert await escalations_svc.round_is_a_persons(s, task_id=task_id)

    checker_session, _ = await _assistant_session(o, "stranger")
    checker = await o.worker("stranger", checker_session)
    async with o.session(checker_session) as s:  # type: ignore[attr-defined]
        replaced = await escalations_svc.escalate(
            s,
            org_id=o.org,
            actor_id=o.user,
            task_id=task_id,
            reason=EscalationReason.spec,
            proposal="the acceptance names two outputs that contradict each other",
            worker_id=checker,
        )
    assert replaced.reason == EscalationReason.spec.value
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        await escalations_svc.resolve(
            s,
            org_id=o.org,
            actor_id=o.user,
            task_id=task_id,
            resolution="the first output is the one meant",
        )

    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        needs_person = (
            await s.execute(select(leases_svc.round_needs_person()).where(Task.id == task_id))
        ).scalar_one()
        still_open = task_id in {
            t.id
            for t, _, _ in await escalations_svc.waiting_for_a_person(
                s, org_id=o.org, actor_id=o.user
            )
        }
    assert needs_person, "precondition: the round still needs a person"
    pulled = True
    try:
        async with o.session(checker_session) as s:  # type: ignore[attr-defined]
            await leases_svc.pull(
                s,
                org_id=o.org,
                actor_id=o.user,
                state_id=o.states["checking"],
                worker_id=checker,
            )
    except NotFoundError as exc:
        assert exc.code == MessageCode.LEASE_QUEUE_EMPTY
        pulled = False
    assert pulled or still_open, (
        "after the person resolved the spec question the task sits in the station, "
        "closable by no model, handed to no checker, and nothing open tells the person"
    )


async def test_a_round_only_a_person_closes_is_refused_to_a_pull_that_closes(
    _embedder: None,
) -> None:
    """``pull`` with ``transition_to`` a closing state is the door that took and
    closed in one call. With the unattributed escalation open (it stops no
    model) it must still not close."""
    o = await _org()
    task_id = await o.task()
    await _run_moves_into_station(o, task_id, None)
    checker_session, _ = await _assistant_session(o, "stranger")
    checker = await o.worker("stranger", checker_session)
    with pytest.raises((ConflictError, DomainError, NotFoundError)):
        async with o.session(checker_session) as s:  # type: ignore[attr-defined]
            await leases_svc.pull(
                s,
                org_id=o.org,
                actor_id=o.user,
                state_id=o.states["checking"],
                worker_id=checker,
                transition_to=o.states["closed"],
            )
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        task = await tasks_svc.get_task(s, org_id=o.org, task_id=task_id)
    assert task.state_id == o.states["checking"]


# ----- point 2: the workspace runtime ----------------------------------------


async def test_nothing_outside_the_server_acts_as_the_workspace_runtime(
    _embedder: None,
) -> None:
    """The runtime is "an internal assistant with no scope and no token", "so
    nothing outside this process acts as it" (commit a9f01408, the model's
    comment). Its owner reaches it like any assistant of theirs: listed among
    their assistants, its secret rotatable, which mints a token whose bearer
    is the runtime's identity: a model with it acts, and opens workers, as the
    principal of every run of an unassigned task."""
    o = await _org()
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        runtime_identity = await identities_svc.workspace_runtime(s, org_id=o.org, owner_id=o.user)
        runtime_id = (
            await s.execute(select(Identity.ai_assistant_id).where(Identity.id == runtime_identity))
        ).scalar_one()
    minted = None
    try:
        async with o.session(PERSON) as s:  # type: ignore[attr-defined]
            minted = await assistants_svc.rotate_secret(
                s, org_id=o.org, actor_id=o.user, assistant_id=runtime_id
            )
    except (DomainError, ForbiddenError, NotFoundError, ConflictError):
        minted = None
    assert minted is None, (
        "the workspace runtime was given a token: a bearer of "
        f"{minted.token_prefix if minted else ''} acts as the runtime"
    )


async def test_the_workspace_runtime_takes_no_scope(_embedder: None) -> None:
    """Same claim: no scope. ``update_assistant`` reaches it like any other."""
    o = await _org()
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        runtime_identity = await identities_svc.workspace_runtime(s, org_id=o.org, owner_id=o.user)
        row = (
            await s.execute(
                select(AiAssistant)
                .join(Identity, Identity.ai_assistant_id == AiAssistant.id)
                .where(Identity.id == runtime_identity)
            )
        ).scalar_one()
        runtime_id, version = row.id, row.version
    widened = True
    try:
        async with o.session(PERSON) as s:  # type: ignore[attr-defined]
            await assistants_svc.update_assistant(
                s,
                org_id=o.org,
                actor_id=o.user,
                assistant_id=runtime_id,
                expected_version=version,
                scope=["tasks:read", "tasks:write"],
            )
    except (DomainError, ForbiddenError, NotFoundError, ConflictError):
        widened = False
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        scope = (
            await s.execute(select(AiAssistant.scope).where(AiAssistant.id == runtime_id))
        ).scalar_one()
    assert not widened and scope == [], f"the workspace runtime now holds scope {scope}"


# ----- point 1: the trigger's settings within one transaction ----------------


async def test_settings_armed_for_a_move_do_not_outlive_the_transaction(
    _embedder: None,
) -> None:
    """``arm_move`` sets ``app.move_*`` with ``is_local``: a pooled connection
    reused by the next transaction must not carry them. Armed and not spent
    (no write followed), then a new transaction on a model session moves the
    task: its record must not carry the worker armed before."""
    o = await _org()
    task_id = await o.task()
    planted = uuid.uuid4()
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        await s.execute(
            text(
                "SELECT set_config('app.move_task', :t, true),"
                " set_config('app.move_worker', :w, true),"
                " set_config('app.move_principal', :w, true)"
            ),
            {"t": str(task_id), "w": str(planted)},
        )
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        leftover = (
            await s.execute(text("SELECT current_setting('app.move_task', true)"))
        ).scalar_one()
    assert not leftover, f"app.move_task survived the transaction: {leftover}"
    await o.move(PERSON, task_id, "working")
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        rows = (
            (await s.execute(select(TaskMove).where(TaskMove.task_id == task_id))).scalars().all()
        )
    assert rows and all(r.worker_id != planted for r in rows)


# ----- point 5: footnotes, server against web ---------------------------------


async def test_a_quote_in_a_footnote_the_web_shows_is_not_the_persons_own_words(
    _embedder: None,
) -> None:
    """GFM matches a footnote's reference to its definition without regard to
    case, as it does link labels: remark-gfm renders ``See[^A]`` with
    ``[^a]: > @code`` as a footnote whose body is a quote. The server read
    the quoted ``@`` as the person's own words. Rewritten for the decision
    as an act (eighth verification): no text is read at all."""
    o = await _org()
    await _words_decide_nothing(o, "See[^A]\n\n[^a]: > @{code} ok")


# ----- point 7: a round-6 attack that now passes for another reason ----------


async def test_a_run_s_assistant_stays_the_author_after_reassignment_for_the_right_reason(
    _embedder: None,
) -> None:
    """The round-6 attack on reassignment builds its run with no principal, so
    since a9f01408 it is refused with ``task.close_needs_person`` whatever the
    principal logic does. Here the run carries the principal ``start_run``
    fixes (the assistant ``bot``); the task is then reassigned; ``bot``'s
    worker must be refused as an author, and a stranger admitted."""
    from sqlalchemy import update
    from test_task_close_check import _run_moves  # type: ignore[import-not-found]

    o = await _org()
    task_id = await o.task()
    bot_session, bot_id = await _assistant_session(o, "bot")
    _, other_id = await _assistant_session(o, "other")
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        ids = dict(
            (
                await s.execute(
                    select(Identity.ai_assistant_id, Identity.id).where(
                        Identity.ai_assistant_id.in_([bot_id, other_id])
                    )
                )
            ).all()
        )
    await o.move(PERSON, task_id, "working")
    await _run_moves(o, task_id, "checking", ids[bot_id])
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        await s.execute(update(Task).where(Task.id == task_id).values(assignee_id=ids[other_id]))
    own = await o.worker("own", bot_session)
    await o.take(bot_session, task_id, own)
    version = await o.version(task_id)
    with pytest.raises(ConflictError) as exc:
        async with o.session(bot_session) as s:  # type: ignore[attr-defined]
            await tasks_svc.set_state(
                s,
                org_id=o.org,
                actor_id=o.user,
                task_id=task_id,
                expected_version=version,
                state_id=o.states["closed"],
                worker_id=own,
            )
    assert exc.value.code == MessageCode.LEASE_SELF_VERIFICATION, exc.value.code
