"""A question to a person is a record, answered once (task 564847f4,
docs/adr/0122 decisions 1, 4, 8 and 9 as amended on 2026-12-15).

The acceptance of the task, against Postgres: one answer under concurrency,
a digest that is not the request's, each refusal of an unreadable request,
and an escalation raised again with the same reason not taking the old
answer. Around them, what the record promises: only the person answers, an
answer that picks an act runs it, a move answers every open question, and
the server writes its own question where no agent wrote one.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy import select, text, update
from sqlalchemy.exc import DBAPIError
from test_verification_record import (  # type: ignore[import-not-found]
    AGENT,
    PERSON,
    _embedder,
    _Org,
    _org,
)

from mycelium_core.errors import ConflictError, DomainError, ForbiddenError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.decision_request import DecisionRequest
from mycelium_core.models.escalation import EscalationReason, TaskEscalation
from mycelium_core.models.task import Task
from mycelium_core.models.verification import FailureCause
from mycelium_core.services import decision_requests as svc
from mycelium_core.services import escalations as esc_svc
from mycelium_core.services.decision_requests import ActIn, OptionIn, RequestIn
from mycelium_core.services.verifications import CheckReport

__all__ = ["_embedder"]


def _request(**over: Any) -> RequestIn:
    fields: dict[str, Any] = {
        "context": "The acceptance names two files and the code has one.",
        "question": "Which reading of the acceptance holds?",
        "options": [
            OptionIn(label="Read it as one file", consequence="The agents merge the two."),
            OptionIn(label="Read it as two files", consequence="The agents split the module."),
        ],
        "recommended": "Read it as one file",
        "recommendation": "The second file was never created.",
        "admits_other": True,
    }
    fields.update(over)
    return RequestIn(**fields)


async def _escalate(o: _Org, task_id: uuid.UUID, request: RequestIn | None = None) -> None:
    worker = await o.worker(f"w-{uuid.uuid4().hex[:6]}")
    await o.move(PERSON, task_id, "working")
    await o.take(task_id, worker)
    async with o.session(AGENT, worker) as s:  # type: ignore[attr-defined]
        await esc_svc.escalate(
            s,
            org_id=o.org,
            actor_id=o.user,
            task_id=task_id,
            reason=EscalationReason.spec,
            request=request or _request(),
            worker_id=worker,
        )


async def _question(o: _Org, task_id: uuid.UUID) -> DecisionRequest:
    """The request of the task's open escalation."""
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        esc = await esc_svc.open_for(s, task_id=task_id)
        assert esc is not None
        return await svc.of_escalation(s, esc.id)


async def _answer(o: _Org, row: DecisionRequest, **how: Any) -> DecisionRequest:
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        return await svc.answer(
            s,
            org_id=o.org,
            actor_id=o.user,
            request_id=row.id,
            digest=how.pop("digest", row.digest),
            **how,
        )


# ----- a request a person cannot decide is refused ---------------------------


@pytest.mark.parametrize(
    ("over", "code"),
    [
        ({"context": "  "}, MessageCode.DECISION_CONTEXT_MISSING),
        ({"question": ""}, MessageCode.DECISION_QUESTION_MISSING),
        ({"options": []}, MessageCode.DECISION_OPTIONS_MISSING),
        (
            {
                "options": [
                    OptionIn(label="Merge", consequence=""),
                    OptionIn(label="Split", consequence="The module splits."),
                ],
                "recommended": "Merge",
            },
            MessageCode.DECISION_CONSEQUENCE_MISSING,
        ),
        (
            {
                "options": [
                    OptionIn(label="1", consequence="The agents merge."),
                    OptionIn(label="2", consequence="The agents split."),
                ],
                "recommended": "1",
            },
            MessageCode.DECISION_LABEL_NUMBERED,
        ),
        (
            {
                "options": [
                    OptionIn(label="(a)", consequence="The agents merge."),
                    OptionIn(label="Split", consequence="The agents split."),
                ],
                "recommended": "Split",
            },
            MessageCode.DECISION_LABEL_NUMBERED,
        ),
        (
            {
                "options": [
                    OptionIn(label="Merge them", consequence="The agents merge."),
                    OptionIn(label="merge  THEM", consequence="The agents merge again."),
                ],
                "recommended": "Merge them",
            },
            MessageCode.DECISION_LABEL_REPEATED,
        ),
        ({"recommended": "Neither"}, MessageCode.DECISION_RECOMMENDATION_MISSING),
        ({"recommendation": " "}, MessageCode.DECISION_RECOMMENDATION_MISSING),
    ],
)
async def test_an_unreadable_request_is_refused_with_its_own_code(
    _embedder: None, over: dict[str, Any], code: MessageCode
) -> None:
    """Each thing a person would have to ask back about refuses the request
    with a code of its own, and nothing is written: the escalation that
    carried it does not open either."""
    o = await _org()
    task_id = await o.task()
    with pytest.raises(DomainError) as refused:
        await _escalate(o, task_id, _request(**over))
    assert refused.value.code == code
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        assert await esc_svc.open_for(s, task_id=task_id) is None


