"""An act reserved to a person, written down for the person to run (task
6568cd4d, docs/adr/0066; one executor for every request since task
564847f4, docs/adr/0122).

An MCP caller may be a person asking through a model or an agent on its
own, and the server cannot tell them apart. So an act reserved to a person,
asked for by anyone but the person in their own session, is not done: it is
written down as an option of a decision request, with the operation, its
arguments as they will run and their digest, and the state of every object
it touches. When the person picks that option, :func:`run` runs it as the
person's act, after checking that it is still the act they were shown:

- arguments other than the ones written down (their digest) are refused;
- an object the act touches that changed since it was written down is
  refused;
- what the act settles from things it does not touch, a client's rate and
  whether it is billed (:class:`Term`), is sent back as the person read it,
  and refused if it is no longer so (task 7b159e99);
- the person may change only the arguments the option declares editable,
  never one that names an object the act touches, so the objects checked
  are the objects acted on.

This is the only place an act written down for a person runs: a
confirmation proposed over MCP and an act offered by an escalation's
question both reach it (``decision_requests.answer``).

What it does not cover: the state compared is the objects' version, or a
hash of the row where a table keeps none; a change to anything else is seen
only where a :class:`Term` states it. The terms are those of the arguments as
proposed: a person who edits one that prices the act chose it themselves.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from pydantic import BaseModel
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core import operations as ops
from mycelium_core.errors import ConflictError, DomainError
from mycelium_core.i18n import MessageCode, render
from mycelium_core.mcp_scopes import HUMAN_ONLY
from mycelium_core.models.base import Base
from mycelium_core.models.task import Task
from mycelium_core.models.time_entry import TimeEntry
from mycelium_core.models.user import User
from mycelium_core.services import act_words, economics, link_ends, methods, workflow
from mycelium_core.services.act_words import Reader
from mycelium_core.services.entry_terms import corrected, counted, rate_of
from mycelium_core.services.shown_text import Said, clean, compose, joined, plain, quote, separated


def _cut(expr: str, limit: int = 200) -> str:
    return (
        f"CASE WHEN length({expr}) > {limit} THEN left({expr}, {limit}) || '\u2026' ELSE {expr} END"
    )


@dataclass(frozen=True, slots=True)
class _Name:
    """What a person knows an object of one table by. ``parts``: SQL texts,
    each written by somebody and so each quoted on its own; a null one is
    left out. ``cites``: for a part that names another task or note, the SQL
    of its id, or ``NULL``."""

    parts: tuple[str, ...]
    between: str = " \u00b7 "
    cites: tuple[str, ...] = ()


# Every table and column below is written in this module, none comes from a
# caller: what the S608 suppressions here rest on. The ids are bound.
def _title_of(table: str, column: str) -> str:
    cut = _cut("x.title", 80)
    return f"(SELECT {cut} FROM {table} x WHERE x.id = {column})"  # noqa: S608 (literals, above)


def _entity(column: str) -> str:
    cut = _cut("x.name", 80)
    return f"(SELECT {cut} FROM kg_entity x WHERE x.id = {column})"  # noqa: S608 (literals, above)


#: The name of an object, for every table a target of an act names: a table
#: missing here fails core/tests/test_act_rows_differ.py. The short id is not
#: part of it: :func:`objects` gives one to every kind.
_NAMES: dict[str, _Name] = {
    "tasks": _Name((_cut("t.title"),)),
    "notes": _Name((_cut("t.title"),)),
    "workflow_defs": _Name((_cut("t.name"),)),
    "workflow_states": _Name((_cut("t.name"),)),
    "tags": _Name((_cut("t.name"),)),
    "comments": _Name((_cut("coalesce(t.proposed_text, t.body)"),)),
    # An entry often has no memo: the task it is on is what tells it.
    "time_entries": _Name(
        (
            _cut("nullif(t.memo, '')"),
            _title_of("tasks", "t.task_id"),
            "to_char(t.started_at AT TIME ZONE :zone, 'YYYY-MM-DD HH24:MI')",
        ),
        cites=("NULL", "t.task_id", "NULL"),
    ),
    # The reason and the first of the tasks it is about: reasons repeat.
    "person_decisions": _Name(
        (
            _cut("t.reason"),
            f"(SELECT {_cut('x.title', 80)} FROM person_decision_tasks d "  # noqa: S608 (above)
            "JOIN tasks x ON x.id = d.task_id WHERE d.decision_id = t.id "
            "ORDER BY x.id::text LIMIT 1)",
        ),
        cites=(
            "NULL",
            "(SELECT min(d.task_id::text) FROM person_decision_tasks d WHERE d.decision_id = t.id)",
        ),
    ),
    "kg_edge": _Name((_entity("t.subject_id"), "t.predicate", _entity("t.object_id")), " "),
    # No arrow: which note ends up under which is the link's kind to say.
    "link_proposal": _Name(
        (_title_of("notes", "t.source_note_id"), _title_of("notes", "t.target_note_id")),
        " + ",
        ("t.source_note_id", "t.target_note_id"),
    ),
    "task_dependencies": _Name(
        (_title_of("tasks", "t.predecessor_id"), _title_of("tasks", "t.successor_id")),
        " \u2192 ",
        ("t.predecessor_id", "t.successor_id"),
    ),
    "delegated_decision": _Name(("t.kind", "t.verdict", _cut("t.reason"))),
    "body_reference": _Name(
        (
            "t.token",
            _cut("t.quote_exact", 80),
            "(SELECT coalesce("  # noqa: S608 (literals, above)
            f"{_title_of('tasks', 's.task_id')}, "
            f"(SELECT {_cut('x.title', 80)} FROM note_part p JOIN notes x ON x.id = p.note_id "
            "WHERE p.id = s.note_part_id)) "
            "FROM body_reference_source s WHERE s.id = t.source_id)",
        )
    ),
    "agent_machines": _Name((_cut("t.name"),)),
    # Never its instruction: this name is read wherever the act is.
    "agent_orders": _Name(
        (
            _title_of("tasks", "t.task_id"),
            "t.project",
            "(SELECT x.name FROM agent_machines x WHERE x.id = t.machine_id)",
            "t.service",
        ),
        cites=("t.task_id", "NULL", "NULL", "NULL"),
    ),
    "method_releases": _Name((_cut("t.declared_version"), "left(t.declared_commit, 12)")),
    "method_activations": _Name(
        tuple(
            f"(SELECT {column} FROM method_releases x WHERE x.id = t.release_id)"  # noqa: S608 (above)
            for column in (_cut("x.declared_version"), "left(x.declared_commit, 12)")
        )
    ),
    "agent_sessions": _Name(
        (_cut("t.title"), "coalesce(t.agent_name, t.agent)", "t.project", "t.machine")
    ),
}

#: Tables whose objects a person cites by the first eight hex digits of the
#: id after an @ (docs/adr/0096).
_CITED = frozenset({"tasks", "notes"})


def canonical(params: dict[str, Any]) -> str:
    """The JSON a digest is taken of: one spelling for one set of arguments."""
    return json.dumps(params, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def digest(params: dict[str, Any]) -> str:
    return hashlib.sha256(canonical(params).encode()).hexdigest()


def _ids(params: dict[str, Any], field: str) -> list[str]:
    return sorted(_in_order(params, field))


def _in_order(params: dict[str, Any], field: str) -> list[str]:
    """The ids at ``field`` in ``params``, once each and as given (an act
    that records an order shows it): an argument, or a path into one
    (``states.id``, ``closes.task_id``), through lists; an id not given is
    none."""
    values: list[Any] = [params]
    for key in field.split("."):
        values = [
            v.get(key)
            for item in values
            for v in (item if isinstance(item, list) else [item])
            if isinstance(v, dict)
        ]
    flat = [x for v in values for x in (v if isinstance(v, list) else [v])]
    return list(dict.fromkeys(str(x) for x in flat if x is not None))


def _table(target: ops.Target, params: dict[str, Any]) -> str:
    if isinstance(target.table, str):
        table = target.table
    else:
        table = target.table[str(params[str(target.by)])]
    if table not in Base.metadata.tables:
        raise ValueError(f"target table {table!r} is not a known table")
    return table


async def state(
    session: AsyncSession, op: ops.Operation, params: dict[str, Any]
) -> list[dict[str, Any]]:
    """The state of every object ``op`` would touch with ``params``: its
    ``version`` where the table keeps one, else a hash of the whole row. An
    object that is gone, or not visible to this session, has state None."""
    out: list[dict[str, Any]] = []
    for target in op.targets:
        ids = _ids(params, target.field)
        if not ids:
            continue
        table = _table(target, params)
        expr = (
            "t.version::text"
            if "version" in Base.metadata.tables[table].c
            else "md5(row_to_json(t)::text)"
        )
        rows = (
            await session.execute(
                # The table is a declaration's, checked against the schema in
                # ``_table``; the ids are bound.
                text(f"SELECT t.id::text, {expr} FROM {table} t WHERE t.id = ANY(:ids)"),  # noqa: S608
                {"ids": [uuid.UUID(i) for i in ids]},
            )
        ).all()
        found = {r[0]: r[1] for r in rows}
        out.extend({"table": table, "id": i, "state": found.get(i)} for i in ids)
    return out


def _invalid_act(reason: str) -> DomainError:
    return DomainError(MessageCode.DECISION_ACT_INVALID, reason=reason)


def _target_fields(op: ops.Operation) -> set[str]:
    return {t.field.partition(".")[0] for t in op.targets} | {
        str(t.by) for t in op.targets if t.by is not None
    }


async def write_down(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    person_id: uuid.UUID,
    operation: str,
    params: BaseModel | dict[str, Any],
    editable: Sequence[str] = (),
    check_state: bool = True,
) -> dict[str, Any]:
    """The act as an option carries it: the operation, which must be one
    reserved to a person; its arguments validated and dumped by the
    operation; their digest; the fields the person may change; and the state
    of every object it touches now. An act that would be refused to
    ``person_id`` as things are now is refused here (``Operation.admit``):
    asked only where a tool proposes an act, one offered by an escalation's
    option was written down whatever it was (task 7b159e99). ``check_state``
    False, the server's own question, compares and asks neither."""
    try:
        op = ops.get(operation)
    except KeyError:
        raise _invalid_act("operation_unknown") from None
    if op.access is not HUMAN_ONLY:
        raise _invalid_act("operation_not_a_persons")
    parsed = params if isinstance(params, BaseModel) else op.parse(params)
    raw = parsed.model_dump(mode="json")
    fields = list(dict.fromkeys(editable))
    if any(f not in op.params.model_fields for f in fields):
        raise _invalid_act("editable_unknown")
    if set(fields) & _target_fields(op):
        raise _invalid_act("editable_names_a_target")
    if check_state and op.admit is not None:
        await op.admit(ops.OpCtx(session=session, org_id=org_id, actor_id=person_id), parsed)
    return {
        "operation": op.id,
        "params": raw,
        "params_digest": digest(raw),
        "editable": fields,
        # None: written by the server for its own question, not compared.
        "targets": await state(session, op, raw) if check_state else None,
    }


