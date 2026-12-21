"""Every act a person can be asked to run does what its row says (task
5f5e8241, fourth round).

The tests before this one asked that two different acts read differently,
which a false sentence passes: accepting a link as a hypha read "from the
first note to the second" and stored the first as the origin, so the row
said the reverse of what ran (verification of b7c931a8, 2026-12-21). Here
each act is proposed, read as the list and the page show it, confirmed as
the person, and what the database then holds is compared with the words.

The acts and their arguments are the registry's. An act with no effect here
fails; so does a value of a closed argument that no case ran, an argument no
case gave, or a null that clears that no case gave. What a case cannot show
is on :data:`_NOT_COMPARED`, with its reason.

Observed on b7c931a8, 15 of 38 failing: the two acts that accept a link
(the reverse of what was stored), those that ignored an argument the row
said (a reason, a kind of link), the order of the proposals shown, the
silence lifted, the billing of an entry moved, the states of a workflow made
and changed, and the seven refusals at the end.
"""

from __future__ import annotations

import datetime as dt
import os
import subprocess
import sys
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy import text
from test_act_rows_differ import (  # type: ignore[import-not-found]
    _MAKERS,
    _proposable,
    _World,
)
from test_decision_rows_name_their_object import (  # type: ignore[import-not-found]
    _dependency,
    _propose,
    _titled,
)
from test_verification_record import (  # type: ignore[import-not-found]
    PERSON,
    _embedder,
    _Org,
    _org,
)

from mycelium_core import operations as ops
from mycelium_core.errors import DomainError
from mycelium_core.i18n import MessageCode
from mycelium_core.services import act_words
from mycelium_core.services import dependencies as deps_svc
from mycelium_core.services.annotations import propose_suggestion
from mycelium_core.services.body_references import BodyReference

__all__ = ["_embedder"]

#: Acts, or arguments of one, whose words nothing here compares, with why.
_NOT_COMPARED: dict[str, str] = {}


@dataclass
class _Case:
    """One organisation, and what its acts were given."""

    o: _Org
    op_id: str
    engine: sa.Engine
    given: list[dict[str, Any]] = field(default_factory=list)

    def make(self, maker: str | Callable[[_World], uuid.UUID], seed: uuid.UUID) -> uuid.UUID:
        run = _MAKERS[maker][0] if isinstance(maker, str) else maker
        with self.engine.begin() as conn:
            made: uuid.UUID = run(_World(conn, self.o, seed))
            return made

    def write(self, sql: str, **values: Any) -> None:
        with self.engine.begin() as conn:
            conn.execute(text(sql), values)

    def rows(self, sql: str, **values: Any) -> list[Any]:
        with self.engine.connect() as conn:
            return list(conn.execute(text(sql), values).all())

    def one(self, sql: str, **values: Any) -> Any:
        (row,) = self.rows(sql, **values)
        return row[0] if len(row) == 1 else row

    async def person(self, op_id: str, raw: dict[str, Any]) -> Any:
        op = ops.get(op_id)
        async with self.o.session(PERSON) as s:  # type: ignore[attr-defined]
            ctx = ops.OpCtx(session=s, org_id=self.o.org, actor_id=self.o.user)
            return op.dump(await op(ctx, op.parse(raw)))

    async def run(self, **params: Any) -> tuple[str, dict[str, str]]:
        """Propose the act, read it, confirm it: its row, and its page's
        values by argument."""
        raw = ops.get(self.op_id).parse(params).model_dump(mode="json")
        self.given.append(raw)
        asked = str(await _propose(self.o, self.op_id, params))
        shown = await self.person("decisions.show", {"decision_id": asked})
        option = next(x for x in shown["options"] if x["act"])
        row = f"{option['act']['summary']} | " + "".join(p["text"] for p in shown["about"])
        assert option["act"]["summary"] in shown["question"]
        done = await self.person(
            "decisions.answer",
            {"decision_id": asked, "digest": shown["digest"], "key": option["key"]},
        )
        assert done["status"] == "answered", done
        return row, {f["name"]: f["value"] for f in option["act"]["fields"]}


_EFFECTS: dict[str, Callable[[_Case, uuid.UUID], Awaitable[None]]] = {}


def _effect(op_id: str) -> Callable[[Any], Any]:
    def keep(fn: Any) -> Any:
        assert op_id not in _EFFECTS, op_id
        _EFFECTS[op_id] = fn
        return fn

    return keep