async def test_an_act_must_be_one_reserved_to_a_person(_embedder: None) -> None:
    """An option may run an act only of the kind a person reserves: an
    operation anyone may call is not offered as one, and an editable
    argument may not name the object the act touches."""
    o = await _org()
    task_id = await o.task()
    open_act = _request(
        options=[
            OptionIn(
                label="Rename it",
                consequence="The task is renamed.",
                act=ActIn(operation="tasks.escalations", params={"task_id": str(task_id)}),
            )
        ],
        recommended="Rename it",
    )
    with pytest.raises(DomainError) as refused:
        await _escalate(o, task_id, open_act)
    assert refused.value.code == MessageCode.DECISION_ACT_INVALID
    assert refused.value.params == {"reason": "operation_not_a_persons"}

    other = await o.task()
    moving_target = _request(
        options=[
            OptionIn(
                label="Set a budget",
                consequence="The budget changes.",
                act=ActIn(
                    operation="tasks.set_budget",
                    params={"task_id": str(other), "seconds": 60},
                    editable=["task_id"],
                ),
            )
        ],
        recommended="Set a budget",
    )
    with pytest.raises(DomainError) as refused:
        await _escalate(o, other, moving_target)
    assert refused.value.params == {"reason": "editable_names_a_target"}


# ----- one answer ----------------------------------------------------------------


async def test_two_answers_racing_record_one_and_name_it_to_the_other(_embedder: None) -> None:
    """Two sessions of the person answer the same question at once with
    different options: one wins, the other is refused with the answer that
    won and its channel, and the escalation closes once."""
    o = await _org()
    task_id = await o.task()
    await _escalate(o, task_id)
    row = await _question(o, task_id)

    results = await asyncio.gather(
        _answer(o, row, label="Read it as one file"),
        _answer(o, row, label="Read it as two files"),
        return_exceptions=True,
    )
    won = [r for r in results if isinstance(r, DecisionRequest)]
    lost = [r for r in results if isinstance(r, BaseException)]
    assert len(won) == 1 and len(lost) == 1
    assert isinstance(lost[0], ConflictError)
    assert lost[0].code == MessageCode.DECISION_ALREADY_ANSWERED
    assert lost[0].params["answer"] == svc.answer_label(won[0])
    assert lost[0].params["channel"] == "person_session"

    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        escs = (
            (await s.execute(select(TaskEscalation).where(TaskEscalation.task_id == task_id)))
            .scalars()
            .all()
        )
    assert [e.resolved_at is not None for e in escs] == [True]


async def test_a_second_answer_is_refused_naming_the_first(_embedder: None) -> None:
    o = await _org()
    task_id = await o.task()
    await _escalate(o, task_id)
    row = await _question(o, task_id)
    first = await _answer(o, row, other="Neither: ask the author")
    assert (first.answered_via, svc.answer_label(first)) == ("other", "Neither: ask the author")
    with pytest.raises(ConflictError) as refused:
        await _answer(o, row, label="Read it as two files")
    assert refused.value.code == MessageCode.DECISION_ALREADY_ANSWERED
    assert refused.value.params["answer"] == "Neither: ask the author"