async def run(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    act: dict[str, Any],
    edited: dict[str, Any] | None = None,
    read: Mapping[str, str] | None = None,
) -> tuple[dict[str, Any], Any]:
    """Run the act written down in ``act`` as ``actor_id``'s, if it is still
    the act they were shown: the same arguments on objects in the same
    state and on the same terms (``read``, by name, as :func:`terms` gave
    them), with only its editable fields changed. Returns the arguments it
    ran with and what the operation answered, dumped."""
    if digest(act["params"]) != act["params_digest"]:
        raise ConflictError(MessageCode.DECISION_ARGUMENTS_CHANGED)
    edited = edited or {}
    if set(edited) - set(act.get("editable") or ()):
        raise ConflictError(MessageCode.DECISION_ARGUMENTS_CHANGED)
    op = ops.get(act["operation"])
    params = {**act["params"], **edited}
    now = await state(session, op, params) if act["targets"] is not None else None
    if now is not None and now != act["targets"]:
        changed = next(
            (b for a, b in zip(act["targets"], now, strict=False) if a != b),
            now[0] if now else {"table": "?", "id": "?"},
        )
        raise ConflictError(
            MessageCode.DECISION_TARGET_CHANGED, table=changed["table"], id=changed["id"]
        )
    await _refuse_other_terms(session, op, act["params"], actor_id, read or {})
    args = op.parse(params)
    result = await op(ops.OpCtx(session=session, org_id=org_id, actor_id=actor_id), args)
    return args.model_dump(mode="json"), op.dump(result)