@pytest.mark.parametrize("op_id", sorted(o.id for o in _proposable()))
async def test_an_act_does_what_its_row_says(op_id: str, _embedder: None) -> None:
    if op_id in _NOT_COMPARED:
        return
    assert op_id in _EFFECTS, f"{op_id}: no case runs it and compares the result with its words"
    op = ops.get(op_id)
    o = await _org()
    engine = sa.create_engine(os.environ["MYCELIUM_DATABASE_URL_SYNC"])
    try:
        case = _Case(o, op_id, engine)
        await _EFFECTS[op_id](case, await _titled(o, "seed"))
    finally:
        engine.dispose()
    assert case.given
    for name, fi in op.params.model_fields.items():
        if name in act_words.BOOKKEEPING or f"{op_id}.{name}" in _NOT_COMPARED:
            continue
        ran = [g[name] for g in case.given]
        closed = act_words.closed_values(fi.annotation)
        missing = {act_words.key(v) for v in closed} - {act_words.key(v) for v in ran}
        assert not missing, f"{op_id}: {name} never ran as {sorted(missing)}"
        assert any(v is not None for v in ran), f"{op_id}: {name} was never given"
        if ops.null_means(fi) is ops.NullMeans.clears:
            assert None in ran, f"{op_id}: {name} was never cleared"


def test_every_case_is_of_an_act_there_is() -> None:
    acts = {f"{o.id}" for o in _proposable()}
    arguments = {f"{o.id}.{n}" for o in _proposable() for n in o.params.model_fields}
    assert set(_EFFECTS) <= acts
    assert set(_NOT_COMPARED) <= acts | arguments


def _after(row: str, *words: str) -> None:
    """The words are in the row, in this order."""
    at = 0
    for w in words:
        found = row.find(w, at)
        assert found >= 0, f"{w!r} is not in {row!r} after {row[:at]!r}"
        at = found + len(w)


# ----- tasks -----------------------------------------------------------------


@_effect("tasks.set_budget")
async def _budget(c: _Case, task: uuid.UUID) -> None:
    kept = "SELECT budget_tokens, budget_credits, budget_seconds FROM tasks WHERE id = :t"
    row, _ = await c.run(task_id=str(task), tokens=1000, credits="1.5", seconds=60)
    tokens, credits, seconds = c.one(kept, t=task)
    _after(row, "“seed”", f"Model tokens at most: {tokens}", f"Credits at most: {credits:.1f}")
    _after(row, f"Seconds of work at most: {seconds}")
    row, _ = await c.run(task_id=str(task), tokens=None, credits=None, seconds=None)
    assert tuple(c.one(kept, t=task)) == (None, None, None)
    assert row.count("no limit") == 3, row


@_effect("tasks.set_escalation_threshold")
async def _threshold(c: _Case, seed: uuid.UUID) -> None:
    wf = c.make("workflow_defs", seed)
    row, _ = await c.run(workflow_id=str(wf), failures=4)
    n = c.one("SELECT escalate_after_failures FROM workflow_defs WHERE id = :w", w=wf)
    _after(row, "Review", f"Send-backs that bring a task back to a person: {n}")


@_effect("tasks.set_escalation_deadlines")
async def _deadlines(c: _Case, seed: uuid.UUID) -> None:
    wf = c.make("workflow_defs", seed)
    row, _ = await c.run(workflow_id=str(wf), at_risk_hours=5, overdue_hours=9)
    risk, late = c.one(
        "SELECT escalation_at_risk_hours, escalation_overdue_hours "
        "FROM workflow_defs WHERE id = :w",
        w=wf,
    )
    _after(row, f"reported at risk: {risk}", f"reported late: {late}")


@_effect("tasks.decide")
async def _decide(c: _Case, seed: uuid.UUID) -> None:
    other = await _titled(c.o, "second")
    row, _ = await c.run(kind="wontfix", task_ids=[str(seed), str(other)], reason="superseded")
    kind, reason, tasks = c.one(
        "SELECT kind, reason, (SELECT array_agg(t.title ORDER BY t.title) "
        "FROM person_decision_tasks d JOIN tasks t ON t.id = d.task_id "
        "WHERE d.decision_id = p.id) FROM person_decisions p WHERE p.org_id = :o",
        o=c.o.org,
    )
    assert kind == "wontfix" and "Decide that the work will not be done" in row
    assert all(f"“{t}”" in row for t in tasks) and len(tasks) == 2
    _after(row, f"Reason: “{reason}”")


@_effect("tasks.revoke_decision")
async def _revoke(c: _Case, seed: uuid.UUID) -> None:
    made = c.make("person_decisions", seed)
    row, _ = await c.run(decision_id=str(made))
    assert c.one("SELECT revoked_at IS NOT NULL FROM person_decisions WHERE id = :d", d=made)
    _after(row, "Withdraw a decision", "superseded")