async def test_the_answer_comes_back_as_its_label_never_an_index(_embedder: None) -> None:
    """The person may answer by the option's key or its label; what is
    recorded and read back is the label."""
    o = await _org()
    task_id = await o.task()
    await _escalate(o, task_id)
    row = await _question(o, task_id)
    second = row.options[1]
    done = await _answer(o, row, key=second["key"])
    assert svc.answer_label(done) == "Read it as two files"
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        state = await esc_svc.state_of(s, org_id=o.org, actor_id=o.user, task_id=task_id)
    assert state.escalations[0].resolved_at is not None


# ----- the text the person read ---------------------------------------------------


async def test_an_answer_to_a_revised_text_is_refused_with_the_current_one(
    _embedder: None,
) -> None:
    """The agent revises its question after the discussion: an answer that
    names the old digest is refused, and the refusal carries the current
    text and digest, which the next answer names."""
    o = await _org()
    task_id = await o.task()
    worker = await o.worker("asker")
    await o.move(PERSON, task_id, "working")
    await o.take(task_id, worker)
    async with o.session(AGENT, worker) as s:  # type: ignore[attr-defined]
        await esc_svc.escalate(
            s,
            org_id=o.org,
            actor_id=o.user,
            task_id=task_id,
            reason=EscalationReason.spec,
            request=_request(),
            worker_id=worker,
        )
    shown = await _question(o, task_id)
    async with o.session(AGENT, worker) as s:  # type: ignore[attr-defined]
        revised = await svc.revise(
            s,
            org_id=o.org,
            actor_id=o.user,
            request_id=shown.id,
            request=_request(question="Which reading holds, now that the author answered?"),
        )
    assert revised.digest != shown.digest
    assert revised.revised_at is not None

    with pytest.raises(ConflictError) as refused:
        await _answer(o, shown, label="Read it as one file")
    assert refused.value.code == MessageCode.DECISION_DIGEST_MISMATCH
    current = refused.value.params["current"]
    assert current["digest"] == revised.digest
    assert current["question"] == "Which reading holds, now that the author answered?"

    done = await _answer(o, shown, digest=current["digest"], label="Read it as one file")
    assert svc.answer_label(done) == "Read it as one file"


async def test_only_the_asker_revises(_embedder: None) -> None:
    o = await _org()
    task_id = await o.task()
    await _escalate(o, task_id)
    row = await _question(o, task_id)
    stranger = {"actor_kind": "mcp_token", "actor_subject_id": str(uuid.uuid4())}
    async with o.session(stranger) as s:  # type: ignore[attr-defined]
        with pytest.raises(ForbiddenError) as refused:
            await svc.revise(
                s, org_id=o.org, actor_id=o.user, request_id=row.id, request=_request()
            )
    assert refused.value.code == MessageCode.DECISION_NOT_YOURS_TO_REVISE


async def test_the_database_keeps_the_text_from_anyone_but_its_writer(
    _embedder: None,
) -> None:
    """Past the service, an open request's text is rewritten only by the
    session that wrote it, and only with a new digest: the person's answer
    names the digest of what they read, so a rewrite under the old one would
    run what they never read.

    Observed failing on the first port of the confirmation tests
    (2026-12-15, this branch): an application session rewrote an act's
    arguments under the stored digest and the person's answer ran them."""
    o = await _org()
    task_id = await o.task()
    worker = await o.worker("asker")
    await o.move(PERSON, task_id, "working")
    await o.take(task_id, worker)
    async with o.session(AGENT, worker) as s:  # type: ignore[attr-defined]
        await esc_svc.escalate(
            s,
            org_id=o.org,
            actor_id=o.user,
            task_id=task_id,
            reason=EscalationReason.spec,
            request=_request(),
            worker_id=worker,
        )
    row = await _question(o, task_id)
    rewrite = (
        update(DecisionRequest)
        .where(DecisionRequest.id == row.id)
        .values(question="Which reading, really?")
    )
    stranger = {"actor_kind": "mcp_token", "actor_subject_id": str(uuid.uuid4())}
    for who, digest, says in (
        (PERSON, "f" * 64, "revised by who wrote it"),
        (stranger, "f" * 64, "revised by who wrote it"),
        (AGENT, row.digest, "changes the digest"),
    ):
        with pytest.raises(DBAPIError) as refused:
            async with o.session(who) as s:  # type: ignore[attr-defined]
                await s.execute(rewrite.values(digest=digest))
        assert says in str(refused.value), who
    async with o.session(AGENT) as s:  # type: ignore[attr-defined]
        await s.execute(rewrite.values(digest="f" * 64))
    with pytest.raises(ConflictError) as stale:
        await _answer(o, row, label="Read it as one file")
    assert stale.value.code == MessageCode.DECISION_DIGEST_MISMATCH