@dataclass(frozen=True, slots=True)
class Field:
    name: str
    label: str
    #: What the argument will be, in the person's words; empty for one naming
    #: objects.
    said: list[Said]
    objects: list[tuple[str, list[Said]]]
    #: The value as the operation takes it, for an input to start from.
    raw: str | None = None
    #: Every value of a closed set, with its words, for the person to pick.
    choices: list[tuple[str, str]] = field(default_factory=list)
    #: The act removes this value: the argument is null and the operation
    #: declares that a null clears it (``tasks.set_budget``: no limit).
    unset: bool = False

    @property
    def value(self) -> str | None:
        return plain(self.said) if self.said else None


# ----- what the person reads ------------------------------------------------


async def _read_names(
    session: AsyncSession, table: str, ids: list[str], zone: str
) -> dict[str, list[tuple[str | None, str | None]]]:
    """Per object found, each part of its name with the id it cites, as
    stored."""
    name = _NAMES.get(table)
    if name is None or not ids:
        return {}
    cites = name.cites or ("NULL",) * len(name.parts)
    parts = ", ".join(f"({p})::text" for p in name.parts)
    cited = ", ".join(f"({c})::text" for c in cites)
    rows = (
        await session.execute(
            # The table and the expressions are this module's; the ids are bound.
            text(
                f"SELECT t.id::text, ARRAY[{parts}], ARRAY[{cited}] "  # noqa: S608
                f"FROM {table} t WHERE t.id = ANY(:ids)"
            ),
            {"ids": [uuid.UUID(i) for i in ids]} | ({"zone": zone} if ":zone" in parts else {}),
        )
    ).all()
    return {r[0]: list(zip(r[1], r[2], strict=True)) for r in rows}