@_effect("tasks.release_dependency_hold")
async def _release(c: _Case, seed: uuid.UUID) -> None:
    """The first the row names is the one that no longer holds the second."""
    held = await _titled(c.o, "held")
    dep = await _dependency(c.o, seed, held)

    async def waits() -> list[str]:
        async with c.o.session(PERSON) as s:  # type: ignore[attr-defined]
            blocked = await deps_svc.blocked_task_ids(s, org_id=c.o.org, node_ids={seed, held})
            return sorted(c.one("SELECT title FROM tasks WHERE id = :i", i=i) for i in blocked)

    assert await waits() == ["held"]
    row, _ = await c.run(dependency_id=str(dep))
    assert await waits() == []
    _after(row, "the second task no longer waits for the first", "“seed”", "→", "“held”")


# ----- generated notes, facts and links ---------------------------------------


def _proposed_note(c: _Case, seed: uuid.UUID, state: str = "proposed") -> uuid.UUID:
    note = c.make("notes", seed)
    c.write("UPDATE notes SET review_state = :s WHERE id = :n", s=state, n=note)
    return note


def _proposed_fact(c: _Case, seed: uuid.UUID) -> uuid.UUID:
    fact = c.make("kg_edge", seed)
    c.write("UPDATE kg_edge SET review_state = 'proposed' WHERE id = :n", n=fact)
    return fact


def _version(c: _Case, table: str, row: uuid.UUID) -> int:
    n: int = c.one(f"SELECT version FROM {table} WHERE id = :i", i=row)  # noqa: S608 (this file's)
    return n


_NOTE = "SELECT review_state FROM notes WHERE id = :n"
_FACT = "SELECT review_state FROM kg_edge WHERE id = :n"


@_effect("garden.review.approve")
async def _approve(c: _Case, seed: uuid.UUID) -> None:
    """The reason it takes is recorded nowhere, and the row said it."""
    note = _proposed_note(c, seed)
    row, page = await c.run(note_id=str(note), reason="zebra")
    assert c.one(_NOTE, n=note) == "approved" and "Approve a generated note" in row
    recorded = c.rows(
        "SELECT 1 FROM activity_log WHERE org_id = :o AND diff::text LIKE '%zebra%' "
        "AND entity_id = :n",
        o=c.o.org,
        n=note,
    )
    assert not recorded and "zebra" not in row and "reason" not in page


@_effect("garden.review.reject")
async def _decline(c: _Case, seed: uuid.UUID) -> None:
    note = _proposed_note(c, seed)
    row, _ = await c.run(note_id=str(note), reason="zebra")
    assert c.one(_NOTE, n=note) == "declined" and "Decline a generated note" in row
    reason = c.one(
        "SELECT diff->>'reason' FROM activity_log WHERE entity_id = :n "
        "AND action = 'garden_review:reject'",
        n=note,
    )
    _after(row, f"Reason: “{reason}”")


@_effect("garden.review.remove")
async def _remove(c: _Case, seed: uuid.UUID) -> None:
    note = _proposed_note(c, seed, "declined")
    row, _ = await c.run(note_id=str(note), expected_version=_version(c, "notes", note))
    assert c.rows(_NOTE, n=note) == []
    _after(row, "Delete a declined note for good", "Field notes")


@_effect("garden.delegation.revert")
async def _revert(c: _Case, seed: uuid.UUID) -> None:
    note = _proposed_note(c, seed, "approved")
    made = c.make(
        lambda w: w.add(
            "delegated_decision",
            kind="synthesis",
            target_kind="synthesis",
            target_id=note,
            verdict="approve",
            reason="reads well",
        ),
        seed,
    )
    row, _ = await c.run(decision_id=str(made))
    assert c.one(_NOTE, n=note) == "proposed"
    _after(row, "Take back a decision an assistant took", "approve")


@_effect("garden.references.choose")
async def _choose(c: _Case, seed: uuid.UUID) -> None:
    for kind, maker in (("task", "tasks"), ("note", "notes")):
        target = c.make(maker, seed)
        ref = c.make("body_reference", seed)
        c.write("UPDATE body_reference SET token = :k WHERE id = :r", k=str(target)[:8], r=ref)
        row, _ = await c.run(reference_id=str(ref), target_kind=kind, target_id=str(target))
        async with c.o.session(PERSON) as s:  # type: ignore[attr-defined]
            stored = await s.get(BodyReference, ref)
            assert (stored.target_kind, stored.target_id) == (kind, target)
        _after(row, f"The code names: a {stored.target_kind}", "It refers to:")
        _after(row, "It refers to: ", f"@{str(stored.target_id)[:8]}")


