"""The arguments of an act reserved to a person, in the person's words (task
5f5e8241).

A person reads an act before it runs, on the list, on the request's page and
in the message about it. An argument was the parameter's description, in
English and written for the caller, with ``yes`` or ``no`` after it:
silencing a session read "False lifts it. yes", the opposite of what ran,
and the list left the arguments out, so silencing and lifting the silence
were one row (verification of 05cd6c8d, 2026-12-21).

Here each argument has a name and each value of a closed set says what will
be, both from the catalogue: ``act_arg.<field>`` and
``act_value.<field>.<value>``, or with the operation before the field where
one field means two things. An act whose argument picks between acts has a
label per value (:data:`_LABEL_BY`). A missing entry raises: an act must not
be asked in words nobody wrote.
"""

from __future__ import annotations

import datetime as dt
import enum
import json
import types
import typing
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from zoneinfo import ZoneInfo

from pydantic import BaseModel
from pydantic.fields import FieldInfo
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core import operations as ops
from mycelium_core.i18n import DEFAULT_LOCALE, MessageCode, render
from mycelium_core.models.user import User
from mycelium_core.operations import Operation
from mycelium_core.services.shown_text import Said, clean, compose, quote, separated

#: The argument that picks which of several acts an operation is: the act's
#: label says it, one label per value (``act.<operation>.<value>``).
_LABEL_BY: dict[str, str] = {
    "tasks.decide": "kind",
    "tasks.decide_and_close": "kind",
    "sessions.mute": "muted",
    "sessions.set_alerts": "level",
    "garden.proposals.decide": "verdict",
}

#: Arguments an act takes and does nothing with, as its service reads them:
#: said, they would promise what does not happen.
IGNORED: dict[tuple[str, str], str] = {
    ("garden.review.approve", "reason"): "an approval records no reason",
}

#: Arguments said in the sentence of another one, which they change.
SAID_WITH: dict[tuple[str, str], str] = {("garden.link_proposals.accept", "swap"): "kind"}

#: Arguments about the call and not about the act: never on the row. The page
#: shows them.
BOOKKEEPING = frozenset({"expected_version"})

#: Arguments made of items, each item said in one sentence that names the
#: objects its ids point at (``act_value.<operation>.<field>.item``, one
#: placeholder per id): "“Port the CLI” (@1a2b3c4d) in “dropped”
#: (@5e6f7a8b)". Drawn as a list of fields, an item of
#: ``tasks.decide_and_close`` read as ids and its version.
ITEMS_SAID: frozenset[tuple[str, str]] = frozenset({("tasks.decide_and_close", "closes")})


#: Arguments the row leaves to the request's page, each with why.
PAGE_ONLY: dict[tuple[str, str], str] = {
    ("agents.order_write", "instruction"): (
        "the row is also what decision_status answers a model, and the instruction is read by "
        "its author and the machine that takes the order (docs/adr/0121)"
    ),
}
PAGE_ONLY |= {
    (op, field): why
    for op in ("workflows.create", "workflows.update")
    for field, why in (
        ("states", "a workflow's states, each with its own settings, are a table and not a line"),
        ("transitions", "every pair of states a task can move between: tens in a workflow"),
    )
}

#: Characters of a text somebody wrote (a reason, a memo) that the row
#: carries; the page carries it whole.
IN_ROW = 80


@dataclass(frozen=True, slots=True)
class Reader:
    """The language and the time zone the person reads in."""

    lang: str
    zone: str = "UTC"
    user_id: uuid.UUID | None = None


async def reader(session: AsyncSession, user_id: uuid.UUID) -> Reader:
    found = (
        await session.execute(select(User.language, User.timezone).where(User.id == user_id))
    ).one_or_none()
    if found is None:
        return Reader(DEFAULT_LOCALE)
    return Reader(found.language or DEFAULT_LOCALE, found.timezone or "UTC", user_id)


def _code(prefix: str, op_id: str, rest: str) -> MessageCode | None:
    for key in (f"{prefix}.{op_id}.{rest}", f"{prefix}.{rest}"):
        if key in MessageCode._value2member_map_:
            return MessageCode(key)
    return None


def label_code(op_id: str, params: Mapping[str, Any]) -> MessageCode:
    by = _LABEL_BY.get(op_id)
    return MessageCode(f"act.{op_id}" if by is None else f"act.{op_id}.{key(params[by])}")