async def _labels(
    session: AsyncSession, table: str, ids: list[str], zone: str
) -> dict[str, list[Said]]:
    """The name alone, for the page, which gives it a place of its own beside
    the id: between quotation marks only where it is made of several."""
    out: dict[str, list[Said]] = {}
    for i, parts in (await _read_names(session, table, ids, zone)).items():
        texts = [p for p, _ in parts if p is not None and clean(p)]
        out[i] = (
            [Said(clean(texts[0]), theirs=True)]
            if len(texts) == 1
            else separated((quote(p) for p in texts), _NAMES[table].between)
        )
    return out


def _named(table: str, object_id: str, parts: list[tuple[str | None, str | None]]) -> list[Said]:
    """One object in a sentence: each part of its name between quotation
    marks it cannot contain (``shown_text``), and always its short id, so two
    objects of any kind read apart whatever they are called."""
    words: list[list[Said]] = []
    for value, cites in parts:
        cited = [Said(f"(@{cites[:8]})")] if cites else []
        if value is not None or cited:
            words.append(separated(filter(None, (quote(value) if value else [], cited)), " "))
    short = f"@{object_id[:8]}" if table in _CITED else object_id[:8]
    if not words:
        return [Said(short)]
    return joined([*separated(words, _NAMES[table].between), Said(f" ({short})")])


async def _objects(
    session: AsyncSession, target: ops.Target, params: dict[str, Any], zone: str
) -> list[list[Said]]:
    ids = _in_order(params, target.field)
    if not ids:
        return []
    table = _table(target, params)
    found = await _read_names(session, table, ids, zone)
    return [_named(table, i, found.get(i, [])) for i in ids]


async def _said_items(
    session: AsyncSession, op: ops.Operation, name: str, given: list[dict[str, Any]], who: Reader
) -> list[Said]:
    """Each item of ``name`` in its sentence (``act_words.ITEMS_SAID``), the
    objects its ids point at named as the act's objects are."""
    code = MessageCode(f"act_value.{op.id}.{name}.item")
    inner = [t for t in op.targets if t.field.startswith(f"{name}.")]
    found = {
        t.field: await _read_names(
            session, _table(t, {}), _in_order({name: given}, t.field), who.zone
        )
        for t in inner
    }
    said: list[list[Said]] = []
    for item in given:
        named: dict[str, list[Said]] = {}
        for t in inner:
            key = t.field.partition(".")[2]
            i = str(item.get(key))
            named[key] = _named(_table(t, {}), i, found[t.field].get(i, []))
        said.append(compose(code, who.lang, **named))
    return separated(said, ", ")


async def objects(
    session: AsyncSession, operation: str, params: dict[str, Any], who: Reader
) -> list[list[Said]]:
    """What the act is on, as a person tells it from another: what they know
    it by, and its short id. Read from the first of the operation's targets
    (the others are arguments of the act, :func:`details`), so an act names
    what its arguments name and nothing the proposer wrote about it. An
    object gone, or not visible to this session, is its short id alone.

    Eight hex digits of a random id: two objects of one name read alike once
    in four billion pairs."""
    op = ops.get(operation)
    return await _objects(session, op.targets[0], params, who.zone) if op.targets else []


@dataclass(frozen=True)
class _Terms:
    """What correcting a time entry does to its money and its time."""

    billable: list[Said] | None
    #: name, label, sentence of each change no argument names.
    changes: list[tuple[str, str, list[Said]]]
    settled: list[Term]


@dataclass(frozen=True, slots=True)
class Term:
    """Something the act settles from what it does not touch, so that it may
    change between the reading and the answer. ``value`` reads the same in
    every language: it is what the person's client sends back."""

    name: str
    value: str
    label: str