@_effect("garden.link_proposals.shown")
async def _shown(c: _Case, seed: uuid.UUID) -> None:
    """In the order they were shown, which the row did not keep."""
    ids = sorted((c.make("link_proposal", seed) for _ in range(3)), key=str, reverse=True)
    row, _ = await c.run(proposal_ids=[str(i) for i in ids], surface="mindmap")
    stored = c.rows(
        "SELECT proposal_id::text, surface FROM link_proposal_exposure WHERE org_id = :o "
        "ORDER BY position",
        o=c.o.org,
    )
    _after(row, "were shown to you", *(f"({i[:8]})" for i, _ in stored))
    _after(row, f"Shown in: “{stored[0][1]}”")


#: What each kind says of the note stored as the parent and of the child
#: (``models/note_link.py``: a hypha's parent is its origin; what supersedes
#: or contradicts is the parent).
_LINK_SAID = {
    ("hypha_of", "en"): "{child} becomes a hypha of {parent}",
    ("hypha_of", "it"): "{child} diventa un'ifa di {parent}",
    ("supersedes", "en"): "{parent} supersedes {child}",
    ("supersedes", "it"): "{parent} sostituisce {child}",
    ("contradicts", "en"): "{parent} contradicts {child}",
    ("contradicts", "it"): "{parent} contraddice {child}",
}


def _link_is_as_said(c: _Case, row: str, kind: str, lang: str) -> None:
    stored, parent, child = c.one(
        "SELECT l.kind, p.title || '” (@' || left(p.id::text, 8), "
        "c.title || '” (@' || left(c.id::text, 8) FROM note_note_link l "
        "JOIN notes p ON p.id = l.parent_note_id JOIN notes c ON c.id = l.child_note_id "
        "WHERE l.org_id = :o",
        o=c.o.org,
    )
    assert stored == kind
    names = {"parent": f"“{parent})", "child": f"“{child})"}
    if kind == "related":
        # Neither is first, and no word or arrow says one is.
        assert "→" not in row and all(n in row for n in names.values()), row
        assert ("become related" if lang == "en" else "diventano correlate") in row
    else:
        _after(row, _LINK_SAID[kind, lang].format(**names))
    c.write("DELETE FROM note_note_link WHERE org_id = :o", o=c.o.org)


async def _in(c: _Case, lang: str) -> None:
    c.write("UPDATE users SET language = :l WHERE id = :u", l=lang, u=c.o.user)


@_effect("garden.link_proposals.accept")
async def _accept_link(c: _Case, seed: uuid.UUID) -> None:
    for lang in ("en", "it"):
        await _in(c, lang)
        for kind in ("hypha_of", "related", "supersedes", "contradicts"):
            for swap in (False, True):
                made = c.make("link_proposal", seed)
                row, page = await c.run(proposal_id=str(made), kind=kind, swap=swap)
                assert page["kind"] in row.replace("\u2068", "")
                _link_is_as_said(c, row, kind, lang)


@_effect("garden.link_proposals.reject")
async def _reject_link(c: _Case, seed: uuid.UUID) -> None:
    made = c.make("link_proposal", seed)
    row, _ = await c.run(proposal_id=str(made))
    assert c.one("SELECT status FROM link_proposal WHERE id = :i", i=made) == "rejected"
    assert c.rows("SELECT 1 FROM note_note_link WHERE org_id = :o", o=c.o.org) == []
    _after(row, "Reject a proposed link", "Mosses", "Lichens")


@_effect("kg.review.approve")
async def _approve_fact(c: _Case, seed: uuid.UUID) -> None:
    fact = _proposed_fact(c, seed)
    row, _ = await c.run(edge_id=str(fact))
    assert c.one(_FACT, n=fact) == "approved"
    _after(row, "Approve a proposed fact", "Alice", "member_of", "Globex")


@_effect("kg.review.reject")
async def _reject_fact(c: _Case, seed: uuid.UUID) -> None:
    fact = _proposed_fact(c, seed)
    row, _ = await c.run(edge_id=str(fact))
    assert c.one(_FACT, n=fact) == "rejected" and "Reject a proposed fact" in row


@_effect("notes.gdpr_erase")
async def _erase(c: _Case, seed: uuid.UUID) -> None:
    note = c.make("notes", seed)
    row, _ = await c.run(note_id=str(note))
    assert c.rows("SELECT 1 FROM notes WHERE id = :n AND title = 'Field notes'", n=note) == []
    _after(row, "Erase a note for good", "Field notes")