# ----- the same reason, raised again ----------------------------------------------


async def test_an_escalation_raised_again_does_not_take_the_old_answer(_embedder: None) -> None:
    """The defect ADR-0122 names: ``resolve`` found the escalation by task
    and reason, so an answer given to the first question of a reason landed
    on the second. Now each question is its own record: the second waits
    for its own answer, and the first answer, sent again, is refused as the
    first's.

    Observed failing on eb404618 (2026-12-15): ``resolve(task_id,
    reason=spec, resolution="one file")`` sent again after a second spec
    escalation closed the second one with the first one's answer
    (resolution "one file" on "is the module split after all?")."""
    o = await _org()
    task_id = await o.task()
    await _escalate(o, task_id)
    first = await _question(o, task_id)
    await _answer(o, first, label="Read it as one file")

    await _escalate(
        o,
        task_id,
        _request(
            context="The merged module fails its own acceptance.",
            question="Is the module split after all?",
            options=[
                OptionIn(label="Split it", consequence="The agents split the module."),
                OptionIn(label="Keep it whole", consequence="The acceptance is rewritten."),
            ],
            recommended="Split it",
        ),
    )
    second = await _question(o, task_id)
    assert second.id != first.id
    assert second.state == "open"

    with pytest.raises(ConflictError) as refused:
        await _answer(o, first, label="Read it as one file")
    assert refused.value.code == MessageCode.DECISION_ALREADY_ANSWERED
    with pytest.raises(ConflictError) as stale:
        await _answer(o, second, digest=first.digest, label="Split it")
    assert stale.value.code == MessageCode.DECISION_DIGEST_MISMATCH
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        assert await esc_svc.open_for(s, task_id=task_id) is not None


# ----- only the person ------------------------------------------------------------


async def test_no_agent_answers_and_the_database_refuses_one_that_tries(
    _embedder: None,
) -> None:
    """The service refuses an agent's answer; written past the service, the
    database refuses it too, and the escalation stays open."""
    o = await _org()
    task_id = await o.task()
    await _escalate(o, task_id)
    row = await _question(o, task_id)
    async with o.session(AGENT) as s:  # type: ignore[attr-defined]
        with pytest.raises(ForbiddenError) as refused:
            await svc.answer(
                s,
                org_id=o.org,
                actor_id=o.user,
                request_id=row.id,
                digest=row.digest,
                label="Read it as one file",
            )
    assert refused.value.code == MessageCode.DECISION_PERSON_ONLY

    with pytest.raises(DBAPIError) as db_refused:
        async with o.session(AGENT) as s:  # type: ignore[attr-defined]
            await s.execute(
                update(DecisionRequest)
                .where(DecisionRequest.id == row.id)
                .values(
                    state="answered",
                    answered_via="other",
                    answer_text="agent says yes",
                    channel="person_session",
                )
            )
    assert "answered by a person" in str(db_refused.value)
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        assert await esc_svc.open_for(s, task_id=task_id) is not None


async def test_an_escalation_closes_only_with_its_answer(_embedder: None) -> None:
    """Closing the escalation without answering its question is refused by
    the database, even to the person: the question is the decision."""
    o = await _org()
    task_id = await o.task()
    await _escalate(o, task_id)
    with pytest.raises(DBAPIError) as refused:
        async with o.session(PERSON) as s:  # type: ignore[attr-defined]
            await s.execute(
                update(TaskEscalation)
                .where(TaskEscalation.task_id == task_id)
                .values(resolved_at=text("now()"), resolved_by_identity_id=None)
            )
    assert "names who resolved it" in str(refused.value) or "answer to its request" in str(
        refused.value
    )