type _Effect = tuple[str, str, list[Said]]


def _effect(name: str, label: MessageCode, said: MessageCode, lang: str, **counts: int) -> _Effect:
    return name, render(label, lang), [Said(render(said, lang, **counts))]


async def _of_activation(session: AsyncSession, params: dict[str, Any], lang: str) -> list[_Effect]:
    """Counts and nothing else: the request is kept, and the whole workspace
    reads it. What the files are is on the release's own page."""
    try:
        release = await methods.get(session, release_id=uuid.UUID(str(params["release_id"])))
        diff = await methods.diff(session, release, await methods.active_release(session))
    except DomainError:
        return []  # the act would be refused, and says so when it runs
    return [
        _effect(
            "methods_files",
            MessageCode.ACT_EFFECT_METHODS_FILES,
            MessageCode.ACT_EFFECT_METHODS_FILES_COUNT,
            lang,
            files=len(diff.files),
            executables=diff.executables,
        ),
        _effect(
            "methods_examples",
            MessageCode.ACT_EFFECT_METHODS_EXAMPLES,
            MessageCode.ACT_EFFECT_METHODS_EXAMPLES_COUNT,
            lang,
            examples=diff.examples,
            new=len(diff.new_examples),
        ),
    ]


async def _of_stopping(session: AsyncSession, params: dict[str, Any], lang: str) -> list[_Effect]:
    label, said = MessageCode.ACT_EFFECT_METHODS_STOP, MessageCode.ACT_EFFECT_METHODS_STOP_SAID
    return [_effect("methods_stop", label, said, lang)]


async def _of_erasing(session: AsyncSession, params: dict[str, Any], lang: str) -> list[_Effect]:
    held = await methods.holding(session, [uuid.UUID(str(params["note_id"]))])
    if not held.releases:
        return []
    return [
        _effect(
            "methods_withdrawn",
            MessageCode.ACT_EFFECT_METHODS_WITHDRAWN,
            MessageCode.ACT_EFFECT_METHODS_WITHDRAWN_COUNT,
            lang,
            releases=held.releases,
            active=held.active,
            others=held.of_others,
        )
    ]


#: What an act does that no argument of it says, by operation.
_EFFECTS: dict[str, Callable[[AsyncSession, dict[str, Any], str], Awaitable[list[_Effect]]]] = {
    "methods.activate": _of_activation,
    "methods.stop": _of_stopping,
    "notes.gdpr_erase": _of_erasing,
}


#: What a term says when there is no rate.
_NO_RATE = ""