@_effect("garden.proposals.decide")
async def _decide_proposal(c: _Case, seed: uuid.UUID) -> None:
    label = {"accept": "Accept a proposal", "decline": "Decline a proposal"}
    for verdict, note_state, fact_state in (
        ("accept", "approved", "approved"),
        ("decline", "declined", "rejected"),
    ):
        note = _proposed_note(c, seed)
        row, _ = await c.run(
            kind="synthesis",
            id=str(note),
            verdict=verdict,
            expected_version=_version(c, "notes", note),
        )
        assert c.one(_NOTE, n=note) == note_state and label[verdict] in row
        fact = _proposed_fact(c, seed)
        # A kind of link says nothing about a fact, and is not said.
        row, page = await c.run(kind="fact", id=str(fact), verdict=verdict, link_kind="hypha_of")
        assert c.one(_FACT, n=fact) == fact_state and label[verdict] in row
        assert "link_kind" not in page and "hypha" not in row
    made = c.make("link_proposal", seed)
    row, page = await c.run(kind="link", id=str(made), verdict="decline", link_kind="hypha_of")
    assert c.rows("SELECT 1 FROM note_note_link WHERE org_id = :o", o=c.o.org) == []
    assert "link_kind" not in page and "hypha" not in row
    for lang in ("en", "it"):
        await _in(c, lang)
        for kind in ("hypha_of", "related", "supersedes", "contradicts"):
            made = c.make("link_proposal", seed)
            row, _ = await c.run(kind="link", id=str(made), verdict="accept", link_kind=kind)
            _link_is_as_said(c, row, kind, lang)


@_effect("garden.proposals.reopen")
async def _reopen(c: _Case, seed: uuid.UUID) -> None:
    note = _proposed_note(c, seed, "declined")
    row, _ = await c.run(kind="synthesis", id=str(note))
    assert c.one(_NOTE, n=note) == "proposed" and "Reopen a decided proposal" in row
    fact = c.make("kg_edge", seed)
    c.write("UPDATE kg_edge SET review_state = 'approved' WHERE id = :n", n=fact)
    row, _ = await c.run(kind="fact", id=str(fact))
    assert c.one(_FACT, n=fact) == "proposed" and "Reopen a decided proposal" in row
    made = c.make("link_proposal", seed)
    await c.person("garden.link_proposals.accept", {"proposal_id": str(made), "kind": "related"})
    row, _ = await c.run(kind="link", id=str(made))
    assert c.rows("SELECT 1 FROM note_note_link WHERE org_id = :o", o=c.o.org) == []
    assert c.one("SELECT status FROM link_proposal WHERE id = :i", i=made) == "proposed"
    assert "Reopen a decided proposal" in row


# ----- sessions, suggestions, time --------------------------------------------


@_effect("sessions.mute")
async def _mute(c: _Case, seed: uuid.UUID) -> None:
    """Lifting the silence read "it alerts you again", which the level of
    alerts may still prevent."""
    made = c.make("agent_sessions", seed)
    for muted, said, value in (
        (True, "it stops alerting you", "silenced"),
        (False, "it can alert you again", "no longer silenced"),
    ):
        row, page = await c.run(session_id=str(made), muted=muted)
        found = c.rows("SELECT 1 FROM agent_session_mutes WHERE session_id = :s", s=made)
        assert bool(found) is muted
        assert said in row and page["muted"] == value


@_effect("sessions.set_alerts")
async def _alerts(c: _Case, seed: uuid.UUID) -> None:
    said = {
        "all": "every session that waits for you",
        "blocked": "only by sessions that cannot go on without you",
        "none": "Be alerted by no session",
    }
    for level in said:
        row, _ = await c.run(level=level)
        stored = c.one("SELECT level FROM session_alert_prefs WHERE user_id = :u", u=c.o.user)
        assert stored == level and said[stored] in row


async def _suggest(c: _Case, task: uuid.UUID) -> uuid.UUID:
    c.write("UPDATE tasks SET description = 'use the long form' WHERE id = :t", t=task)
    async with c.o.session(PERSON) as s:  # type: ignore[attr-defined]
        made = await propose_suggestion(
            s,
            org_id=c.o.org,
            actor_id=c.o.user,
            doc_kind="task_description",
            doc_id=task,
            original_text="long form",
            proposed_text="short form",
        )
        row_id: uuid.UUID = made.id
        return row_id


@_effect("annotations.suggestion.accept")
async def _accept_suggestion(c: _Case, task: uuid.UUID) -> None:
    made = await _suggest(c, task)
    row, _ = await c.run(annotation_id=str(made), expected_version=1)
    body = c.one("SELECT description FROM tasks WHERE id = :t", t=task)
    assert body == "use the short form"
    _after(row, "Accept a suggested change to a text", "“short form”")


