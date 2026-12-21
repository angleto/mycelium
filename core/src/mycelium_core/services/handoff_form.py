"""The shape of a task's handoff (docs/adr/0125): five headings, what a
writer is asked for under each, and how a text is recognised as one.

The shape alone: whose handoff a part is and when it became one is
``note_part_rows``', and what is done with it ``work_handoff``'s. It is a
module of its own because both read it, and the writer of a note's parts
stands below the handoff that is written with it.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from enum import StrEnum

from pydantic import BaseModel, Field, ValidationError, field_validator, model_validator

from mycelium_core.errors import UnprocessableError
from mycelium_core.i18n import DEFAULT_LOCALE, MessageCode, catalogue_texts, render


class HandoffSection(StrEnum):
    """The five headings, in the order they are written."""

    done = "done"
    remaining = "remaining"
    decided = "decided"
    doubts = "doubts"
    outside = "outside"


HEADINGS: Mapping[HandoffSection, MessageCode] = {
    HandoffSection.done: MessageCode.HANDOFF_DONE,
    HandoffSection.remaining: MessageCode.HANDOFF_REMAINING,
    HandoffSection.decided: MessageCode.HANDOFF_DECIDED,
    HandoffSection.doubts: MessageCode.HANDOFF_DOUBTS,
    HandoffSection.outside: MessageCode.HANDOFF_OUTSIDE,
}


# What an editor's smart quotes turn the apostrophe of a heading into.
CURLY = "\u2019"


def _key(text: str) -> str:
    return " ".join(text.replace(CURLY, "'").split()).casefold()


def _any_of(code: MessageCode) -> str:
    return "|".join(re.escape(t) for t in catalogue_texts(code))


# A heading is recognised in every language of the catalogue, whatever the
# reader's: a work note is written in by people and agents who do not share one.
_SECTION_OF: Mapping[str, HandoffSection] = {
    _key(label): section for section, code in HEADINGS.items() for label in catalogue_texts(code)
}
_EMPTY = frozenset(_key(t) for t in catalogue_texts(MessageCode.HANDOFF_NOTHING))

_HEADING = re.compile(r"^ {0,3}#{1,6}[ \t]+(?P<label>.+?)[ \t]*:?[ \t]*#*[ \t]*$")
_FENCE = re.compile(r"^ {0,3}(?P<mark>`{3,}|~{3,})(?P<rest>.*)$")
# The two lines :func:`_render_outside` writes for one entry.
_WHAT = re.compile(r"^- (?P<what>.+)$")
_STATE = re.compile(rf"^  - (?:{_any_of(MessageCode.HANDOFF_STATE)}): (?P<state>.+)$")
_REREAD = re.compile(
    rf"^  - (?:{_any_of(MessageCode.HANDOFF_REREAD)}): "
    r"(?P<ticks>`+)(?P<command>.+?)(?P=ticks)$"
)


def _one_line(value: str) -> str:
    value = value.strip()
    if not value or len(value.splitlines()) != 1:
        raise ValueError("one non-empty line")
    return value


class DoneItem(BaseModel):
    """One thing done, with its proof by reference rather than by assurance."""

    what: str = Field(min_length=1, max_length=4000, description="What was done.")
    sha: str | None = Field(
        default=None, pattern=r"^[0-9a-fA-F]{7,64}$", description="The commit that has it."
    )
    command: str | None = Field(
        default=None, max_length=2000, description="The command that shows it, on one line."
    )
    exit_code: int | None = Field(default=None, description="What that command exited with.")
    assertion: int | None = Field(
        default=None, ge=1, description="The number of the contract's assertion it answers."
    )

    _command = field_validator("command")(lambda v: v if v is None else _one_line(v))

    @model_validator(mode="after")
    def _exit_of_a_command(self) -> DoneItem:
        if self.exit_code is not None and self.command is None:
            raise ValueError("exit_code is the exit code of a command: name it")
        return self


class OutsideItem(BaseModel):
    """One effect or resource that lives outside the hub."""

    what: str = Field(
        max_length=1000,
        description="What it is, on one line: a process or job left running, a CI run, a "
        "deploy, a pushed branch or tag, a cluster, a server.",
    )
    state: str = Field(max_length=2000, description="Its state as you write, on one line.")
    command: str = Field(
        max_length=2000,
        description="The command that reads its state again, on one line (gh run view, "
        "git ls-remote, k3d cluster list, kubectl get). It reads; it changes nothing. Never "
        "a secret: name its environment variable.",
    )

    _lines = field_validator("what", "state", "command")(_one_line)


class HandoffIn(BaseModel):
    """What a handoff says. Every section is asked for, so that an empty one
    is a statement and not an omission."""

    done: list[DoneItem] = Field(
        min_length=1,
        max_length=200,
        description="What was done in this round, each with its proof: sha, command and exit "
        "code, number of the contract's assertion. Nothing done is said as one entry.",
    )
    remaining: str = Field(
        max_length=20000, description="What remains, the exact next step first. Empty: nothing."
    )
    decided: str = Field(
        max_length=20000,
        description="What was decided and why, conversations included. Empty: nothing.",
    )
    doubts: str = Field(
        max_length=20000,
        description="What you are not sure of, and any question you were about to ask. "
        "Empty: none.",
    )
    outside: list[OutsideItem] = Field(
        max_length=100,
        description="What lives outside Mycelium because of this work, with the command that "
        "reads its state again. Writes to Mycelium do not belong here. Empty: nothing.",
    )
    memory_ids: list[uuid.UUID] = Field(
        default_factory=list,
        max_length=50,
        description="The memories this handoff relies on, by full id. If the work is sent back, "
        "a new session is given this handoff only together with them and the work note.",
    )


#: The arguments, for the prompt of a model that has no tool schema to read.
ARGS_HINT = (
    '{"done": [{"what", "sha"?, "command"?, "exit_code"?, "assertion"?}], "remaining": "...", '
    '"decided": "...", "doubts": "...", "outside": [{"what", "state", "command"}], '
    '"memory_ids"?: ["<full memory id>"]}'
)


def from_model(args: object) -> HandoffIn:
    """The handoff a hosted model wrote as JSON. One that does not have the
    form is refused with what is wrong, for the model to write it again."""
    try:
        return HandoffIn.model_validate(args)
    except ValidationError as exc:
        wrong = "; ".join(
            f"{'.'.join(str(x) for x in e['loc']) or 'handoff'}: {e['msg']}" for e in exc.errors()
        )
        raise UnprocessableError(MessageCode.TASK_HANDOFF_INVALID, detail=wrong) from exc


# ---------------------------------------------------------------------------
# The shape
# ---------------------------------------------------------------------------


def _unfenced(lines: list[str]) -> Iterator[tuple[int, bool]]:
    """Each line's index and whether it is outside a fenced code block."""
    mark = ""
    for i, line in enumerate(lines):
        m = _FENCE.match(line)
        if mark:
            yield i, False
            if m and not m["rest"].strip() and m["mark"][0] == mark[0]:
                mark = "" if len(m["mark"]) >= len(mark) else mark
        elif m and not (m["mark"][0] == "`" and "`" in m["rest"]):
            mark = m["mark"]
            yield i, False
        else:
            yield i, True


