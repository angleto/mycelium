"""A person's decisions over any sequence of operations (theory/Close.sym,
"A person's decision as evidence").

The tests of the ninth correction check each rule once. These run a seeded
sequence of the four things that change a task's decisions (a person
decides, a person revokes, a model closes the task as ``wontfix`` citing a
decision, a person reopens it) and after every step read back from the
database what the theory proves holds of every reachable state:

- every decision about the task was taken in a round no later than the
  task's (``EINV``, kept by every step: ``ESTEP_KEEPS``, ``ERUN_KEEPS``);
- a revoked decision stays revoked (``REVOKED_STAYS_REVOKED``);
- a ``wontfix`` close succeeds exactly on a decision that exists, is not
  revoked and was taken in the task's round
  (``WONTFIX_ONLY_ON_A_LIVE_DECISION_OF_THIS_ROUND``), so one revoked
  earlier closes nothing (``REVOKED_CLOSES_NOTHING``);
- after a reopen every decision is of an earlier round
  (``REOPEN_LEAVES_NO_DECISION_OF_THE_ROUND``) and none closes the task
  (``REOPEN_RETIRES_THE_DECISIONS``).

And what the theory does not say: a model takes the task for work citing a
decision while one is in force, and never without (``_into_station``).

The sequence is checked against a model kept by the test, not against the
service's own reading, so a defect in that reading cannot hide itself.
"""

from __future__ import annotations

import random
import uuid
from dataclasses import dataclass

import pytest
from sqlalchemy import select, update
from sqlalchemy.exc import DBAPIError
from test_escalation import _threshold  # type: ignore[import-not-found]
from test_round9_corrections import _revoke  # type: ignore[import-not-found]
from test_task_close_check import (  # type: ignore[import-not-found]
    AGENT,
    PERSON,
    _close,
    _decide,
    _embedder,
    _Org,
)
from test_verify_round9_attacks import (  # type: ignore[import-not-found]
    _org_with_reopen_of_wontfix,
)
from tests_helpers import refusal_params

from mycelium_core.errors import ConflictError, DomainError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.person_decision import PersonDecision, PersonDecisionTask
from mycelium_core.models.task import Task

__all__ = ["_embedder"]


@dataclass
class _Decision:
    round: int
    revoked: bool = False


async def _read(o: _Org, task_id: uuid.UUID) -> tuple[int, dict[uuid.UUID, tuple[int, bool]]]:
    """The task's round and, for every decision about it, the round it was
    taken in and whether it is revoked, as the database has them."""
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        rnd = (await s.execute(select(Task.work_round).where(Task.id == task_id))).scalar_one()
        rows = (
            await s.execute(
                select(
                    PersonDecisionTask.decision_id,
                    PersonDecisionTask.work_round,
                    PersonDecision.revoked_at,
                )
                .join(PersonDecision, PersonDecision.id == PersonDecisionTask.decision_id)
                .where(PersonDecisionTask.task_id == task_id)
            )
        ).all()
    return rnd, {d: (r, at is not None) for d, r, at in rows}


async def _into_station(
    o: _Org, task_id: uuid.UUID, where: str, standing: list[uuid.UUID]
) -> uuid.UUID:
    """From wherever the task is short of a close, an author hands it into
    the station and a checker that authored nothing takes it.

    ``standing`` is every decision in force on the task, oldest first, and
    the author is a model that takes it for work: while there is one the take
    is refused with the newest, and goes through citing any of them; with
    none it goes through as it is (task 76a015d2)."""
    if where != "working":
        await o.move(PERSON, task_id, "working")
    author, checker = await o.worker("author"), await o.worker("checker")
    if standing:
        with pytest.raises(ConflictError) as refused:
            await o.take(AGENT, task_id, author)
        assert refused.value.code == MessageCode.TASK_DECIDED_AGAINST
        assert refused.value.params["decision_id"] == str(standing[-1])
    await o.take(AGENT, task_id, author, standing[0] if standing else None)
    await o.move(AGENT, task_id, "checking", author)
    await o.take(AGENT, task_id, checker)
    return checker


