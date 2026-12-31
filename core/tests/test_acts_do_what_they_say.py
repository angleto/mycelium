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

Every act runs in both languages. The words are written out here, in
English where they are used and in Italian in :data:`_IT`, never read from
the catalogue: compared in English alone, the Italian labels of silence, of
the verdict and of billing could be swapped and everything passed
(verification of 8028822e). The label of the act and every value of a closed
argument are compared for each run, whatever its case looks at. Observed
failing with a pair of labels swapped in the catalogue, in each language, for
those three.

Observed on b7c931a8, 15 of 38 failing: the two acts that accept a link
(the reverse of what was stored), those that ignored an argument the row
said (a reason, a kind of link), the order of the proposals shown, the
silence lifted, the billing of an entry moved, the states of a workflow made
and changed, and the seven refusals at the end.

Observed on 8028822e with both languages: a budget ("at most", where reaching
it brings the task back) and a time entry (the rate not said), 5 of 72 failing.
"""

from __future__ import annotations

import datetime as dt
import os
import re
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

#: What an act's label says, by the value that picks it where one does.
_ACTS = {
    "tasks.set_budget": "Set a task's budget",
    "tasks.set_escalation_threshold": "Set how many send-backs bring a task back to a person",
    "tasks.set_escalation_deadlines": "Set when a waiting decision is reported at risk and late",
    "tasks.decide.wontfix": "Decide that the work will not be done",
    "tasks.decide_and_close.wontfix": "Decide that the work will not be done, and close the tasks",
    "tasks.revoke_decision": "Withdraw a decision about tasks",
    "tasks.release_dependency_hold": (
        "End the dependency, so the second task no longer waits for the first"
    ),
    "garden.review.approve": "Approve a generated note",
    "garden.review.reject": "Decline a generated note",
    "garden.review.remove": "Delete a declined note for good",
    "garden.delegation.revert": "Take back a decision an assistant took",
    "garden.references.choose": "Choose what an ambiguous code refers to",
    "garden.link_proposals.shown": "Record that link proposals were shown to you",
    "garden.link_proposals.accept": "Accept a proposed link",
    "garden.link_proposals.reject": "Reject a proposed link",
    "kg.review.approve": "Approve a proposed fact",
    "kg.review.reject": "Reject a proposed fact",
    "notes.gdpr_erase": "Erase a note for good, under the GDPR",
    "garden.proposals.decide.accept": "Accept a proposal",
    "garden.proposals.decide.decline": "Decline a proposal",
    "garden.proposals.reopen": "Reopen a decided proposal",
    "sessions.mute.true": "Silence a session: it stops alerting you",
    "sessions.mute.false": "Lift a session's silence: it can alert you again",
    "sessions.set_alerts.all": "Be alerted by every session that waits for you",
    "sessions.set_alerts.blocked": "Be alerted only by sessions that cannot go on without you",
    "sessions.set_alerts.none": "Be alerted by no session",
    "annotations.suggestion.accept": "Accept a suggested change to a text",
    "annotations.suggestion.reject": "Reject a suggested change to a text",
    "time.entry.update": "Correct a time entry",
    "time.entry.delete": "Delete a time entry",
    "workflows.create": "Create a workflow",
    "workflows.update": "Change a workflow",
    "workflows.delete": "Delete a workflow",
    "workflows.set_default": "Make a workflow the default",
    "workflows.set_project": "Change a project's workflow",
    "agents.order_write": "Start an agent on one of your machines",
    "agents.order_withdraw": "Take back an order to start an agent",
    "agents.machine_stop": "Stop every session of one of your machines",
    "agents.stop_all": "Stop every session you opened, on every machine",
    "methods.activate": "Give your sessions and machines a release of your methods",
    "methods.stop": "Stop your methods",
}

#: What each value of a closed argument reads as on the page. A link's kind
#: is compared with the link stored, and what billing adds in its case.
_VALUES = {
    "tasks.decide.kind.wontfix": "the work will not be done",
    "tasks.decide_and_close.kind.wontfix": "the work will not be done",
    "garden.references.choose.target_kind.note": "a note",
    "garden.references.choose.target_kind.task": "a task",
    "garden.proposals.decide.kind.synthesis": "a generated note",
    "garden.proposals.decide.kind.link": "a link between notes",
    "garden.proposals.decide.kind.fact": "a fact",
    "garden.proposals.decide.verdict.accept": "accepted",
    "garden.proposals.decide.verdict.decline": "declined",
    "garden.proposals.reopen.kind.synthesis": "a generated note",
    "garden.proposals.reopen.kind.link": "a link between notes",
    "garden.proposals.reopen.kind.fact": "a fact",
    "sessions.mute.muted.true": "silenced",
    "sessions.mute.muted.false": "no longer silenced",
    "sessions.set_alerts.level.all": "every one that waits for you",
    "sessions.set_alerts.level.blocked": "only those that cannot go on without you",
    "sessions.set_alerts.level.none": "none",
    "time.entry.update.clear_note_id.true": "unlinked",
    "agents.order_write.mode.read_only": "it only reads",
    "agents.order_write.mode.ask": "it asks before acting",
    "agents.order_write.mode.edit": "it edits files without asking",
    "agents.order_write.mode.never_ask": "it does everything without asking",
    "agents.order_write.worktree.true": "a working copy of its own",
    "agents.order_write.worktree.false": "the project's own folder",
}
_ELSEWHERE = {
    "garden.link_proposals.accept.kind",
    "garden.proposals.decide.link_kind",
    "time.entry.update.billable",
}

#: The Italian of every phrase this file compares.
_IT = {
    "Set a task's budget": "Fissare il budget di un task",
    "Give your sessions and machines a release of your methods": (
        "Dare alle tue sessioni e macchine una release dei tuoi metodi"
    ),
    "Stop your methods": "Fermare i tuoi metodi",
    "Set how many send-backs bring a task back to a person": (
        "Fissare dopo quanti rinvii un task torna a una persona"
    ),
    "Set when a waiting decision is reported at risk and late": (
        "Fissare quando una decisione in attesa è segnalata a rischio e in ritardo"
    ),
    "Withdraw a decision about tasks": "Ritirare una decisione su dei task",
    "End the dependency, so the second task no longer waits for the first": (
        "Togliere la dipendenza, così il secondo task non aspetta più il primo"
    ),
    "Approve a generated note": "Approvare una nota generata",
    "Decline a generated note": "Rifiutare una nota generata",
    "Delete a declined note for good": "Eliminare per sempre una nota rifiutata",
    "Take back a decision an assistant took": "Annullare una decisione presa da un assistente",
    "Choose what an ambiguous code refers to": "Scegliere a cosa si riferisce un codice ambiguo",
    "Record that link proposals were shown to you": (
        "Registrare che ti sono state mostrate delle proposte di collegamento"
    ),
    "Accept a proposed link": "Accettare un collegamento proposto",
    "Reject a proposed link": "Rifiutare un collegamento proposto",
    "Approve a proposed fact": "Approvare un fatto proposto",
    "Reject a proposed fact": "Rifiutare un fatto proposto",
    "the work will not be done": "il lavoro non sarà fatto",
    "a note": "una nota",
    "a task": "un task",
    "a generated note": "una nota generata",
    "a link between notes": "un collegamento fra note",
    "a fact": "un fatto",
    "accepted": "accettata",
    "declined": "rifiutata",
    "silenced": "silenziati",
    "no longer silenced": "non più silenziati",
    "every one that waits for you": "tutte quelle che ti aspettano",
    "only those that cannot go on without you": "solo quelle che senza di te non vanno avanti",
    "none": "nessuna",
    "no limit": "nessun limite",
    "unlinked": "scollegata",
    "empty": "vuoto",
    "become related": "diventano correlate",
    "to be billed": "da fatturare",
    "not to be billed": "da non fatturare",
    "to be billed, as for that task": "da fatturare, come per quel task",
    "not to be billed, as for that task": "da non fatturare, come per quel task",
    "to be billed, at the rate its task has now": (
        "da fatturare, alla tariffa che il suo task ha ora"
    ),
    "Moved, and priced at that task's rate, to": (
        "Spostata, e valutata alla tariffa di quel task, su"
    ),
    "Hourly rate": "Tariffa oraria",
    "Time counted": "Tempo contato",
    "{after} (it was {before})": "{after} (era {before})",
    "{after} EUR (it was {before} EUR)": "{after} EUR (era {before} EUR)",
    "none (it was {before} EUR)": "nessuna (era {before} EUR)",
    "Its work note": "La sua nota di lavoro",
    "Its workflow": "Il suo workflow",
    "the workspace's default one": "quello predefinito del workspace",
    "Model tokens before it comes back to you": "Token di modello prima che torni a te",
    "Credits before it comes back to you": "Crediti prima che torni a te",
    "Seconds of work before it comes back to you": "Secondi di lavoro prima che torni a te",
    "before it comes back to you": "prima che torni a te",
    "Model tokens before it goes back to {owner}": "Token di modello prima che torni a {owner}",
    "Credits before it goes back to {owner}": "Crediti prima che torni a {owner}",
    "Seconds of work before it goes back to {owner}": (
        "Secondi di lavoro prima che torni a {owner}"
    ),
    "{after} and running (it was {before})": "{after} e in corso (era {before})",
    "States": "Stati",
    "Transitions": "Transizioni",
    "Description": "Descrizione",
    "on the request's page": "nella pagina della richiesta",
    "removed": "tolti",
    "now": "ora",
    "no description": "senza descrizione",
    "described as": "descritto come",
    "position {n}": "posizione {n}",
    "work starts here": "il lavoro comincia qui",
    "work does not start here": "il lavoro non comincia qui",
    "final": "finale",
    "not final": "non finale",
    "hidden": "nascosto",
    "not hidden": "non nascosto",
    "closes the work": "chiude il lavoro",
    "does not close the work": "non chiude il lavoro",
    "checks the work": "verifica il lavoro",
    "does not check the work": "non verifica il lavoro",
    "work here has not started": "qui il lavoro non è iniziato",
    "work here has started": "qui il lavoro è iniziato",
    "closing it takes a check": "per chiuderlo serve una verifica",
    "closing it takes the duplicated task": "per chiuderlo serve il task duplicato",
    "closing it takes a person's decision": "per chiuderlo serve la decisione di una persona",
    "Accept a proposal": "Accettare una proposta",
    "Accept a suggested change to a text": "Accettare una modifica suggerita a un testo",
    "Be alerted by every session that waits for you": (
        "Ricevere l'avviso di ogni sessione che ti aspetta"
    ),
    "Be alerted by no session": "Non ricevere l'avviso di nessuna sessione",
    "Be alerted only by sessions that cannot go on without you": (
        "Ricevere l'avviso solo delle sessioni che senza di te non vanno avanti"
    ),
    "Billing": "Fatturazione",
    "Change a project's workflow": "Cambiare il workflow di un progetto",
    "Change a workflow": "Modificare un workflow",
    "Correct a time entry": "Correggere una registrazione di tempo",
    "Create a workflow": "Creare un workflow",
    "Decide that the work will not be done": "Decidere che il lavoro non sarà fatto",
    "Decide that the work will not be done, and close the tasks": (
        "Decidere che il lavoro non sarà fatto, e chiudere i task"
    ),
    "Closes": "Chiude",
    "Decline a proposal": "Rifiutare una proposta",
    "Delete a time entry": "Eliminare una registrazione di tempo",
    "Delete a workflow": "Eliminare un workflow",
    "End": "Fine",
    "Erase a note for good, under the GDPR": "Cancellare per sempre una nota, secondo il GDPR",
    "Hours before it is reported at risk": "Ore prima che sia segnalata a rischio",
    "Hours before it is reported late": "Ore prima che sia segnalata in ritardo",
    "It refers to": "Si riferisce a",
    "Lift a session's silence: it can alert you again": (
        "Togliere il silenzio a una sessione: può di nuovo avvisarti"
    ),
    "Make a workflow the default": "Rendere predefinito un workflow",
    "Memo": "Promemoria",
    "Name": "Nome",
    "Reason": "Motivo",
    "Reject a suggested change to a text": "Rifiutare una modifica suggerita a un testo",
    "Reopen a decided proposal": "Riaprire una proposta già decisa",
    "Send-backs that bring a task back to a person": "Rimandi che riportano un task a una persona",
    "Shown in": "Mostrate in",
    "Silence a session: it stops alerting you": "Silenziare una sessione: smette di avvisarti",
    "Start": "Inizio",
    "The code names": "Il codice indica",
    "Start an agent on one of your machines": "Avviare un agente su una tua macchina",
    "Take back an order to start an agent": "Ritirare un ordine di avviare un agente",
    "Stop every session of one of your machines": "Fermare tutte le sessioni di una tua macchina",
    "Stop every session you opened, on every machine": (
        "Fermare tutte le sessioni che hai aperto, su ogni macchina"
    ),
    "it only reads": "legge soltanto",
    "it asks before acting": "chiede prima di agire",
    "it edits files without asking": "modifica i file senza chiedere",
    "it does everything without asking": "fa tutto senza chiedere",
    "a working copy of its own": "una copia di lavoro sua",
    "the project's own folder": "la cartella del progetto",
}

#: Acts, or arguments of one, whose words nothing here compares, with why.
_NOT_COMPARED: dict[str, str] = {}


@dataclass
class _Case:
    """One organisation, and what its acts were given."""

    o: _Org
    op_id: str
    engine: sa.Engine
    lang: str
    given: list[dict[str, Any]] = field(default_factory=list)
    #: The page's label of each argument, of the last act run.
    labels: dict[str, str] = field(default_factory=dict)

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

    def t(self, phrase: str) -> str:
        return phrase if self.lang == "en" else _IT[phrase]

    def arg(self, label: str, value: Any) -> str:
        return f"{self.t(label)}: {value}"

    def after(self, row: str, *words: str) -> None:
        """The words are in the row, in this order: a phrase of the server's
        in the language of the case, any other text as it is."""
        at = 0
        for w in words:
            said = _IT.get(w, w) if self.lang == "it" else w
            found = row.find(said, at)
            assert found >= 0, f"{said!r} is not in {row!r} after {row[:at]!r}"
            at = found + len(said)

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
            {
                "decision_id": asked,
                "digest": shown["digest"],
                "key": option["key"],
                "terms": option["act"]["terms"],
            },
        )
        assert done["status"] == "answered", done
        op = ops.get(self.op_id)
        by = {f"{self.op_id}.{act_words.key(v)}" for v in raw.values() if v is not None}
        (label,) = [_ACTS[k] for k in ({self.op_id} | by) if k in _ACTS]
        assert option["act"]["summary"] == self.t(label)
        page = {f["name"]: f["value"] for f in option["act"]["fields"]}
        self.labels = {f["name"]: f["label"] for f in option["act"]["fields"]}
        for name, fi in op.params.model_fields.items():
            given = f"{self.op_id}.{name}"
            if act_words.closed_values(fi.annotation) and name in page and given not in _ELSEWHERE:
                assert page[name] == self.t(_VALUES[f"{given}.{act_words.key(raw[name])}"])
        # The rates are the owner's, and the question is stored and sent.
        assert "EUR" not in shown["question"]
        return row, page


_EFFECTS: dict[str, Callable[[_Case, uuid.UUID], Awaitable[None]]] = {}


def _effect(op_id: str) -> Callable[[Any], Any]:
    def keep(fn: Any) -> Any:
        assert op_id not in _EFFECTS, op_id
        _EFFECTS[op_id] = fn
        return fn

    return keep


@pytest.mark.parametrize("lang", ["en", "it"])
@pytest.mark.parametrize("op_id", sorted(o.id for o in _proposable()))
async def test_an_act_does_what_its_row_says(op_id: str, lang: str, _embedder: None) -> None:
    if op_id in _NOT_COMPARED:
        return
    assert op_id in _EFFECTS, f"{op_id}: no case runs it and compares the result with its words"
    op = ops.get(op_id)
    o = await _org()
    engine = sa.create_engine(os.environ["MYCELIUM_DATABASE_URL_SYNC"])
    try:
        case = _Case(o, op_id, engine, lang)
        case.write("UPDATE users SET language = :l WHERE id = :u", l=lang, u=o.user)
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


# ----- tasks -----------------------------------------------------------------


@_effect("tasks.set_budget")
async def _budget(c: _Case, task: uuid.UUID) -> None:
    kept = "SELECT budget_tokens, budget_credits, budget_seconds FROM tasks WHERE id = :t"
    row, _ = await c.run(task_id=str(task), tokens=1000, credits="1.5", seconds=60)
    tokens, credits, seconds = c.one(kept, t=task)
    c.after(
        row,
        "“seed”",
        c.arg("Model tokens before it comes back to you", f"{tokens}"),
        c.arg("Credits before it comes back to you", f"{credits:.1f}"),
    )
    c.after(row, c.arg("Seconds of work before it comes back to you", f"{seconds}"))
    row, _ = await c.run(task_id=str(task), tokens=None, credits=None, seconds=None)
    assert tuple(c.one(kept, t=task)) == (None, None, None)
    assert row.count(c.t("no limit")) == 3, row

    # A member's task, its budget set by an owner of the workspace: spent, it
    # goes back to the member (``escalations``), named in the row and on the
    # page. Seen failing on 79a2cea3, 2026-12-22, in both languages: the row
    # said "Model tokens before it comes back to you: 2000" to the owner.
    handle = f"member-{uuid.uuid4().hex[:8]}"
    member = uuid.uuid4()
    c.write(
        "INSERT INTO users (id, email, password_hash, handle) VALUES (:u, :e, 'x', :h)",
        u=member,
        e=f"{handle}@example.test",
        h=handle,
    )
    c.write(
        "INSERT INTO memberships (org_id, user_id, role) VALUES (:o, :u, 'member')",
        o=c.o.org,
        u=member,
    )
    c.write("UPDATE tasks SET owner_id = :u WHERE id = :t", u=member, t=task)
    row, page = await c.run(task_id=str(task), tokens=2000, credits="2.5", seconds=90)
    assert c.one("SELECT owner_id FROM tasks WHERE id = :t", t=task) == member
    tokens, credits, seconds = c.one(kept, t=task)
    to = f"@{handle}"
    c.after(
        row,
        c.arg("Model tokens before it goes back to {owner}", f"{tokens}").format(owner=to),
        c.arg("Credits before it goes back to {owner}", f"{credits:.1f}").format(owner=to),
        c.arg("Seconds of work before it goes back to {owner}", f"{seconds}").format(owner=to),
    )
    assert c.t("before it comes back to you") not in row, row
    assert page["tokens"] == f"{tokens}", page
    assert c.labels["seconds"] == c.t("Seconds of work before it goes back to {owner}").format(
        owner=to
    )


@_effect("tasks.set_escalation_threshold")
async def _threshold(c: _Case, seed: uuid.UUID) -> None:
    wf = c.make("workflow_defs", seed)
    row, _ = await c.run(workflow_id=str(wf), failures=4)
    n = c.one("SELECT escalate_after_failures FROM workflow_defs WHERE id = :w", w=wf)
    c.after(row, "Review", c.arg("Send-backs that bring a task back to a person", f"{n}"))


@_effect("tasks.set_escalation_deadlines")
async def _deadlines(c: _Case, seed: uuid.UUID) -> None:
    wf = c.make("workflow_defs", seed)
    row, _ = await c.run(workflow_id=str(wf), at_risk_hours=5, overdue_hours=9)
    risk, late = c.one(
        "SELECT escalation_at_risk_hours, escalation_overdue_hours "
        "FROM workflow_defs WHERE id = :w",
        w=wf,
    )
    c.after(
        row,
        c.arg("Hours before it is reported at risk", risk),
        c.arg("Hours before it is reported late", late),
    )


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
    assert kind == "wontfix"
    assert all(f"“{t}”" in row for t in tasks) and len(tasks) == 2
    c.after(row, c.arg("Reason", f"“{reason}”"))


@_effect("tasks.decide_and_close")
async def _decide_and_close(c: _Case, seed: uuid.UUID) -> None:
    """One decision about the tasks, each closed in the state the row puts
    it in, citing that decision. Before 1bb58385's words, showing it raised
    on its label (verification 185f19c5)."""
    other = await _titled(c.o, "second")
    tasks = [seed, other]
    c.write("UPDATE tasks SET state_id = :s WHERE id = ANY(:t)", s=c.o.states["checking"], t=tasks)
    into = c.o.states["wontfix"]
    closes = [
        {"task_id": str(t), "expected_version": _version(c, "tasks", t), "state_id": str(into)}
        for t in tasks
    ]
    row, page = await c.run(kind="wontfix", closes=closes, reason="superseded")
    decision, kind, reason = c.one(
        "SELECT id, kind, reason FROM person_decisions WHERE org_id = :o", o=c.o.org
    )
    assert (kind, reason) == ("wontfix", "superseded")
    decided = c.rows("SELECT task_id FROM person_decision_tasks WHERE decision_id = :d", d=decision)
    assert sorted(r.task_id for r in decided) == sorted(tasks)
    said = [c.t("Closes") + ": "]
    for t in tasks:
        title, state, state_id = c.one(
            "SELECT t.title, s.name, s.id FROM tasks t "
            "JOIN workflow_states s ON s.id = t.state_id WHERE t.id = :t",
            t=t,
        )
        assert state_id == into
        said += [f"“{title}” (@{str(t)[:8]}) in “{state}” ({str(state_id)[:8]})"]
        assert f"“{title}”" in page["closes"] and f"“{state}”" in page["closes"], page
    c.after(row, *said, c.arg("Reason", f"“{reason}”"))


@_effect("tasks.revoke_decision")
async def _revoke(c: _Case, seed: uuid.UUID) -> None:
    made = c.make("person_decisions", seed)
    row, _ = await c.run(decision_id=str(made))
    assert c.one("SELECT revoked_at IS NOT NULL FROM person_decisions WHERE id = :d", d=made)
    c.after(row, "superseded")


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
    c.after(row, "“seed”", "→", "“held”")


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
    assert c.one(_NOTE, n=note) == "approved"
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
    assert c.one(_NOTE, n=note) == "declined"
    reason = c.one(
        "SELECT diff->>'reason' FROM activity_log WHERE entity_id = :n "
        "AND action = 'garden_review:reject'",
        n=note,
    )
    c.after(row, c.arg("Reason", f"“{reason}”"))


@_effect("garden.review.remove")
async def _remove(c: _Case, seed: uuid.UUID) -> None:
    note = _proposed_note(c, seed, "declined")
    row, _ = await c.run(note_id=str(note), expected_version=_version(c, "notes", note))
    assert c.rows(_NOTE, n=note) == []
    c.after(row, "Delete a declined note for good", "Field notes")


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
    c.after(row, "Take back a decision an assistant took", "approve")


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
        kind_said = c.t(f"a {stored.target_kind}")
        c.after(row, c.arg("The code names", kind_said), c.t("It refers to"))
        c.after(row, "It refers to", f"@{str(stored.target_id)[:8]}")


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
    c.after(row, *(f"({i[:8]})" for i, _ in stored))
    c.after(row, c.arg("Shown in", f"“{stored[0][1]}”"))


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


def _link_is_as_said(c: _Case, row: str, kind: str) -> None:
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
        assert c.t("become related") in row
    else:
        c.after(row, _LINK_SAID[kind, c.lang].format(**names))
    c.write("DELETE FROM note_note_link WHERE org_id = :o", o=c.o.org)


@_effect("garden.link_proposals.accept")
async def _accept_link(c: _Case, seed: uuid.UUID) -> None:
    for kind in ("hypha_of", "related", "supersedes", "contradicts"):
        for swap in (False, True):
            made = c.make("link_proposal", seed)
            row, page = await c.run(proposal_id=str(made), kind=kind, swap=swap)
            assert page["kind"] in row
            _link_is_as_said(c, row, kind)


@_effect("garden.link_proposals.reject")
async def _reject_link(c: _Case, seed: uuid.UUID) -> None:
    made = c.make("link_proposal", seed)
    row, _ = await c.run(proposal_id=str(made))
    assert c.one("SELECT status FROM link_proposal WHERE id = :i", i=made) == "rejected"
    assert c.rows("SELECT 1 FROM note_note_link WHERE org_id = :o", o=c.o.org) == []
    c.after(row, "Reject a proposed link", "Mosses", "Lichens")


@_effect("kg.review.approve")
async def _approve_fact(c: _Case, seed: uuid.UUID) -> None:
    fact = _proposed_fact(c, seed)
    row, _ = await c.run(edge_id=str(fact))
    assert c.one(_FACT, n=fact) == "approved"
    c.after(row, "Approve a proposed fact", "Alice", "member_of", "Globex")


@_effect("kg.review.reject")
async def _reject_fact(c: _Case, seed: uuid.UUID) -> None:
    fact = _proposed_fact(c, seed)
    await c.run(edge_id=str(fact))
    assert c.one(_FACT, n=fact) == "rejected"


@_effect("notes.gdpr_erase")
async def _erase(c: _Case, seed: uuid.UUID) -> None:
    note = c.make("notes", seed)
    row, _ = await c.run(note_id=str(note))
    assert c.rows("SELECT 1 FROM notes WHERE id = :n AND title = 'Field notes'", n=note) == []
    c.after(row, "Field notes")


@_effect("garden.proposals.decide")
async def _decide_proposal(c: _Case, seed: uuid.UUID) -> None:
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
        assert c.one(_NOTE, n=note) == note_state
        fact = _proposed_fact(c, seed)
        # A kind of link says nothing about a fact, and is not said.
        row, page = await c.run(kind="fact", id=str(fact), verdict=verdict, link_kind="hypha_of")
        assert c.one(_FACT, n=fact) == fact_state
        assert "link_kind" not in page and "hypha" not in row and "ifa di" not in row
    made = c.make("link_proposal", seed)
    row, page = await c.run(kind="link", id=str(made), verdict="decline", link_kind="hypha_of")
    assert c.rows("SELECT 1 FROM note_note_link WHERE org_id = :o", o=c.o.org) == []
    assert "link_kind" not in page and "hypha" not in row and "ifa di" not in row
    for kind in ("hypha_of", "related", "supersedes", "contradicts"):
        made = c.make("link_proposal", seed)
        row, _ = await c.run(kind="link", id=str(made), verdict="accept", link_kind=kind)
        _link_is_as_said(c, row, kind)


@_effect("garden.proposals.reopen")
async def _reopen(c: _Case, seed: uuid.UUID) -> None:
    note = _proposed_note(c, seed, "declined")
    await c.run(kind="synthesis", id=str(note))
    assert c.one(_NOTE, n=note) == "proposed"
    fact = c.make("kg_edge", seed)
    c.write("UPDATE kg_edge SET review_state = 'approved' WHERE id = :n", n=fact)
    _row, _ = await c.run(kind="fact", id=str(fact))
    assert c.one(_FACT, n=fact) == "proposed"
    made = c.make("link_proposal", seed)
    await c.person("garden.link_proposals.accept", {"proposal_id": str(made), "kind": "related"})
    await c.run(kind="link", id=str(made))
    assert c.rows("SELECT 1 FROM note_note_link WHERE org_id = :o", o=c.o.org) == []
    assert c.one("SELECT status FROM link_proposal WHERE id = :i", i=made) == "proposed"


# ----- sessions, suggestions, time --------------------------------------------


@_effect("sessions.mute")
async def _mute(c: _Case, seed: uuid.UUID) -> None:
    """Lifting the silence read "it alerts you again", which the level of
    alerts may still prevent."""
    made = c.make("agent_sessions", seed)
    for muted in (True, False):
        await c.run(session_id=str(made), muted=muted)
        found = c.rows("SELECT 1 FROM agent_session_mutes WHERE session_id = :s", s=made)
        assert bool(found) is muted


@_effect("sessions.set_alerts")
async def _alerts(c: _Case, seed: uuid.UUID) -> None:
    for level in ("all", "blocked", "none"):
        await c.run(level=level)
        stored = c.one("SELECT level FROM session_alert_prefs WHERE user_id = :u", u=c.o.user)
        assert stored == level


@_effect("agents.order_write")
async def _order(c: _Case, task: uuid.UUID) -> None:
    machine = c.make(lambda w: w.machine(), task)
    for mode, worktree in (
        ("read_only", True),
        ("ask", False),
        ("edit", True),
        ("never_ask", True),
    ):
        row, _ = await c.run(
            machine_id=str(machine),
            project="website",
            task_id=str(task),
            instruction=f"Port the footer, {mode}",
            service="claude_code",
            model="alpha",
            mode=mode,
            worktree=worktree,
        )
        stored = c.one(
            "SELECT state, task_id, project, service, model, worktree FROM agent_orders "
            "WHERE machine_id = :m AND mode = :o AND instruction = :i",
            m=machine,
            o=mode,
            i=f"Port the footer, {mode}",
        )
        assert tuple(stored) == ("queued", task, "website", "claude_code", "alpha", worktree)
        c.after(row, "Start an agent on one of your machines", "workbench")


@_effect("agents.order_withdraw")
async def _withdraw(c: _Case, seed: uuid.UUID) -> None:
    made = c.make("agent_orders", seed)
    row, _ = await c.run(order_id=str(made))
    assert c.one("SELECT state FROM agent_orders WHERE id = :i", i=made) == "withdrawn"
    c.after(row, "Take back an order to start an agent", "website")


async def _stopped(c: _Case, seed: uuid.UUID, **params: Any) -> list[str]:
    """The machine's session, another of the person's, and what each was
    asked: only a stop of everything reaches the second."""
    here, there = c.make("agent_sessions", seed), c.make("agent_sessions", seed)
    c.write("UPDATE agent_sessions SET reported_by = 'orchestrator' WHERE id = :i", i=here)
    c.write("UPDATE agent_sessions SET accepts_messages = true WHERE id = :i", i=there)
    if "machine_id" in params:
        c.write(
            "UPDATE agent_sessions s SET opened_by_token_id = m.token_id, machine = m.name "
            "FROM agent_machines m WHERE m.id = :m AND s.id = :i",
            m=uuid.UUID(params["machine_id"]),
            i=here,
        )
    await c.run(**params)
    return [
        "here" if r[0] == here else "there"
        for r in c.rows(
            "SELECT session_id FROM agent_session_messages WHERE kind = 'close' "
            "AND session_id IN (:a, :b)",
            a=here,
            b=there,
        )
    ]


@_effect("agents.machine_stop")
async def _stop_machine(c: _Case, seed: uuid.UUID) -> None:
    machine = c.make("agent_machines", seed)
    assert await _stopped(c, seed, machine_id=str(machine)) == ["here"]


@_effect("agents.stop_all")
async def _stop_all(c: _Case, seed: uuid.UUID) -> None:
    assert sorted(await _stopped(c, seed)) == ["here", "there"]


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
    c.after(row, "Accept a suggested change to a text", "“short form”")


@_effect("annotations.suggestion.reject")
async def _reject_suggestion(c: _Case, task: uuid.UUID) -> None:
    made = await _suggest(c, task)
    row, _ = await c.run(annotation_id=str(made), expected_version=1)
    assert c.one("SELECT description FROM tasks WHERE id = :t", t=task) == "use the long form"
    assert c.one("SELECT status FROM comments WHERE id = :i", i=made) == "rejected"
    c.after(row, "Reject a suggested change to a text", "“short form”")


@_effect("time.entry.update")
async def _entry(c: _Case, seed: uuid.UUID) -> None:
    """The money first: moving an entry prices and bills it as the task it
    goes to, and saying again that it is billed prices it anew. The Italian
    row said "with its rate" of an entry that went from 100 to 40 an hour,
    and nothing said the second (verification of 8028822e)."""
    entry = c.make("time_entries", seed)
    client = c.one(
        "SELECT t.id FROM task_tags x JOIN tags t ON t.id = x.tag_id "
        "WHERE x.task_id = :t AND t.kind = 'client'",
        t=seed,
    )

    def live_rate(rate: int) -> None:
        c.write("UPDATE client_profile SET hourly_rate = :r WHERE tag_id = :c", r=rate, c=client)

    async def correct(**change: Any) -> tuple[str, dict[str, str]]:
        version = _version(c, "time_entries", entry)
        return await c.run(entry_id=str(entry), expected_version=version, **change)

    def now(column: str) -> Any:
        return c.one(f"SELECT {column} FROM time_entries WHERE id = :e", e=entry)  # noqa: S608 (this file's)

    def rate_is_as_said(row: str, before: str) -> None:
        said = c.t("{after} EUR (it was {before} EUR)")
        c.after(row, c.arg("Hourly rate", said.format(after=now("rate_snapshot"), before=before)))

    c.write("UPDATE time_entries SET rate_snapshot = 100, billable = true WHERE id = :e", e=entry)
    live_rate(40)
    before = str(now("rate_snapshot"))
    row, _ = await correct(memo="wrote the tests")
    c.after(row, c.arg("Memo", f"“{now('memo')}”"))
    assert str(now("rate_snapshot")) == before and c.t("Hourly rate") not in row

    row, _ = await correct(billable=True)
    assert now("billable") is True and now("rate_snapshot") == 40
    c.after(row, c.arg("Billing", c.t("to be billed, at the rate its task has now")))
    rate_is_as_said(row, before)
    row, page = await correct(billable=False)
    assert now("billable") is False
    assert page["billable"] == c.t("not to be billed") and "EUR" not in row

    for billable, said in (
        (False, "not to be billed, as for that task"),
        (True, "to be billed, as for that task"),
    ):
        before = str(now("rate_snapshot"))
        live_rate(55 if billable else 50)
        task = await _titled(c.o, "Another client")
        c.write("UPDATE tasks SET billable = :b WHERE id = :t", b=billable, t=task)
        row, page = await correct(task_id=str(task))
        assert (now("task_id"), now("billable")) == (task, billable)
        assert now("rate_snapshot") == (55 if billable else 50)
        assert page["billable"] == c.t(said)
        c.after(row, c.arg("Billing", c.t(said)))
        moved = c.arg("Moved, and priced at that task's rate, to", "“Another client”")
        c.after(row, moved, f"@{str(now('task_id'))[:8]}")
        if billable:
            rate_is_as_said(row, before)
        else:
            assert "EUR" not in row
    live_rate(0)
    before = str(now("rate_snapshot"))
    row, _ = await correct(task_id=str(seed), billable=True)
    assert (now("task_id"), now("billable")) == (seed, True)
    c.after(row, c.arg("Billing", c.t("to be billed")))
    none = c.t("none (it was {before} EUR)").format(before=before)
    c.after(row, c.arg("Hourly rate", none))

    note = c.make("notes", seed)
    c.write(
        "INSERT INTO note_task_link (id, org_id, note_id, task_id, kind) "
        "VALUES (gen_random_uuid(), :o, :n, :t, 'subject')",
        o=c.o.org,
        n=note,
        t=seed,
    )
    row, _ = await correct(note_id=str(note))
    c.after(row, "Its work note", f"@{str(now('note_id'))[:8]}")
    row, _ = await correct(clear_note_id=True)
    assert now("note_id") is None
    c.after(row, c.arg("Its work note", c.t("unlinked")))

    # An hour with a pause in it counts 40 minutes; the interval corrected
    # counts them all.
    c.write("UPDATE time_entries SET duration_seconds = 2400 WHERE id = :e", e=entry)
    row, _ = await correct(started_at="2026-12-01T09:30:00", ended_at="2026-12-01T10:45:00Z")
    start, end = (now(k).astimezone(dt.UTC) for k in ("started_at", "ended_at"))
    c.after(row, c.arg("Start", f"{start:%Y-%m-%d %H:%M} (UTC)"))
    c.after(row, c.arg("End", f"{end:%Y-%m-%d %H:%M} (UTC)"))
    counted = dt.timedelta(seconds=now("duration_seconds"))
    assert counted == end - start
    said = c.t("{after} (it was {before})").format(after=counted, before="0:40:00")
    c.after(row, c.arg("Time counted", said))

    # A timer paused with an hour counted, closed at an end four hours after
    # its start: the pauses are billed too. Seen failing on 79a2cea3,
    # 2026-12-22, in both languages: the row said only the end, and the
    # entry went from 1:00:00 to 4:00:00.
    c.write(
        "UPDATE time_entries SET started_at = '2026-12-01T08:00:00Z', ended_at = NULL, "
        "duration_seconds = NULL, accumulated_seconds = 3600, resumed_at = NULL WHERE id = :e",
        e=entry,
    )
    row, _ = await correct(ended_at="2026-12-01T12:00:00Z")
    assert now("duration_seconds") == 4 * 3600
    said = c.t("{after} (it was {before})").format(after="4:00:00", before="1:00:00")
    c.after(row, c.arg("Time counted", said))

    # A timer running for half an hour on top of an hour banked, its start
    # corrected to two hours ago: the banked hour is dropped and it runs from
    # the new start. Seen failing on 79a2cea3, 2026-12-22, in both
    # languages: nothing about the time counted.
    c.write(
        "UPDATE time_entries SET ended_at = NULL, duration_seconds = NULL, "
        "accumulated_seconds = 3600, resumed_at = now() - interval '30 minutes' WHERE id = :e",
        e=entry,
    )
    start = dt.datetime.now(dt.UTC).replace(microsecond=0) - dt.timedelta(hours=2)
    row, _ = await correct(started_at=start.isoformat())
    assert (now("accumulated_seconds"), now("resumed_at"), now("ended_at")) == (0, start, None)
    told = row.partition(f"{c.t('Time counted')}: ")[2]
    running = c.t("{after} and running (it was {before})")
    # The seconds tick between the proposal and these lines.
    pattern = (
        re.escape(running).replace(r"\{after\}", r"2:00:0\d").replace(r"\{before\}", r"1:30:0\d")
    )
    assert re.match(pattern, told), row


async def test_the_rates_are_the_owners(_embedder: None) -> None:
    """A member asked about an entry of theirs reads that it is priced anew
    and no rate."""
    o = await _org()
    engine = sa.create_engine(os.environ["MYCELIUM_DATABASE_URL_SYNC"])
    try:
        case = _Case(o, "time.entry.update", engine, "en")
        seed = await _titled(o, "seed")
        entry = case.make("time_entries", seed)
        case.write("UPDATE time_entries SET rate_snapshot = 100 WHERE id = :e", e=entry)
        case.write("UPDATE client_profile SET hourly_rate = 40 WHERE org_id = :o", o=o.org)
        case.write("UPDATE memberships SET role = 'member' WHERE user_id = :u", u=o.user)
        version = _version(case, "time_entries", entry)
        row, page = await case.run(entry_id=str(entry), expected_version=version, billable=True)
    finally:
        engine.dispose()
    assert "at the rate its task has now" in row
    assert "EUR" not in row and "hourly_rate" not in page


@_effect("time.entry.delete")
async def _delete_entry(c: _Case, seed: uuid.UUID) -> None:
    entry = c.make("time_entries", seed)
    row, _ = await c.run(entry_id=str(entry))
    assert c.rows("SELECT 1 FROM time_entries WHERE id = :e", e=entry) == []
    c.after(row, "Delete a time entry", "Bill the client")


async def test_an_entry_says_only_what_its_correction_does(_embedder: None) -> None:
    """An entry the person may not read is said with no money and no time
    of its own. What an open timer counts is compared in ``_entry``: this
    test said such a timer "has no time counted to compare", which is false
    once it has been paused (verification of 79a2cea3)."""
    o, other = await _org(), await _org()
    engine = sa.create_engine(os.environ["MYCELIUM_DATABASE_URL_SYNC"])
    try:
        case = _Case(o, "time.entry.update", engine, "en")
        seed = await _titled(o, "seed")
        entry = case.make("time_entries", seed)
        case.write("UPDATE client_profile SET hourly_rate = 40 WHERE org_id = :o", o=o.org)
        case.write(
            "UPDATE time_entries SET ended_at = NULL, duration_seconds = NULL, "
            "accumulated_seconds = 3600, resumed_at = NULL, rate_snapshot = 100 WHERE id = :e",
            e=entry,
        )
        case.write("UPDATE memberships SET role = 'member' WHERE user_id = :u", u=o.user)
        case.write("UPDATE time_entries SET user_id = :u WHERE id = :e", u=other.user, e=entry)
        change = {"billable": True, "ended_at": "2026-12-01T10:00:00Z"}
        version = _version(case, "time_entries", entry)
        params = {"entry_id": str(entry), "expected_version": version, **change}
        asked = str(await _propose(o, "time.entry.update", params))
        shown = await case.person("decisions.show", {"decision_id": asked})
    finally:
        engine.dispose()
    said = str(shown)
    assert "Time counted" not in said and "EUR" not in said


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
    "person_decision": "closing it takes a person's decision",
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
    kept = said.split(f"; {c.t('removed')}: ")[0]
    states = kept.split("; ")
    assert len(states) == len(stored), said
    for s, words in zip(stored, states, strict=True):
        assert words.startswith(f"“{s.name}” ("), words
        told = words.partition(" (")[2].removesuffix(")").split(", ")
        assert c.t("position {n}").format(n=s.ord) in told, words
        for flag, (yes, no) in _FLAGS.items():
            assert c.t(yes if getattr(s, flag) else no) in told, (flag, words)
        assert (c.t(_EVIDENCE[s.close_evidence]) in told) is s.closes_work, words
        if s.description:
            assert f"{c.t('described as')} “{s.description}”" in told, words
        else:
            assert c.t("described as") not in words, words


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
    c.after(row, c.arg("Name", "“Editorial”"))
    c.after(row, c.arg("Description", f"“{about}”"))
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
    c.after(row, "Change a workflow", "Editorial", c.arg("Name", f"“{stored[0]}”"))
    c.after(row, c.arg("States", c.t("on the request's page")))
    c.after(row, c.arg("Transitions", c.t("on the request's page")))
    c.after(row, c.arg("Description", f"“{stored[1]}”"))
    _states_are_as_said(c, wf, page["states"])
    _transitions_are_as_said(c, wf, page["transitions"])
    # The state it left out, and the description it cleared.
    assert page["states"].endswith(f"; {c.t('removed')}: “dropped”"), page["states"]
    assert f"{c.t('now')} “queued”" in page["states"] and c.t("no description") in page["states"]

    states = [{"id": ids["queued"], "name": "waiting", "is_initial": True, "is_terminal": True}]
    states[0] |= {"awaits_start": True, "closes_work": False}
    row, page = await c.run(
        workflow_id=str(wf), name="Press", states=states, transitions=[], description=None
    )
    assert c.one("SELECT description FROM workflow_defs WHERE id = :w", w=wf) is None
    c.after(row, c.arg("Description", c.t("none")))
    assert page["transitions"] == c.t("empty")
    _states_are_as_said(c, wf, page["states"])


@_effect("workflows.delete")
async def _delete_workflow(c: _Case, seed: uuid.UUID) -> None:
    wf = c.make("workflow_defs", seed)
    row, _ = await c.run(workflow_id=str(wf))
    assert c.rows("SELECT 1 FROM workflow_defs WHERE id = :w", w=wf) == []
    c.after(row, "Delete a workflow", "Review")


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
    c.after(row, "Make a workflow the default", f"“{name}”")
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
    c.after(row, "Change a project's workflow", c.arg("Its workflow", "“Press”"), str(stored)[:8])
    row, _ = await c.run(project_tag_id=str(project), expected_version=version, workflow_id=None)
    assert c.one(held, p=project)[0] is None
    c.after(row, c.arg("Its workflow", c.t("the workspace's default one")))


def _seed_release(c: _Case, seed: uuid.UUID, body: bytes) -> tuple[uuid.UUID, str]:
    import hashlib

    with c.engine.begin() as conn:
        w = _World(conn, c.o, seed)
        digest = hashlib.sha256(body).hexdigest()
        rid = w.add(
            "method_releases",
            person_id=c.o.user,
            project_id=w.project(),
            declared_version="1.0.0",
            declared_commit="abcdef012345" + "0" * 28,
            manifest=body,
            manifest_sha256=digest,
            file_count=0,
            byte_count=0,
        )
    return rid, digest


@_effect("methods.activate")
async def _activate_methods(c: _Case, seed: uuid.UUID) -> None:
    r1, d1 = _seed_release(c, seed, b'{"files":[]}')
    r2, d2 = _seed_release(c, seed, b'{ "files": [] }')
    row, _ = await c.run(release_id=str(r1), manifest_sha256=d1, replaces=None)
    a1 = c.one(
        "SELECT id FROM method_activations WHERE release_id = :r AND ended_at IS NULL",
        r=r1,
    )
    c.after(row, "Give your sessions and machines a release of your methods", "1.0.0")
    row2, _ = await c.run(release_id=str(r2), manifest_sha256=d2, replaces=str(a1))
    assert c.one("SELECT end_reason FROM method_activations WHERE id = :a", a=a1) == "replaced"
    assert (
        c.one(
            "SELECT release_id FROM method_activations WHERE person_id = :u AND ended_at IS NULL",
            u=c.o.user,
        )
        == r2
    )
    c.after(row2, "Give your sessions and machines a release of your methods", "1.0.0")


@_effect("methods.stop")
async def _stop_methods(c: _Case, seed: uuid.UUID) -> None:
    r1, _ = _seed_release(c, seed, b'{"files":[]}')
    with c.engine.begin() as conn:
        w = _World(conn, c.o, seed)
        aid = w.add("method_activations", release_id=r1, person_id=c.o.user)
    row, _ = await c.run(activation_id=str(aid))
    assert c.one("SELECT end_reason FROM method_activations WHERE id = :a", a=aid) == "stopped"
    c.after(row, "Stop your methods", "1.0.0")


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
            # Both ill-formed, a state that checks and ends, and a dead end:
            # the cause is named, not what follows from it.
            "workflows.create",
            {
                "name": "w",
                "states": [
                    {"name": "a", "is_initial": True},
                    {"name": "b", "closes_work": True, "checks_work": True},
                ],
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