async def _terms(
    session: AsyncSession,
    op: ops.Operation,
    params: dict[str, Any],
    who: Reader,
    *,
    figures: bool,
    hold: bool = False,
) -> _Terms:
    """From the columns the correction would write (``entry_terms``). An
    interval corrected counts the pauses it had, a move prices the entry
    anew, and so does saying again that it is billed: none is an argument.

    ``figures``: with the rates, for the person reading it now. They are the
    owner's to read (docs/adr/0100), so nobody else gets them, and the
    question, which is stored and sent, never has them. ``hold``: see
    ``entry_terms.rate_of``."""
    nothing = _Terms(None, [], [])
    if op.id in _EFFECTS:
        return _Terms(None, await _EFFECTS[op.id](session, params, who.lang), [])
    if op.id != "time.entry.update":
        return nothing
    entry = await session.get(TimeEntry, uuid.UUID(str(params["entry_id"])))
    if entry is None or who.user_id is None:
        return nothing
    grant = await economics.grant_if_reader(session, org_id=entry.org_id, actor_id=who.user_id)
    if grant is None and entry.user_id != who.user_id:
        return nothing  # answered as a missing one, see ``time_tracking.get_entry``
    given = op.parse(params)
    names = ("task_id", "billable", "started_at", "ended_at")
    change = {n: getattr(given, n) for n in names if getattr(given, n) is not None}
    try:
        after = await corrected(session, entry, change, hold=hold)
    except DomainError:
        return nothing  # the act would be refused, and says so when it runs
    lang, billable = who.lang, None
    changes: list[tuple[str, str, list[Said]]] = []
    settled: list[Term] = []

    def changed(
        name: str,
        label: MessageCode,
        was: str,
        now: str,
        how: MessageCode = MessageCode.ACT_EFFECT_WAS,
    ) -> None:
        if was != now or how is not MessageCode.ACT_EFFECT_WAS:
            said = render(how, lang, after=now, before=was)
            changes.append((name, render(label, lang), [Said(said)]))

    if "billable" in after:
        if "billable" not in change:
            code = (
                MessageCode.ACT_VALUE_BILLABLE_FOLLOWS_TRUE
                if after["billable"]
                else MessageCode.ACT_VALUE_BILLABLE_FOLLOWS_FALSE
            )
            billable = [Said(render(code, lang))]
            label = act_words.argument(op.id, "billable", lang)
            settled.append(Term("billable", act_words.key(after["billable"]), label))
        elif after["billable"] and "task_id" not in change:
            billable = [Said(render(MessageCode.ACT_VALUE_BILLABLE_PRICED_ANEW, lang))]
        if figures and grant is not None and after["billable"]:
            # An entry with no rate of its own is counted at its task's.
            stored = entry.rate_snapshot, entry.currency
            if not entry.rate_snapshot:
                agent = entry.worker_id is not None
                stored = (await rate_of(session, entry.task_id, agent=agent))[:2]

            def money(rate: Decimal | None, currency: str) -> str:
                return f"{economics.reveal_str(grant, rate)} {currency}" if rate else _NO_RATE

            now = money(after["rate_snapshot"], after["currency"])
            rate_label = render(MessageCode.ACT_EFFECT_RATE, lang)
            settled.append(Term("hourly_rate", now, rate_label))
            none = render(MessageCode.ACT_EFFECT_NO_RATE, lang)
            changed("hourly_rate", MessageCode.ACT_EFFECT_RATE, money(*stored) or none, now or none)
    if "accumulated_seconds" in after:
        # Against what the entry counts now, an open timer's banked and
        # running segments included: compared with its duration alone, a
        # paused timer closed at an end went from one hour billed to four
        # and the row said nothing (verification of 79a2cea3). An entry left
        # open runs from its start, and is said to be running.
        at = dt.datetime.now(tz=dt.UTC)
        was = counted(
            duration_seconds=entry.duration_seconds,
            accumulated_seconds=entry.accumulated_seconds,
            resumed_at=entry.resumed_at,
            at=at,
        )
        will = counted(
            duration_seconds=after["duration_seconds"],
            accumulated_seconds=after["accumulated_seconds"],
            resumed_at=after["resumed_at"],
            at=at,
        )
        changed(
            "counted_time",
            MessageCode.ACT_EFFECT_COUNTED_TIME,
            str(dt.timedelta(seconds=was)),
            str(dt.timedelta(seconds=will)),
            how=(
                MessageCode.ACT_EFFECT_WAS
                if after["ended_at"] is not None
                else MessageCode.ACT_EFFECT_WAS_RUNNING
            ),
        )
    return _Terms(billable, changes, settled)


async def terms(
    session: AsyncSession, operation: str, params: dict[str, Any], who: Reader
) -> list[Term]:
    """What the person must send back with their answer. A reader without the
    economic grant is told no rate, here as in the row."""
    return (await _terms(session, ops.get(operation), params, who, figures=True)).settled


def _term_words(name: str, value: str, lang: str) -> str:
    if name == "hourly_rate":
        return value or render(MessageCode.ACT_EFFECT_NO_RATE, lang)
    billed = value == act_words.key(True)
    return render(
        MessageCode.ACT_VALUE_BILLABLE_TRUE if billed else MessageCode.ACT_VALUE_BILLABLE_FALSE,
        lang,
    )


async def _refuse_other_terms(
    session: AsyncSession,
    op: ops.Operation,
    params: dict[str, Any],
    actor_id: uuid.UUID,
    read: Mapping[str, str],
) -> None:
    """Refuse the act on terms other than the ones ``read``, saying each that
    changed. One not sent back counts as changed: a client that does not
    show the terms cannot confirm them."""
    who = await act_words.reader(session, actor_id)
    now = (await _terms(session, op, params, who, figures=True, hold=True)).settled
    said: list[str] = []
    for term in now:
        was = read.get(term.name)
        if was == term.value:
            continue
        words = _term_words(term.name, term.value, who.lang)
        if was is not None:
            before = clean(_term_words(term.name, was, who.lang))
            words = render(MessageCode.ACT_EFFECT_WAS, who.lang, after=words, before=before)
        said.append(f"{term.label}: {words}")
    if said:
        raise ConflictError(MessageCode.DECISION_TERMS_CHANGED, changes="; ".join(said))


