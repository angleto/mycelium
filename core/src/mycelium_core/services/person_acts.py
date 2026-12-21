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
- the person may change only the arguments the option declares editable,
  never one that names an object the act touches, so the objects checked
  are the objects acted on.

This is the only place an act written down for a person runs: a
confirmation proposed over MCP and an act offered by an escalation's
question both reach it (``decision_requests.answer``).

What it does not cover: the state compared is the objects' version, or a
hash of the row where a table keeps none; a change the act's operation does
not declare as a target is not seen.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core import operations as ops
from mycelium_core.errors import ConflictError, DomainError
from mycelium_core.i18n import MessageCode, render
from mycelium_core.mcp_scopes import HUMAN_ONLY
from mycelium_core.models.base import Base

#: What names an object to the person reading an act, per table: the
#: words they know it by, never its id alone.
_LABELS: dict[str, str] = {
    "tasks": "t.title",
    "notes": "t.title",
    "workflow_defs": "t.name",
    "workflow_states": "t.name",
    "tags": "t.name",
    "comments": "coalesce(t.proposed_text, t.body)",
    "time_entries": (
        "coalesce(t.memo, '') || ' (' || to_char(t.started_at, 'YYYY-MM-DD HH24:MI') || ')'"
    ),
    "person_decisions": "t.reason",
    "kg_edge": "t.predicate",
    "link_proposal": (
        "(SELECT n.title FROM notes n WHERE n.id = t.source_note_id) || ' -> ' || "
        "(SELECT n.title FROM notes n WHERE n.id = t.target_note_id)"
    ),
    "delegated_decision": "t.kind || ': ' || coalesce(t.reason, '')",
    "body_reference": "t.quote_exact",
    # Both tasks, each cut on its own so the successor is never the half
    # the cut drops, with the short ids a person cites them by.
    "task_dependencies": (
        "(SELECT left(p.title, 80) || ' (@' || left(p.id::text, 8) || ')' "
        "FROM tasks p WHERE p.id = t.predecessor_id) || ' \u2192 ' || "
        "(SELECT left(s.title, 80) || ' (@' || left(s.id::text, 8) || ')' "
        "FROM tasks s WHERE s.id = t.successor_id)"
    ),
}

#: Tables whose objects a person cites by the first eight hex digits of the
#: id after an @ (docs/adr/0096): two tasks may share a title, never an id.
_CITED = frozenset({"tasks", "notes"})

_LABEL_MAX = 200