def act_label(op_id: str, params: Mapping[str, Any], lang: str) -> str:
    """What the act does, in a few words of the person's language. Not the
    operation's docstring, which is written for the caller, in English, and
    whose first line may stop mid-sentence. An act with no label fails here
    rather than read as its id."""
    return render(label_code(op_id, params), lang)


def said_by_label(op_id: str, field: str) -> bool:
    return _LABEL_BY.get(op_id) == field


def says_nothing(op_id: str, field: str, params: Mapping[str, Any]) -> bool:
    """Whether the act does nothing with ``field`` as it is in ``params``."""
    if (op_id, field) in IGNORED or (op_id, field) in SAID_WITH:
        return True
    if (op_id, field) == ("time.entry.update", "clear_note_id"):
        return params[field] is False
    # Only accepting a link reads it (``services/proposals``).
    if (op_id, field) == ("garden.proposals.decide", "link_kind"):
        return (params["kind"], params["verdict"]) != ("link", "accept")
    return False


def link(kind: str, ends: tuple[list[Said], list[Said]] | None, lang: str) -> list[Said]:
    """What a link of ``kind`` makes of its two notes, ``ends`` as they are
    stored, parent first. Said as a direction ("from the first to the
    second") it was false for a hypha, whose parent is the note it grew from
    (verification of b7c931a8)."""
    if ends is None:
        return [Said(f"{kind} "), Said(render(MessageCode.ACT_LINK_GONE, lang))]
    code = _code("act_link", "", kind)
    if code is None:
        raise LookupError(f"no words for a link of kind {kind!r}")
    return compose(code, lang, parent=ends[0], child=ends[1])


#: Arguments whose words say to whom the task goes back: "to you" for the
#: person whose task it is, and its owner named for anybody else. A budget
#: spent brings the task back to its owner (``escalations``), and an owner of
#: the workspace setting one on a member's task read "before it comes back
#: to you" (verification of 79a2cea3, 2026-12-21).
RETURNS_TO_OWNER = frozenset(("tasks.set_budget", f) for f in ("tokens", "credits", "seconds"))


def argument(op_id: str, field: str, lang: str, *, owner: str | None = None) -> str:
    """``owner``: who the task goes back to, named, when it is not the
    reader; for the arguments of :data:`RETURNS_TO_OWNER`."""
    code = _code("act_arg", op_id, field)
    if code is None:
        raise LookupError(f"no words for the argument {field!r} of {op_id!r}")
    if owner is not None and (op_id, field) in RETURNS_TO_OWNER:
        theirs = _code("act_arg", op_id, f"{field}.owner")
        if theirs is None:
            raise LookupError(f"no words for the owner of {field!r} of {op_id!r}")
        return render(theirs, lang, owner=owner)
    return render(code, lang)


def key(value: Any) -> str:
    return str(value).lower() if isinstance(value, bool) else str(getattr(value, "value", value))


def _word(op_id: str, field: str, key: str, lang: str) -> list[Said] | None:
    code = _code("act_value", op_id, f"{field}.{key}")
    return None if code is None else [Said(render(code, lang))]


def left_out(op: Operation, field: str, params: Mapping[str, Any], lang: str) -> list[Said] | None:
    """What an argument given as null does: None when it leaves things as
    they are."""
    if ops.null_means(op.params.model_fields[field]) is ops.NullMeans.clears:
        return nothing_left(op.id, field, lang)
    # Moving an entry bills it as the task it goes to.
    if (op.id, field) == ("time.entry.update", "billable") and params.get("task_id"):
        return [Said(render(MessageCode.ACT_VALUE_BILLABLE_FOLLOWS, lang))]
    return None


def nothing_left(op_id: str, field: str, lang: str) -> list[Said]:
    """What a null that clears does."""
    said = _word(op_id, field, "none", lang)
    if said is None:
        raise LookupError(f"no words for {field!r} of {op_id!r} left out")
    return said


def closed_values(annotation: Any) -> tuple[Any, ...]:
    """Every value an argument of this type can take, when they are few and
    known: a boolean, a literal, an enumeration, optional or not."""
    if annotation is bool:
        return (True, False)
    if isinstance(annotation, type) and issubclass(annotation, enum.Enum):
        return tuple(m.value for m in annotation)
    origin = typing.get_origin(annotation)
    if origin is typing.Literal:
        return typing.get_args(annotation)
    if origin in (typing.Union, types.UnionType):
        inner = [a for a in typing.get_args(annotation) if a is not type(None)]
        return closed_values(inner[0]) if len(inner) == 1 else ()
    return ()