# ----- the server's own question ---------------------------------------------------


async def test_a_spent_budget_asks_for_a_new_one_and_the_answer_sets_it(
    _embedder: None,
) -> None:
    """No agent writes the question of a spent budget, so the server does:
    a new budget, recommended, since going on without one brings the task
    straight back; or that it will not be done. The person picks the first
    with a budget of their own: it is set, as their act, and the task waits
    no more."""
    o = await _org()
    task_id = await o.task()
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        await esc_svc.set_budget(
            s, org_id=o.org, actor_id=o.user, task_id=task_id, tokens=None, credits=None, seconds=0
        )
    row = await _question(o, task_id)
    assert row.created_by_kind == "human_api"
    kinds = [(o_["kind"], o_.get("operation")) for o_ in row.options]
    assert kinds == [("act", "tasks.set_budget"), ("act", "tasks.decide")]
    assert row.recommended_key == row.options[0]["key"]
    assert row.admits_other

    done = await _answer(o, row, key=row.options[0]["key"], params={"seconds": 3600})
    assert done.answer_params == {"seconds": 3600}
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        budget = (
            await s.execute(select(Task.budget_seconds).where(Task.id == task_id))
        ).scalar_one()
        assert budget == 3600
        assert await esc_svc.open_for(s, task_id=task_id) is None


async def test_an_answer_may_change_only_what_the_option_lets_it(_embedder: None) -> None:
    o = await _org()
    task_id = await o.task()
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        await esc_svc.set_budget(
            s, org_id=o.org, actor_id=o.user, task_id=task_id, tokens=None, credits=None, seconds=0
        )
    row = await _question(o, task_id)
    with pytest.raises(ConflictError) as refused:
        await _answer(o, row, key=row.options[0]["key"], params={"task_id": str(uuid.uuid4())})
    assert refused.value.code == MessageCode.DECISION_ARGUMENTS_CHANGED


async def test_a_send_back_by_a_person_lets_the_server_ask(_embedder: None) -> None:
    """A person sending the work back past the threshold writes no
    request; the server asks whether to go another round."""
    o = await _org()
    task_id = await o.task()
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        wf = (
            await s.execute(
                text("SELECT workflow_id FROM workflow_states WHERE id = :s"),
                {"s": o.states["closed"]},
            )
        ).scalar_one()
        await esc_svc.set_threshold(s, org_id=o.org, actor_id=o.user, workflow_id=wf, failures=1)
    author = await o.worker("author")
    await o.move(PERSON, task_id, "working")
    await o.take(task_id, author)
    await o.move(AGENT, task_id, "checking", author)
    await o.move(PERSON, task_id, "working", report=CheckReport(cause=FailureCause.gate))
    row = await _question(o, task_id)
    assert row.options[0]["kind"] == "answer"
    assert row.recommended_key == row.options[0]["key"]
    assert "1" in row.context


async def test_a_move_into_a_closing_state_answers_every_open_question(
    _embedder: None,
) -> None:
    o = await _org()
    task_id = await o.task()
    await _escalate(o, task_id)
    row = await _question(o, task_id)
    await o.move(PERSON, task_id, "checking")
    await o.move(PERSON, task_id, "dropped")
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        done = await svc.get(s, org_id=o.org, person_id=o.user, request_id=row.id)
        assert (done.answered_via, done.answer_text) == ("move", "dropped")
        assert await esc_svc.open_for(s, task_id=task_id) is None


# ----- an act proposed over MCP ------------------------------------------------------


async def test_an_act_proposed_runs_when_the_person_confirms_it(_embedder: None) -> None:
    """A confirmation is a request about an act: Confirm runs it as the
    person's, Decline runs nothing, and either is answered once."""
    from mycelium_core import operations as ops

    o = await _org()
    task_id = await o.task()
    op = ops.get("tasks.set_budget")
    async with o.session(AGENT) as s:  # type: ignore[attr-defined]
        row = await svc.propose_act(
            s,
            org_id=o.org,
            actor_id=o.user,
            operation=op.id,
            params=op.parse({"task_id": str(task_id), "seconds": 120}),
        )
    assert row.subject == "act" and row.expires_at is not None
    confirm = next(x for x in row.options if x["kind"] == "act")
    done = await _answer(o, row, key=confirm["key"])
    assert done.result is not None
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        seconds = (
            await s.execute(select(Task.budget_seconds).where(Task.id == task_id))
        ).scalar_one()
    assert seconds == 120