async def _owner(
    session: AsyncSession, op: ops.Operation, params: dict[str, Any], who: Reader
) -> str | None:
    """Who the task of the act goes back to, as the reader is told it: none
    when it is the reader's own (``act_words.RETURNS_TO_OWNER``). A handle
    is minted in the actors' charset; any other, or none, is said as
    whoever owns it rather than drawn."""
    if not any(o == op.id for o, _ in act_words.RETURNS_TO_OWNER):
        return None
    task = await session.get(Task, uuid.UUID(str(params["task_id"])))
    if task is not None and task.owner_id == who.user_id:
        return None
    handle = None
    if task is not None:
        handle = await session.scalar(select(User.handle).where(User.id == task.owner_id))
    if handle and re.fullmatch(r"[\w.-]+", handle):
        return f"@{handle}"
    return render(MessageCode.ACT_VALUE_OWNER_UNNAMED, who.lang)


async def details(
    session: AsyncSession,
    operation: str,
    params: dict[str, Any],
    who: Reader,
    *,
    figures: bool = False,
) -> list[list[Said]]:
    """What else the act settles, an argument each: "Credits before it
    comes back to you: 5". Every argument is here but the object, what the act's label says,
    what changes nothing and the call's own bookkeeping; of the few a line
    cannot hold (``act_words.PAGE_ONLY``) it says that the page has them."""
    op = ops.get(operation)
    first = op.targets[0].field if op.targets else None
    others = {t.field: t for t in op.targets[1:] if "." not in t.field}
    terms = await _terms(session, op, params, who, figures=figures)
    owner = await _owner(session, op, params, who)
    out: list[list[Said]] = []
    for name, fi in op.params.model_fields.items():
        if name == first or name in act_words.BOOKKEEPING or act_words.said_by_label(op.id, name):
            continue
        given = params.get(name)
        billed = terms.billable if name == "billable" else None
        if given is not None and act_words.says_nothing(op.id, name, params):
            continue
        label = act_words.argument(op.id, name, who.lang, owner=owner)
        if (op.id, name) in act_words.PAGE_ONLY:
            # Said to be left out, as a text cut short says it with an ellipsis.
            said = [Said(render(MessageCode.ACT_VALUE_ON_THE_PAGE, who.lang))]
            out.append(compose(MessageCode.DECISION_ACT_DETAIL, who.lang, label=label, value=said))
            continue
        if billed is not None:
            said = billed
        elif given is None:
            left = act_words.left_out(op, name, params, who.lang)
            if left is None:
                continue
            said = left
        elif name in others:
            said = separated(await _objects(session, others[name], params, who.zone), ", ")
        elif (op.id, name) in act_words.ITEMS_SAID:
            said = await _said_items(session, op, name, given, who)
        elif (op.id, name) in _LINKS:
            said = await _link(session, op.id, name, params, who)
        else:
            said = act_words.value(op, name, fi, given, who, limit=act_words.IN_ROW)
        out.append(compose(MessageCode.DECISION_ACT_DETAIL, who.lang, label=label, value=said))
    for _, label, said in terms.changes:
        out.append(compose(MessageCode.DECISION_ACT_DETAIL, who.lang, label=label, value=said))
    return out


#: The argument that is the kind of a link an act makes, and the one naming
#: the proposal it accepts.
_LINKS: dict[tuple[str, str], str] = {
    ("garden.link_proposals.accept", "kind"): "proposal_id",
    ("garden.proposals.decide", "link_kind"): "id",
}


async def _link(
    session: AsyncSession, op_id: str, field_: str, params: dict[str, Any], who: Reader
) -> list[Said]:
    """What accepting makes of the two notes, from the ends it would store."""
    ends = await link_ends.if_accepted(
        session,
        proposal_id=uuid.UUID(str(params[_LINKS[op_id, field_]])),
        kind=params[field_],
        swap=bool(params.get("swap")),
    )
    if ends is None:
        return act_words.link(params[field_], None, who.lang)
    ids = [str(e) for e in ends]
    found = await _read_names(session, "notes", ids, who.zone)
    parent, child = (_named("notes", i, found.get(i, [])) for i in ids)
    return act_words.link(params[field_], (parent, child), who.lang)


async def _states(
    session: AsyncSession,
    model: type[BaseModel],
    given: list[dict[str, Any]],
    workflow_id: str | None,
    who: Reader,
) -> list[Said]:
    """The states a workflow is left with, by the function that writes them:
    what the edit does not mention included, and the states it leaves out,
    which it deletes."""
    now = (
        {str(st.id): st for st in await workflow.get_states(session, uuid.UUID(workflow_id))}
        if workflow_id
        else {}
    )
    after: list[dict[str, Any]] = []
    for item in given:
        given_id = item.get("id")
        try:
            settled = workflow.settle(model(**item), now.get(str(given_id)))  # type: ignore[arg-type]  # a StateIn, which has every attribute; its module imports this one's users
        except DomainError:
            # The workflow changed since, and the act would be refused.
            settled = item
        after.append({**settled, "id": given_id})
    kept = {str(i["id"]) for i in after}
    return act_words.items(
        model,
        after,
        {i: clean(st.name) for i, st in now.items()},
        who.lang,
        removed=[st.name for i, st in now.items() if i not in kept],
    )