def _section_at(line: str) -> HandoffSection | None:
    m = _HEADING.match(line)
    return _SECTION_OF.get(_key(m["label"])) if m else None


def _as_content(text: str) -> str:
    """``text`` with no line that would be read as one of the headings."""
    lines = text.strip().splitlines()
    for i, plain in _unfenced(lines):
        if plain and _section_at(lines[i]) is not None:
            lines[i] = lines[i].replace("#", "\\#", 1)
    return "\n".join(lines)


def _code(command: str) -> str:
    """A code span holding ``command``, whatever backticks it has."""
    longest = max((len(run) for run in re.findall(r"`+", command)), default=0)
    ticks = "`" * (longest + 1)
    pad = " " if command[0] == "`" or command[-1] == "`" else ""
    return f"{ticks}{pad}{command}{pad}{ticks}"


def _render_done(item: DoneItem, locale: str) -> str:
    proof: list[str] = []
    if item.assertion is not None:
        proof.append(render(MessageCode.HANDOFF_ASSERTION, locale, number=item.assertion))
    if item.sha is not None:
        proof.append(_code(item.sha))
    if item.command is not None:
        ran = _code(item.command)
        proof.append(ran if item.exit_code is None else f"{ran} exit {item.exit_code}")
    what = "\n  ".join(_as_content(item.what).splitlines())
    return f"- {what}" + (f"\n  - {', '.join(proof)}" if proof else "")