# ----- the migration, down and up again with rows in it ------------------------


def _alembic(step: str, revision: str) -> None:
    from alembic import command
    from alembic.config import Config

    getattr(command, step)(
        Config(str(Path(__file__).resolve().parents[1] / "alembic.ini")), revision
    )


@pytest.mark.usefixtures("own_migrated_database")
async def test_the_migration_steps_down_and_up_keeping_questions_and_answers(
    _embedder: None,
) -> None:
    """Below 0097 an escalation's question is its proposal and its answer its
    resolution, and an act proposed over MCP is a ``person_confirmations``
    row. Stepping down writes them back from the requests, and stepping up
    again writes the requests back from them: the answered question keeps
    its answer, the open one stays open, and the pending act keeps its id,
    its act and its expiry."""
    sync_url = os.environ["MYCELIUM_DATABASE_URL_SYNC"]
    from mycelium_core import operations as ops

    o = await _org()
    answered, waiting, budgeted = await o.task(), await o.task(), await o.task()
    await _escalate(o, answered)
    await _answer(o, await _question(o, answered), other="Read it as one file, after all")
    await _escalate(o, waiting)
    op = ops.get("tasks.set_budget")
    async with o.session(AGENT) as s:  # type: ignore[attr-defined]
        act = await svc.propose_act(
            s,
            org_id=o.org,
            actor_id=o.user,
            operation=op.id,
            params=op.parse({"task_id": str(budgeted), "seconds": 120}),
        )

    engine = sa.create_engine(sync_url, future=True)
    try:
        await asyncio.to_thread(_alembic, "downgrade", "0096")
        with engine.connect() as conn:
            below = {
                t: (p, r)
                for t, p, r in conn.execute(
                    text(
                        "SELECT task_id, proposal, resolution FROM task_escalations "
                        "WHERE task_id IN (:a, :w)"
                    ),
                    {"a": answered, "w": waiting},
                ).all()
            }
            confirmation = conn.execute(
                text(
                    "SELECT operation, params->>'seconds', expires_at, decided_at "
                    "FROM person_confirmations WHERE id = :i"
                ),
                {"i": act.id},
            ).one()
        await asyncio.to_thread(_alembic, "upgrade", "head")
        with engine.connect() as conn:
            above = {
                t: (state, via, answer)
                for t, state, via, answer in conn.execute(
                    text(
                        "SELECT e.task_id, r.state, r.answered_via, r.answer_text "
                        "FROM decision_requests r JOIN task_escalations e "
                        "ON e.id = r.escalation_id WHERE e.task_id IN (:a, :w)"
                    ),
                    {"a": answered, "w": waiting},
                ).all()
            }
            back = conn.execute(
                text(
                    "SELECT subject, state, options, expires_at FROM decision_requests "
                    "WHERE id = :i"
                ),
                {"i": act.id},
            ).one()
    finally:
        engine.dispose()

    context = "The acceptance names two files and the code has one."
    assert below[answered][0].startswith(context)
    assert "- Read it as one file: The agents merge the two." in below[answered][0]
    assert below[answered][1] == "Read it as one file, after all"
    assert below[waiting][0].startswith(context) and below[waiting][1] is None
    assert confirmation[:2] == ("tasks.set_budget", "120")
    assert confirmation[2] == act.expires_at and confirmation[3] is None

    assert above[answered] == ("answered", "other", "Read it as one file, after all")
    assert above[waiting] == ("open", None, None)
    assert (back[0], back[1], back[3]) == ("act", "open", act.expires_at)
    acts = [x for x in back[2] if x["kind"] == "act"]
    assert [(x["operation"], x["params"]["seconds"]) for x in acts] == [("tasks.set_budget", 120)]