def canonical(params: dict[str, Any]) -> str:
    """The JSON a digest is taken of: one spelling for one set of arguments."""
    return json.dumps(params, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def digest(params: dict[str, Any]) -> str:
    return hashlib.sha256(canonical(params).encode()).hexdigest()


def _ids(params: dict[str, Any], field: str) -> list[str]:
    """The ids at ``field`` in ``params``: an argument, or a path into one
    (``states.id``), through lists; an id not given is none."""
    values: list[Any] = [params]
    for key in field.split("."):
        values = [
            v.get(key)
            for item in values
            for v in (item if isinstance(item, list) else [item])
            if isinstance(v, dict)
        ]
    flat = [x for v in values for x in (v if isinstance(v, list) else [v])]
    return sorted({str(x) for x in flat if x is not None})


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
    operation: str,
    params: BaseModel | dict[str, Any],
    editable: Sequence[str] = (),
    check_state: bool = True,
) -> dict[str, Any]:
    """The act as an option carries it: the operation, which must be one
    reserved to a person; its arguments validated and dumped by the
    operation; their digest; the fields the person may change; and the state
    of every object it touches now."""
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
) -> tuple[dict[str, Any], Any]:
    """Run the act written down in ``act`` as ``actor_id``'s, if it is still
    the act they were shown: the same arguments on objects in the same
    state, with only its editable fields changed. Returns the arguments it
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
    args = op.parse(params)
    result = await op(ops.OpCtx(session=session, org_id=org_id, actor_id=actor_id), args)
    return args.model_dump(mode="json"), op.dump(result)


@dataclass(frozen=True, slots=True)
class Field:
    name: str
    label: str
    value: str | None
    objects: list[tuple[str, str | None]]
    #: The act removes this value: the argument is null and the operation
    #: declares that a null clears it (``tasks.set_budget``: no limit).
    unset: bool = False


# ----- what the person reads ------------------------------------------------


def _humanize(name: str) -> str:
    words = name.removesuffix("_ids").removesuffix("_id").replace("_", " ")
    return words[:1].upper() + words[1:]


def _render(value: Any, names: dict[str, dict[str, str | None]] | None = None) -> str | None:
    """``value`` as the person reads it. ``names`` holds, per key of an item,
    the title of each object an id there names (``states.id`` gives the
    ``id`` of each state its name): such an id is shown by its title, or by
    its first eight hex digits when the object is gone, never whole."""
    names = names or {}
    if value is None:
        return None
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, str) and not value.strip():
        # Text that is empty or only spaces is shown quoted: an act that
        # clears a memo shows ``""``, not a label over an empty cell, which
        # reads as "nothing changes" (second verification of 6568cd4d).
        return json.dumps(value)
    if isinstance(value, list):
        if value and all(isinstance(v, dict) for v in value):
            return "; ".join(
                ", ".join(
                    f"{k}: {_object(v, names[k]) if k in names else _render(v)}"
                    for k, v in item.items()
                    if v is not None
                )
                for item in value
            )
        return ", ".join(str(_render(v)) for v in value)
    return str(value)


def _object(value: Any, titles: dict[str, str | None]) -> str:
    title = titles.get(str(value))
    return title if title is not None else str(value)[:8]


async def _labels(session: AsyncSession, table: str, ids: list[str]) -> dict[str, str | None]:
    expr = _LABELS.get(table)
    if expr is None or not ids:
        return {}
    rows = (
        await session.execute(
            # The table and the expression are this module's; the ids are bound.
            text(
                f"SELECT t.id::text, left({expr}, {_LABEL_MAX}) "  # noqa: S608
                f"FROM {table} t WHERE t.id = ANY(:ids)"
            ),
            {"ids": [uuid.UUID(i) for i in ids]},
        )
    ).all()
    return {r[0]: r[1] for r in rows}


def act_label(operation: str, lang: str) -> str:
    """What the act does, in a few words of the person's language. Not the
    operation's docstring, which is written for the caller, in English, and
    whose first line may stop mid-sentence. An act with no label fails here
    rather than read as its id."""
    return render(MessageCode(f"act.{operation}"), lang)


def _named(table: str, object_id: str, label: str | None) -> str:
    short = object_id[:8]
    if table in _CITED:
        return f"{label} (@{short})" if label is not None else f"@{short}"
    return label if label is not None else short


async def objects(session: AsyncSession, operation: str, params: dict[str, Any]) -> list[str]:
    """Every object the act would touch with ``params``, as a person tells it
    from another: its title or name, and for a task or a note the short id
    it is cited by. Read from the operation's targets, so an act names what
    its arguments name and nothing the proposer wrote about it. An object
    gone, or not visible to this session, is its short id alone."""
    op = ops.get(operation)
    out: list[str] = []
    for target in op.targets:
        ids = _ids(params, target.field)
        if not ids:
            continue
        table = _table(target, params)
        labels = await _labels(session, table, ids)
        out.extend(_named(table, i, labels.get(i)) for i in ids)
    return out


async def describe(session: AsyncSession, operation: str, params: dict[str, Any]) -> list[Field]:
    """The arguments of the act in the person's words: each field named and
    described as the operation declares it, each object it touches by its
    title or name."""
    op = ops.get(operation)
    by_field = {t.field: t for t in op.targets}
    # The objects named inside an argument's items (``states.id``), by the
    # argument and then by the key in each item.
    inner: dict[str, dict[str, dict[str, str | None]]] = {}
    for t in op.targets:
        if "." in t.field:
            outer, _, key = t.field.partition(".")
            ids = _ids(params, t.field)
            labels = await _labels(session, _table(t, params), ids) if ids else {}
            inner.setdefault(outer, {})[key] = labels
    out: list[Field] = []
    for name, fi in op.params.model_fields.items():
        value = params.get(name)
        # A null is shown when it removes a value and left out when it keeps
        # one, as the operation declares (``operations.NullMeans``, required
        # of every optional argument of a person's act), an id included.
        # Skipping every null hid the removal of a limit:
        # ``set_task_budget(tokens=1000)`` on a task with a limit of seconds
        # clears that limit, and the page showed the tokens alone (measured
        # on 2026-12-15, task 564847f4). Showing every null instead lists
        # "memo: removed" for an entry update that keeps the memo. False, 0
        # and "" are values the act runs with, always shown
        # (``update_time_entry``).
        if value is None:
            if ops.null_means(fi) is ops.NullMeans.clears:
                out.append(
                    Field(
                        name=name,
                        label=fi.description or _humanize(name),
                        value=None,
                        objects=[],
                        unset=True,
                    )
                )
            continue
        target = by_field.get(name)
        if target is not None:
            ids = _ids(params, name)
            labels = await _labels(session, _table(target, params), ids) if ids else {}
            out.append(
                Field(
                    name=name,
                    label=fi.description or _humanize(name),
                    value=None,
                    objects=[(i, labels.get(i)) for i in ids],
                )
            )
            continue
        out.append(
            Field(
                name=name,
                label=fi.description or _humanize(name),
                value=_render(value, inner.get(name)),
                objects=[],
            )
        )
    return out


async def proposer(
    session: AsyncSession,
    *,
    kind: str,
    subject: uuid.UUID | None,
    identity_id: uuid.UUID | None,
) -> str:
    """Who wrote a request down, as the person reads it."""
    who: list[str] = []
    if identity_id is not None:
        handle = (
            await session.execute(
                text("SELECT handle FROM identities WHERE id = :i"), {"i": identity_id}
            )
        ).scalar_one_or_none()
        if handle:
            who.append(f"assistant @{handle}")
    if subject is not None:
        name = (
            await session.execute(
                text("SELECT name FROM agent_tokens WHERE id = :i"), {"i": subject}
            )
        ).scalar_one_or_none()
        if name:
            who.append(f"agent token '{name}'")
    if kind == "mcp_token" and not who:
        who.append("an agent token")
    return ", ".join(who) or kind