async def describe(
    session: AsyncSession, operation: str, params: dict[str, Any], who: Reader
) -> list[Field]:
    """The arguments of the act in the person's words (``act_words``): each
    named, each object it touches by its title or name, each value as what
    will be."""
    op = ops.get(operation)
    by_field = {t.field: t for t in op.targets}
    terms = await _terms(session, op, params, who, figures=True)
    owner = await _owner(session, op, params, who)
    out: list[Field] = []
    for name, fi in op.params.model_fields.items():
        value = params.get(name)
        if value is not None and act_words.says_nothing(op.id, name, params):
            continue
        label = act_words.argument(op.id, name, who.lang, owner=owner)
        choices = [
            (
                act_words.key(v),
                plain(
                    await _link(session, op.id, name, {**params, name: v}, who)
                    if (op.id, name) in _LINKS
                    else act_words.value(op, name, fi, v, who, limit=None)
                ),
            )
            for v in act_words.closed_values(fi.annotation)
        ]
        # A null is shown when it removes a value and left out when it keeps
        # one, as the operation declares (``operations.NullMeans``, required
        # of every optional argument of a person's act), an id included.
        # Skipping every null hid the removal of a limit:
        # ``set_task_budget(tokens=1000)`` on a task with a limit of seconds
        # clears that limit, and the page showed the tokens alone (measured
        # on 2026-12-15, task 564847f4). Showing every null instead lists
        # "memo: removed" for an entry update that keeps the memo. False, 0
        # and "" are values the act runs with, shown unless they leave
        # things as they are (``act_words``).
        if value is None:
            left = act_words.left_out(op, name, params, who.lang)
            if name == "billable" and terms.billable is not None:
                left = terms.billable
            if left is not None:
                said = left
                out.append(
                    Field(
                        name=name, label=label, said=said, objects=[], choices=choices, unset=True
                    )
                )
            continue
        target = by_field.get(name)
        if target is not None:
            ids = _in_order(params, name)
            labels = await _labels(session, _table(target, params), ids, who.zone) if ids else {}
            out.append(
                Field(
                    name=name, label=label, said=[], objects=[(i, labels.get(i, [])) for i in ids]
                )
            )
            continue
        models = ops.models_in(fi.annotation)
        if (op.id, name) in act_words.ITEMS_SAID:
            said = await _said_items(session, op, name, value, who)
        elif models:
            said = await _states(session, models[0], value, params.get("workflow_id"), who)
        elif (op.id, name) in _LINKS:
            said = await _link(session, op.id, name, params, who)
        else:
            said = act_words.value(op, name, fi, value, who, limit=None)
        if name == "billable" and terms.billable is not None:
            said = terms.billable
        out.append(
            Field(
                name=name,
                label=label,
                said=said,
                objects=[],
                raw=act_words.key(value),
                choices=choices,
            )
        )
    out.extend(
        Field(name=name, label=label, said=said, objects=[]) for name, label, said in terms.changes
    )
    return out


async def proposer(
    session: AsyncSession,
    *,
    kind: str,
    subject: uuid.UUID | None,
    identity_id: uuid.UUID | None,
    lang: str,
) -> list[Said]:
    """Who wrote a request down, as the person reads it."""
    who: list[list[Said]] = []
    if identity_id is not None:
        handle = (
            await session.execute(
                text("SELECT handle FROM identities WHERE id = :i"), {"i": identity_id}
            )
        ).scalar_one_or_none()
        if handle:
            named = (
                [Said(handle, theirs=True)] if re.fullmatch(r"[\w.-]+", handle) else quote(handle)
            )
            who.append(compose(MessageCode.DECISION_BY_ASSISTANT, lang, handle=named))
    if subject is not None:
        name = (
            await session.execute(
                text("SELECT name FROM agent_tokens WHERE id = :i"), {"i": subject}
            )
        ).scalar_one_or_none()
        if name:
            who.append(compose(MessageCode.DECISION_BY_AGENT, lang, name=quote(name)))
    if kind == "mcp_token" and not who:
        who.append([Said(render(MessageCode.DECISION_BY_UNNAMED_AGENT, lang))])
    return separated(who, ", ") or [Said(kind)]