def _render_outside(item: OutsideItem, locale: str) -> str:
    return (
        f"- {item.what}\n"
        f"  - {render(MessageCode.HANDOFF_STATE, locale)}: {item.state}\n"
        f"  - {render(MessageCode.HANDOFF_REREAD, locale)}: {_code(item.command)}"
    )


def compose(handoff: HandoffIn, locale: str = DEFAULT_LOCALE) -> str:
    """The body of the part: the five headings, each with its content."""
    nothing = render(MessageCode.HANDOFF_NOTHING, locale)
    content = {
        HandoffSection.done: "\n".join(_render_done(i, locale) for i in handoff.done),
        HandoffSection.remaining: _as_content(handoff.remaining),
        HandoffSection.decided: _as_content(handoff.decided),
        HandoffSection.doubts: _as_content(handoff.doubts),
        HandoffSection.outside: "\n".join(_render_outside(i, locale) for i in handoff.outside),
    }
    return "\n\n".join(
        f"## {render(code, locale)}\n\n{content[section] or nothing}"
        for section, code in HEADINGS.items()
    )


@dataclass(frozen=True, slots=True)
class Sections:
    """A part read as a handoff: the text under each heading ("" for one that
    says there is nothing), and the entries of ``outside`` that have the form
    :func:`compose` writes. Text in another form stays in the text."""

    text: Mapping[HandoffSection, str]
    outside: tuple[OutsideItem, ...]


def _parse_outside(text: str) -> tuple[OutsideItem, ...]:
    found: list[OutsideItem] = []
    lines = text.splitlines()
    for i in range(len(lines) - 2):
        what, state, reread = (
            _WHAT.match(lines[i]),
            _STATE.match(lines[i + 1]),
            _REREAD.match(lines[i + 2]),
        )
        if what and state and reread:
            command = reread["command"]
            if command.startswith(" `") or command.endswith("` "):
                command = command[1:-1]
            found.append(OutsideItem(what=what["what"], state=state["state"], command=command))
    return tuple(found)


def parse(body: str) -> Sections | None:
    """``body`` as a handoff, or None when it is not one: each of the five
    headings is there, at any level, in any order and in any language of the
    catalogue, and something is written under ``done``."""
    lines = body.splitlines()
    collected: dict[HandoffSection, list[str]] = {}
    current: list[str] | None = None
    for i, plain in _unfenced(lines):
        section = _section_at(lines[i]) if plain else None
        if section is not None and section not in collected:
            current = collected.setdefault(section, [])
        elif current is not None:
            current.append(lines[i])
    if len(collected) != len(HandoffSection):
        return None
    text = {s: "\n".join(content).strip() for s, content in collected.items()}
    if not text[HandoffSection.done]:
        return None
    text = {s: "" if _key(t) in _EMPTY else t for s, t in text.items()}
    return Sections(text=text, outside=_parse_outside(text[HandoffSection.outside]))


__all__ = [
    "ARGS_HINT",
    "CURLY",
    "HEADINGS",
    "DoneItem",
    "HandoffIn",
    "HandoffSection",
    "OutsideItem",
    "Sections",
    "compose",
    "from_model",
    "parse",
]