@pytest.mark.parametrize("seed", [1, 2, 3])
async def test_any_sequence_keeps_every_decision_within_its_round(
    _embedder: None, seed: int
) -> None:
    """theory/Close.sym, ``ESTEP_KEEPS`` and ``ERUN_KEEPS``: after every step
    no decision is of a round later than the task's. Observed failing on
    2026-12-08, every seed, with ``decide`` writing the round after the
    task's and trg_person_decision_tasks_by_its_person disabled (with the
    trigger on, the same write is refused and the sequence fails on the
    refusal).

    theory/Close.sym, ``WONTFIX_ONLY_ON_A_LIVE_DECISION_OF_THIS_ROUND`` and
    ``REOPEN_RETIRES_THE_DECISIONS``: a close citing a decision succeeds
    exactly when the model says it may. Observed failing on 2026-12-08,
    every seed, with ``check_for_close`` not comparing the rounds. The
    theorem's first conjunct, a decision about this task (``EX a d``), is a
    step of its own: the person also decides about another task, and a close
    citing that decision is refused. Observed failing on 2026-12-09, every
    seed, with ``check_for_close`` returning the decision when it does not
    list the task (verification of task afe570cd).

    theory/Close.sym, ``REVOKED_CLOSES_NOTHING``: observed failing on
    2026-12-08, every seed, with ``check_for_close`` not reading the
    revocation.

    theory/Close.sym, ``REOPEN_LEAVES_NO_DECISION_OF_THE_ROUND``: observed
    failing on 2026-12-08, every seed, with ``reopens`` answering never, so
    the round did not move.

    theory/Close.sym, ``REVOKED_STAYS_REVOKED``, for the services: a second
    revocation is refused and the first stands; the database's half is the
    next test."""
    rng = random.Random(seed)  # noqa: S311 -- a seeded sequence of operations, not a secret
    o = await _org_with_reopen_of_wontfix()
    # Every refused close is sent back to work; the threshold must not turn
    # the sequence into an escalation it is not about.
    await _threshold(o, 100)
    task_id = await o.task()
    rnd, _ = await _read(o, task_id)
    other = await o.task()
    model: dict[uuid.UUID, _Decision] = {}
    # Decisions about the other task only: none exists for this one.
    elsewhere: list[uuid.UUID] = []
    where = "queued"
    seen = {"closed": 0, "revoked": 0, "another_round": 0, "another_task": 0, "reopened": 0}

    for step in range(40):
        op = rng.choice(["decide", "decide_other", "revoke", "close", "close", "reopen"])
        if op == "decide" and where != "wontfix":
            model[await _decide(o, PERSON, [task_id])] = _Decision(rnd)
        elif op == "decide_other":
            elsewhere.append(await _decide(o, PERSON, [other]))
        elif op == "revoke" and model:
            d = rng.choice(list(model))
            if model[d].revoked:
                with pytest.raises(DomainError) as again:
                    await _revoke(o, PERSON, d)
                assert again.value.params == {"reason": "already_revoked"}
            else:
                await _revoke(o, PERSON, d)
                model[d].revoked = True
        elif op == "close" and (model or elsewhere) and where != "wontfix":
            # One case of the theorem's at a time, each with the same chance
            # whatever the sequence made of the others: a live decision, a
            # revoked one, one of an earlier round, one about the other
            # task. The lists keep the order of creation: the ids are
            # random, and sorting them would make the seed choose
            # differently on every run.
            cases = {
                "closed": [d for d, m in model.items() if not m.revoked and m.round == rnd],
                "revoked": [d for d, m in model.items() if m.revoked],
                "another_round": [d for d, m in model.items() if not m.revoked and m.round < rnd],
                "another_task": elsewhere,
            }
            case = rng.choice([c for c, ds in cases.items() if ds])
            d = rng.choice(cases[case])
            checker = await _into_station(o, task_id, where, cases["closed"])
            try:
                await _close(o, task_id, "wontfix", checker, decision_id=d)
            except DomainError as exc:
                assert case != "closed", (step, exc.params)
                why = {
                    "revoked": "decision_revoked",
                    "another_round": "decision_of_another_round",
                    "another_task": "decision_not_about_the_task",
                }[case]
                assert refusal_params(exc.params) == {"reason": why}, (step, exc.params)
                seen[case] += 1
                where = "checking"
            else:
                assert case == "closed", (step, case, "closed on a decision that closes nothing")
                seen["closed"] += 1
                where = "wontfix"
        elif op == "reopen" and where == "wontfix":
            await o.move(PERSON, task_id, "working")
            rnd += 1
            where = "working"
            seen["reopened"] += 1
            _, decided = await _read(o, task_id)
            assert all(r < rnd for r, _ in decided.values()), (step, decided, rnd)

        db_round, decided = await _read(o, task_id)
        assert db_round == rnd, (step, db_round, rnd)
        assert set(decided) == set(model), step
        for d, (r, revoked) in decided.items():
            assert r <= db_round, (step, "a decision of a later round", r, db_round)
            assert (r, revoked) == (model[d].round, model[d].revoked), (step, d)

    # The sequence must have reached every case, or it proved nothing.
    assert all(seen.values()), seen


async def test_no_session_undoes_a_revocation(_embedder: None) -> None:
    """theory/Close.sym, ``REVOKED_STAYS_REVOKED``, the database's half: a
    person's own session writing the revocation away, or dating it again,
    is refused, so no write the application can make restores a decision.

    Observed failing on 2026-12-08 with
    trg_person_decisions_revoked_by_a_person disabled."""
    from test_round9_corrections import _org  # type: ignore[import-not-found]

    o = await _org()
    task_id = await o.task()
    decision = await _decide(o, PERSON, [task_id])
    await _revoke(o, PERSON, decision)
    for values in ({"revoked_at": None}, {"revoked_at": PersonDecision.created_at}):
        with pytest.raises(DBAPIError):
            async with o.session(PERSON) as s:  # type: ignore[attr-defined]
                await s.execute(
                    update(PersonDecision).where(PersonDecision.id == decision).values(**values)
                )
    _, decided = await _read(o, task_id)
    assert decided[decision][1] is True