@_effect("annotations.suggestion.reject")
async def _reject_suggestion(c: _Case, task: uuid.UUID) -> None:
    made = await _suggest(c, task)
    row, _ = await c.run(annotation_id=str(made), expected_version=1)
    assert c.one("SELECT description FROM tasks WHERE id = :t", t=task) == "use the long form"
    assert c.one("SELECT status FROM comments WHERE id = :i", i=made) == "rejected"
    _after(row, "Reject a suggested change to a text", "“short form”")


@_effect("time.entry.update")
async def _entry(c: _Case, seed: uuid.UUID) -> None:
    """Moving an entry bills it as the task it goes to, which the row did
    not say."""
    entry = c.make("time_entries", seed)

    async def correct(**change: Any) -> tuple[str, dict[str, str]]:
        version = _version(c, "time_entries", entry)
        return await c.run(entry_id=str(entry), expected_version=version, **change)

    def now(column: str) -> Any:
        return c.one(f"SELECT {column} FROM time_entries WHERE id = :e", e=entry)  # noqa: S608 (this file's)

    row, _ = await correct(memo="wrote the tests")
    _after(row, "Correct a time entry", f"Memo: “{now('memo')}”")
    for billable, said in ((True, "to be billed"), (False, "not to be billed")):
        row, _ = await correct(billable=billable)
        assert now("billable") is billable
        _after(row, f"Billing: {said}")

    for billable in (False, True):
        task = await _titled(c.o, "Another client")
        c.write("UPDATE tasks SET billable = :b WHERE id = :t", b=billable, t=task)
        row, _ = await correct(task_id=str(task))
        assert (now("task_id"), now("billable")) == (task, billable)
        _after(row, "Billing: as for that task")
        _after(row, "to the task: “Another client”", f"@{str(now('task_id'))[:8]}")
    row, _ = await correct(task_id=str(seed), billable=False)
    assert (now("task_id"), now("billable")) == (seed, False)
    _after(row, "Billing: not to be billed")

    note = c.make("notes", seed)
    c.write(
        "INSERT INTO note_task_link (id, org_id, note_id, task_id, kind) "
        "VALUES (gen_random_uuid(), :o, :n, :t, 'subject')",
        o=c.o.org,
        n=note,
        t=seed,
    )
    row, _ = await correct(note_id=str(note))
    _after(row, "Its work note: ", f"@{str(now('note_id'))[:8]}")
    row, _ = await correct(clear_note_id=True)
    assert now("note_id") is None
    _after(row, "Its work note: unlinked")

    row, _ = await correct(started_at="2026-12-01T09:30:00", ended_at="2026-12-01T10:15:00Z")
    start, end = (now(k).astimezone(dt.UTC) for k in ("started_at", "ended_at"))
    _after(row, f"Start: {start:%Y-%m-%d %H:%M} (UTC)", f"End: {end:%Y-%m-%d %H:%M} (UTC)")
    assert now("duration_seconds") == 45 * 60


@_effect("time.entry.delete")
async def _delete_entry(c: _Case, seed: uuid.UUID) -> None:
    entry = c.make("time_entries", seed)
    row, _ = await c.run(entry_id=str(entry))
    assert c.rows("SELECT 1 FROM time_entries WHERE id = :e", e=entry) == []
    _after(row, "Delete a time entry", "Bill the client")


# ----- workflows --------------------------------------------------------------


_FLAGS = {
    "is_initial": ("work starts here", "work does not start here"),
    "is_terminal": ("final", "not final"),
    "is_hidden": ("hidden", "not hidden"),
    "closes_work": ("closes the work", "does not close the work"),
    "checks_work": ("checks the work", "does not check the work"),
    "awaits_start": ("work here has not started", "work here has started"),
}
_EVIDENCE = {
    "check": "closing it takes a check",
    "duplicate_of": "closing it takes the duplicated task",
    "person_decision": "closing it takes a person's recorded decision",
}


def _states_are_as_said(c: _Case, workflow: uuid.UUID, said: str) -> None:
    """Every state stored, by its flags and what it asks, in the page's
    words; and no state the page does not name."""
    stored = c.rows(
        "SELECT name, ord, description, close_evidence, is_initial, is_terminal, is_hidden, "
        "closes_work, checks_work, awaits_start FROM workflow_states "
        "WHERE workflow_id = :w ORDER BY ord",
        w=workflow,
    )
    kept = said.split("; removed: ")[0]
    states = kept.split("; ")
    assert len(states) == len(stored), said
    for s, words in zip(stored, states, strict=True):
        assert words.startswith(f"“{s.name}” ("), words
        told = words.partition(" (")[2].removesuffix(")").split(", ")
        assert f"position {s.ord}" in told, words
        for flag, (yes, no) in _FLAGS.items():
            assert (yes if getattr(s, flag) else no) in told, (flag, words)
        assert (_EVIDENCE[s.close_evidence] in told) is s.closes_work, words
        if s.description:
            assert f"described as “{s.description}”" in told, words
        else:
            assert "described as" not in words, words