def _is_a(annotation: Any, wanted: type) -> bool:
    return annotation is wanted or wanted in typing.get_args(annotation)


def value(
    op: Operation, field: str, fi: FieldInfo, given: Any, who: Reader, *, limit: int | None
) -> list[Said]:
    """``given``, as the operation's arguments hold it once dumped, in words.
    ``limit``: characters of a text somebody wrote."""
    if closed_values(fi.annotation):
        said = _word(op.id, field, key(given), who.lang)
        if said is None:
            raise LookupError(f"no words for {given!r} as {field!r} of {op.id!r}")
        return said
    if _is_a(fi.annotation, dt.datetime):
        return [Said(_moment(str(given), who.zone))]
    if isinstance(given, bool | int | float):
        return [Said(str(given))]
    if isinstance(given, str):
        if not clean(given):
            return [Said(render(MessageCode.ACT_VALUE_EMPTY, who.lang))]
        known = _word(op.id, field, given, who.lang)
        if known is not None:
            return known
        if not _is_a(fi.annotation, str):  # a decimal, dumped as text
            return [Said(given)]
        return quote(given, limit)
    if given == []:
        return [Said(render(MessageCode.ACT_VALUE_EMPTY, who.lang))]
    if isinstance(given, list) and all(isinstance(x, list) for x in given):
        return separated(([*quote(a), Said(" \u2192 "), *quote(b)] for a, b in given), ", ")
    return quote(json.dumps(given, ensure_ascii=False, sort_keys=True), limit)


def _moment(given: str, zone: str) -> str:
    at = dt.datetime.fromisoformat(given)
    if at.tzinfo is None:
        at = at.replace(tzinfo=dt.UTC)
    local = at.astimezone(ZoneInfo(zone))
    said = f"{local:%Y-%m-%d %H:%M}"
    if local.second or local.microsecond:
        said += f"{local::%S}"
    if local.microsecond:
        said += f".{local.microsecond:06d}"
    # The hour a clock put back repeats: the offset says which of the two.
    twice = local.utcoffset() != local.replace(fold=1 - local.fold).utcoffset()
    return f"{said} ({local:%z}, {zone})" if twice else f"{said} ({zone})"


def items(
    model: type[BaseModel],
    given: list[dict[str, Any]],
    was: Mapping[str, str | None],
    lang: str,
    removed: Sequence[str] = (),
) -> list[Said]:
    """The states of a workflow, one after another: the name, then what the
    act settles about it. ``was``: the present name of each that exists;
    ``removed``: the names of those the act leaves out, and so deletes."""
    out: list[list[Said]] = []
    for item in given:
        about: list[list[Said]] = []
        for field, fi in model.model_fields.items():
            v = item.get(field)
            if field == "description" and v is None and item.get("id") is not None:
                v = ""  # an edit that leaves it out clears it
            if field == "name" or v is None:
                continue
            if field == "close_evidence" and item.get("closes_work") is False:
                continue  # read only where the work is closed
            if field == "id":
                now = was.get(str(v))
                if now != clean(str(item["name"])):
                    # The present name, so a rename says what it renames.
                    named = quote(now) if now is not None else [Said(str(v)[:8])]
                    about.append(compose(MessageCode.ACT_STATE_WAS, lang, name=named))
            elif field == "ord":
                about.append(compose(MessageCode.ACT_STATE_POSITION, lang, n=v))
            elif field == "description":
                about.append(
                    compose(MessageCode.ACT_STATE_DESCRIBED, lang, text=quote(v))
                    if clean(v)
                    else [Said(render(MessageCode.ACT_STATE_NOT_DESCRIBED, lang))]
                )
            elif closed_values(fi.annotation):
                code = _code("act_state", "", f"{field}.{key(v)}")
                if code is None:
                    raise LookupError(f"no words for {v!r} as {field!r} of a state")
                about.append([Said(render(code, lang))])
            else:
                raise LookupError(f"no words for {field!r} of a state")
        if "id" in model.model_fields and item.get("id") is None:
            about.insert(0, [Said(render(MessageCode.ACT_STATE_NEW, lang))])
        out.append([*quote(item["name"]), Said(" ("), *separated(about, ", "), Said(")")])
    if removed:
        names = separated((quote(n) for n in removed), ", ")
        out.append(compose(MessageCode.ACT_STATES_REMOVED, lang, names=names))
    return separated(out, "; ")