def _transitions_are_as_said(c: _Case, workflow: uuid.UUID, said: str) -> None:
    stored = c.rows(
        "SELECT f.name, t.name FROM workflow_transitions x "
        "JOIN workflow_states f ON f.id = x.from_state_id "
        "JOIN workflow_states t ON t.id = x.to_state_id WHERE x.workflow_id = :w",
        w=workflow,
    )
    assert set(said.split(", ")) == {f"“{a}” → “{b}”" for a, b in stored}


@_effect("workflows.create")
async def _create_workflow(c: _Case, seed: uuid.UUID) -> None:
    states = [
        {"name": "queued", "ord": 0, "is_initial": True},
        {"name": "check", "ord": 1, "checks_work": True, "description": "Another reads it"},
        {"name": "over", "ord": 2, "is_terminal": True},
        {"name": "copy", "ord": 3, "is_terminal": True, "close_evidence": "duplicate_of"},
    ]
    row, page = await c.run(
        name="Editorial",
        states=states,
        transitions=[["queued", "check"], ["check", "over"], ["check", "copy"]],
        description="How a text is published",
    )
    wf, about = c.one(
        "SELECT id, description FROM workflow_defs WHERE name = 'Editorial' AND org_id = :o",
        o=c.o.org,
    )
    _after(row, "Create a workflow", "Name: “Editorial”")
    _after(row, f"Description: “{about}”")
    _states_are_as_said(c, wf, page["states"])
    _transitions_are_as_said(c, wf, page["transitions"])


@_effect("workflows.update")
async def _update_workflow(c: _Case, seed: uuid.UUID) -> None:
    """A state left out is deleted, a description left out is cleared and a
    flag left out is kept: the page said none of the three, and the row not
    that the states are on the page."""
    made = await c.person(
        "workflows.create",
        {
            "name": "Editorial",
            "description": "old",
            "states": [
                {"name": "queued", "ord": 0, "is_initial": True, "description": "Waits"},
                {"name": "check", "ord": 1, "checks_work": True},
                {"name": "aside", "ord": 2, "is_terminal": True, "closes_work": False},
                {"name": "dropped", "ord": 3, "is_terminal": True},
            ],
            "transitions": [["queued", "check"], ["check", "aside"], ["check", "dropped"]],
        },
    )
    wf = uuid.UUID(made["id"])
    ids = dict(c.rows("SELECT name, id::text FROM workflow_states WHERE workflow_id = :w", w=wf))
    row, page = await c.run(
        workflow_id=str(wf),
        name="Press",
        description="new",
        states=[
            {"id": ids["queued"], "name": "waiting", "ord": 0, "is_initial": True},
            {"id": ids["check"], "name": "check", "ord": 1},
            {"id": ids["aside"], "name": "aside", "ord": 2, "is_terminal": True},
        ],
        transitions=[["waiting", "check"], ["check", "aside"]],
    )
    stored = c.one("SELECT name, description FROM workflow_defs WHERE id = :w", w=wf)
    _after(row, "Change a workflow", "Editorial", f"Name: “{stored[0]}”")
    _after(row, "States: on the request's page", "Transitions: on the request's page")
    _after(row, f"Description: “{stored[1]}”")
    _states_are_as_said(c, wf, page["states"])
    _transitions_are_as_said(c, wf, page["transitions"])
    # The state it left out, and the description it cleared.
    assert page["states"].endswith("; removed: “dropped”"), page["states"]
    assert "now “queued”" in page["states"] and "no description" in page["states"]

    states = [{"id": ids["queued"], "name": "waiting", "is_initial": True, "is_terminal": True}]
    states[0] |= {"awaits_start": True, "closes_work": False}
    row, page = await c.run(
        workflow_id=str(wf), name="Press", states=states, transitions=[], description=None
    )
    assert c.one("SELECT description FROM workflow_defs WHERE id = :w", w=wf) is None
    _after(row, "Description: none")
    assert page["transitions"] == "empty"
    _states_are_as_said(c, wf, page["states"])


@_effect("workflows.delete")
async def _delete_workflow(c: _Case, seed: uuid.UUID) -> None:
    wf = c.make("workflow_defs", seed)
    row, _ = await c.run(workflow_id=str(wf))
    assert c.rows("SELECT 1 FROM workflow_defs WHERE id = :w", w=wf) == []
    _after(row, "Delete a workflow", "Review")


async def _finishable(c: _Case, name: str) -> uuid.UUID:
    made = await c.person(
        "workflows.create",
        {
            "name": name,
            "states": [
                {"name": "queued", "is_initial": True},
                {"name": "over", "ord": 1, "is_terminal": True},
            ],
            "transitions": [["queued", "over"]],
        },
    )
    return uuid.UUID(made["id"])


@_effect("workflows.set_default")
async def _default(c: _Case, seed: uuid.UUID) -> None:
    wf = await _finishable(c, "Press")
    row, _ = await c.run(workflow_id=str(wf))
    name = c.one("SELECT name FROM workflow_defs WHERE org_id = :o AND is_default", o=c.o.org)
    _after(row, "Make a workflow the default", f"“{name}”")
    assert name == "Press"


@_effect("workflows.set_project")
async def _project(c: _Case, seed: uuid.UUID) -> None:
    wf = await _finishable(c, "Press")
    project = c.one(
        "SELECT t.id FROM task_tags x JOIN tags t ON t.id = x.tag_id "
        "WHERE x.task_id = :t AND t.kind = 'project'",
        t=seed,
    )
    held = "SELECT workflow_id, version FROM project_profile WHERE tag_id = :p"
    version = c.one(held, p=project)[1]
    row, _ = await c.run(project_tag_id=str(project), expected_version=version, workflow_id=str(wf))
    stored, version = c.one(held, p=project)
    assert stored == wf
    _after(row, "Change a project's workflow", "Its workflow: “Press”", str(stored)[:8])
    row, _ = await c.run(project_tag_id=str(project), expected_version=version, workflow_id=None)
    assert c.one(held, p=project)[0] is None
    _after(row, "Its workflow: the workspace's default one")


# ----- arguments that contradict each other -----------------------------------


@pytest.mark.parametrize(
    ("op_id", "raw", "code"),
    [
        (
            "time.entry.update",
            {"note_id": str(uuid.uuid4()), "clear_note_id": True},
            MessageCode.TIME_ENTRY_NOTE_CONTRADICTION,
        ),
        (
            "time.entry.update",
            {"started_at": "2026-12-01T10:00:00Z", "ended_at": "2026-12-01T10:00:00"},
            MessageCode.TIME_ENTRY_INVALID,
        ),
        (
            "tasks.set_escalation_deadlines",
            {"at_risk_hours": 9, "overdue_hours": 5},
            MessageCode.TASK_ESCALATION_INVALID,
        ),
        (
            "garden.proposals.decide",
            {"kind": "link", "verdict": "accept"},
            MessageCode.GARDEN_PROPOSAL_LINK_KIND_MISSING,
        ),
        (
            "garden.proposals.decide",
            {"kind": "synthesis", "verdict": "accept"},
            MessageCode.GARDEN_PROPOSAL_VERSION_MISSING,
        ),
        (
            "workflows.create",
            {
                "name": "w",
                "states": [{"name": "a", "is_initial": True, "is_terminal": True}],
                "transitions": [["a", "b"]],
            },
            MessageCode.WORKFLOW_INVALID,
        ),
        (
            "workflows.update",
            {
                "name": "w",
                "states": [{"name": "a", "is_initial": True}],
                "transitions": [],
            },
            MessageCode.WORKFLOW_DEAD_END,
        ),
    ],
)
async def test_arguments_that_contradict_each_other_are_not_put_to_a_person(
    op_id: str, raw: dict[str, Any], code: MessageCode, _embedder: None
) -> None:
    """The act would be refused once confirmed, or would do one of the two
    things the row says. Observed failing on b7c931a8."""
    o = await _org()
    ids = {
        t.field: str(uuid.uuid4())
        for t in ops.get(op_id).targets
        if "." not in t.field and ops.get(op_id).params.model_fields[t.field].is_required()
    }
    version = {"expected_version": 1} if op_id == "time.entry.update" else {}
    with pytest.raises(DomainError) as refused:
        await _propose(o, op_id, {**ids, **version, **raw})
    assert refused.value.code is code


@pytest.mark.parametrize("module", ["decision_requests", "person_acts", "link_proposals"])
def test_the_modules_that_say_an_act_and_do_it_load_in_any_order(module: str) -> None:
    """The words read what the services write, and those import the requests
    the words are for. Observed failing while this was written: with
    ``decision_requests`` loaded first, as a script does, the circle closed
    on a module half read."""
    ran = subprocess.run(  # noqa: S603 (this interpreter, a name listed above)
        [sys.executable, "-c", f"import mycelium_core.services.{module}"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert ran.returncode == 0, ran.stderr[-500:]
