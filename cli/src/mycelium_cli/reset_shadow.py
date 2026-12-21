"""The reset shadow: at each prompt of a session in an allowed project,
record what `reset_rule` recommends beside what the session then did
(docs/adr/0081). It never acts on a session and never sends anything to the
server.

What is written, to ``<state dir>/reset_shadow/log.jsonl``, is numbers and
event names: context length, call and prompt counts, whether HEAD moved,
the recommendation and its margin, which hook fired. No prompt text, no file
content, no path. The project is named as ``agent_host.project_name`` names
it.

Three switches decide whether anything is recorded, and all three must say
yes. The rule behind the recommendations is not yet tested on real sessions,
so recording is something the person turns on knowingly, and can turn off
at any scale:

- **per session**: ``MYCELIUM_RESET_SHADOW=off`` in the environment Claude
  Code was started with turns it off for that session. Hooks inherit that
  environment. Any value other than ``on`` or ``off`` also turns it off, and
  is written to the hook log: a typo must not record;
- **everywhere**: ``mycelium session reset-shadow off`` stops it without
  forgetting which projects were allowed, and ``on`` resumes. It starts
  **off**: allowing a project does not start recording;
- **per project**: nothing is recorded for a directory that is not under a
  root added with ``allow``. A session's history belongs to the project it
  ran in, and some projects are a client's.

It runs inside the hook, so it holds to the hook's two properties
(docs/adr/0078). Every error goes to the hook log and is swallowed. When it
is off it costs an environment lookup and at most one small file read.

Standard library only.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import tempfile
from collections import Counter
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from mycelium_cli import agent_host
from mycelium_cli.config import state_dir
from mycelium_cli.reset_rule import PARAMETERS, Observation, recommend

#: The log is rotated once it passes this size, keeping one previous file.
#: A prompt record is about 400 bytes, so the bound keeps roughly the last
#: 100,000 prompts. That is months of work, more than one analysis reads.
LOG_LIMIT_BYTES = 40_000_000

#: Tools whose call hands work to another agent.
_DELEGATING_TOOLS = frozenset({"Agent", "Task"})


def _dir() -> Path:
    return state_dir() / "reset_shadow"


def allow_path() -> Path:
    return _dir() / "allow.json"


def log_path() -> Path:
    return _dir() / "log.jsonl"


def _session_path(host_ref: str) -> Path:
    safe = "".join(c for c in host_ref if c.isalnum() or c in "-_")[:128] or "unnamed"
    return _dir() / "sessions" / f"{safe}.json"


def _write_atomic(path: Path, data: dict[str, Any]) -> None:
    """Two hooks of one session can run at once. A half-written file would
    lose the transcript offset and count the whole transcript again."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


# ---------------------------------------------------------------------------
# Which projects are allowed
# ---------------------------------------------------------------------------


#: The variable that turns the shadow off for one session.
ENV_SWITCH = "MYCELIUM_RESET_SHADOW"


@dataclass(frozen=True, slots=True)
class Settings:
    """What ``allow.json`` holds. ``enabled`` defaults to False: a file
    written by ``allow`` alone records nothing until ``on``."""

    enabled: bool = False
    roots: tuple[str, ...] = ()


def settings() -> Settings:
    try:
        data = json.loads(allow_path().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return Settings()
    if not isinstance(data, dict):
        return Settings()
    roots = data.get("roots")
    return Settings(
        enabled=data.get("enabled") is True,
        roots=tuple(str(r) for r in roots) if isinstance(roots, list) else (),
    )


def _save_settings(s: Settings) -> None:
    _write_atomic(allow_path(), {"enabled": s.enabled, "roots": sorted(set(s.roots))})


def allowed_roots() -> list[str]:
    return list(settings().roots)


def allow(path: str) -> str:
    root = str(Path(path).expanduser().resolve())
    s = settings()
    _save_settings(Settings(enabled=s.enabled, roots=(*s.roots, root)))
    return root


def deny(path: str) -> bool:
    root = str(Path(path).expanduser().resolve())
    s = settings()
    if root not in s.roots:
        return False
    _save_settings(Settings(enabled=s.enabled, roots=tuple(r for r in s.roots if r != root)))
    return True


def set_enabled(enabled: bool) -> Settings:
    s = Settings(enabled=enabled, roots=settings().roots)
    _save_settings(s)
    return s


def session_switch() -> bool | None:
    """The per-session switch: False when the environment turns the shadow
    off, None when it says nothing. An unrecognised value turns it off and is
    reported, rather than resolving to "on"."""
    raw = os.environ.get(ENV_SWITCH)
    if raw is None or raw.strip().lower() == "on":
        return None
    if raw.strip().lower() != "off":
        raise ValueError(f"{ENV_SWITCH}={raw!r} is neither 'on' nor 'off'; not recording")
    return False


def is_allowed(cwd: str, roots: list[str]) -> bool:
    if not cwd:
        return False
    here = Path(cwd).resolve()
    return any(here == Path(r) or Path(r) in here.parents for r in roots)


# ---------------------------------------------------------------------------
# What one session has shown so far
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class Progress:
    """How far the transcript has been read, and what it said. Read
    incrementally from ``offset``, so a prompt costs the lines written since
    the previous one and never the whole transcript."""

    offset: int = 0
    calls: int = 0
    last_message: str | None = None
    context: int = 0
    model: str | None = None
    prompts: int = 0
    head: str | None = None
    failed: bool = False
    #: Prompt ids recorded whose origin the transcript has not shown yet. The
    #: entry of a prompt is written after its UserPromptSubmit hook runs
    #: (measured on Claude Code 2.1.332, 3 of 3), so it is read at the next
    #: prompt or at the session's end.
    awaiting: list[str] = field(default_factory=list)
    #: Origins read and not yet written, by prompt id. Filled by
    #: ``read_transcript``, emptied by ``_emit_origins``.
    origins: dict[str, str] = field(default_factory=dict)


def _load(host_ref: str) -> Progress:
    try:
        data = json.loads(_session_path(host_ref).read_text(encoding="utf-8"))
        return Progress(**{k: data[k] for k in Progress.__dataclass_fields__ if k in data})
    except (OSError, json.JSONDecodeError, TypeError):
        return Progress()


def _save(host_ref: str, progress: Progress) -> None:
    _write_atomic(_session_path(host_ref), asdict(progress))


def read_transcript(path: str, progress: Progress) -> None:
    """Advance ``progress`` over the main thread's model calls written since
    ``offset``.

    A call's content blocks are written as several records with one message
    id, so a call is counted once per id. A last line without its newline is
    still being written: it is left for the next read. A transcript shorter
    than the offset was replaced, and is read from the start."""
    try:
        size = os.path.getsize(path)
    except OSError:
        return
    if size < progress.offset:
        progress.offset, progress.calls, progress.last_message = 0, 0, None
        progress.origins = {}
    with open(path, "rb") as f:
        f.seek(progress.offset)
        chunk = f.read()
    end = chunk.rfind(b"\n")
    if end < 0:
        return
    for line in chunk[: end + 1].splitlines():
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if not isinstance(r, dict) or r.get("isSidechain"):
            continue
        if r.get("type") == "user":
            # promptSource is "typed" for what the person wrote and "system"
            # for what the harness injected (a subagent's hand-back, a task
            # notification). It is not a documented field: if a release drops
            # it, prompts stay of unknown origin instead of being misread.
            pid, source = r.get("promptId"), r.get("promptSource")
            if isinstance(pid, str) and isinstance(source, str):
                progress.origins[pid] = source
            continue
        if r.get("type") != "assistant":
            continue
        msg = r.get("message")
        if not isinstance(msg, dict):
            continue
        usage = msg.get("usage")
        if not isinstance(usage, dict):
            continue
        mid = str(msg.get("id") or "")
        if mid and mid == progress.last_message:
            continue
        progress.last_message = mid or None
        progress.calls += 1
        progress.context = sum(
            int(usage.get(k) or 0)
            for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
        )
        if msg.get("model"):
            progress.model = str(msg["model"])
    progress.offset += end + 1


# ---------------------------------------------------------------------------
# The log
# ---------------------------------------------------------------------------


def _append(record: dict[str, Any]) -> None:
    p = log_path()
    p.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if p.exists() and p.stat().st_size > LOG_LIMIT_BYTES:
        os.replace(p, p.with_suffix(".jsonl.1"))
    with p.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, separators=(",", ":")) + "\n")


def _emit_origins(base: dict[str, Any], progress: Progress) -> None:
    """Write the origin of every awaited prompt the transcript has shown,
    and forget the origins of prompts that were never recorded."""
    still: list[str] = []
    for pid in progress.awaiting:
        source = progress.origins.get(pid)
        if source is None:
            still.append(pid)
        else:
            _append({**base, "event": "origin", "prompt_id": pid, "source": source})
    progress.awaiting = still
    progress.origins = {}


def _now() -> str:
    return dt.datetime.now(dt.UTC).isoformat(timespec="seconds")


#: Every event ``observe`` reads. ``install-hooks`` must write each of them,
#: and a test holds it to that: until 2.4.29 PostToolUseFailure was read here
#: and never installed, so a failed tool call never marked the next prompt.
EVENTS: frozenset[str] = frozenset(
    {
        "UserPromptSubmit",
        "PostToolUseFailure",
        "StopFailure",
        "PostToolUse",
        "PreCompact",
        "SessionStart",
        "SessionEnd",
    }
)


def _base(ref: str, cwd: str) -> dict[str, Any]:
    """What every record carries. ``arm`` is the restart experiment's
    (docs/adr/0119), from the hooks' state file: ``A``, ``B``, or None for a
    session outside it, so the summary can split by arm."""
    state = agent_host.load_state(ref)
    return {
        "ts": _now(),
        "session": ref,
        "project": agent_host.project_name(cwd),
        "arm": state.arm if state else None,
    }


def _recording(payload: dict[str, Any]) -> bool:
    """The three switches, cheapest first. A ``ValueError`` from an
    unrecognised session switch reaches the hook's own guard, which logs it."""
    if session_switch() is False:
        return False
    if not allow_path().exists():
        return False
    current = settings()
    if not current.enabled:
        return False
    return is_allowed(str(payload.get("cwd") or ""), list(current.roots))


def note_boundary(payload: dict[str, Any], action: str, reason: Any) -> None:
    """Record what the server decided at the end of a turn (docs/adr/0119):
    ``boundary`` when it asked for the handoff, ``reset`` when it answered
    reset. Nothing is recorded for a turn that was no boundary: the prompt
    records already say what the session did next."""
    if action not in ("write_handoff", "reset"):
        return
    if not _recording(payload):
        return
    ref = str(payload.get("session_id") or "")
    if not ref:
        return
    event = "boundary" if action == "write_handoff" else "reset"
    record = {**_base(ref, str(payload.get("cwd") or "")), "event": event}
    if event == "reset":
        # The Mycelium session the reset ends: the id its successor names
        # (``note_successor``), which is how the summary tells a reset that
        # led to a successor from one that did not.
        state = agent_host.load_state(ref)
        record["ended_session"] = state.session_id if state else None
    _append(record)


def note_clear(
    payload: dict[str, Any],
    *,
    ended_session: str,
    typed: bool,
    reason: str | None,
    timing: dict[str, Any],
) -> None:
    """Record whether the launcher typed ``/clear`` for a reset the server
    decided (docs/adr/0119 section 5), why not, and how long after the
    ``Stop`` hook's exit, with what the host's registry said meanwhile.
    Written by the launcher, under the ended conversation's host id. A reset
    whose clear was not typed is missed: not retried."""
    if not _recording(payload):
        return
    ref = str(payload.get("session_id") or "")
    if not ref:
        return
    record: dict[str, Any] = {
        **_base(ref, str(payload.get("cwd") or "")),
        "event": "clear",
        "ended_session": ended_session,
        "typed": typed,
        **timing,
    }
    if reason:
        record["reason"] = reason
    _append(record)


def note_successor(payload: dict[str, Any], succeeds: str, opened: bool) -> None:
    """Record, at the start of the conversation the launcher's ``/clear``
    started after a reset, which session it succeeds and whether the server
    accepted the succession (docs/adr/0119 section 7). A reset with no such
    record never led to a working successor: the clear was missed, no new
    conversation reported, or the server refused the succession."""
    if not _recording(payload):
        return
    ref = str(payload.get("session_id") or "")
    if not ref:
        return
    _append(
        {
            **_base(ref, str(payload.get("cwd") or "")),
            "event": "successor",
            "succeeds": succeeds,
            "opened": opened,
        }
    )


def note_successor_prompt(
    payload: dict[str, Any],
    *,
    typed: bool,
    reason: str | None,
    timing: dict[str, Any] | None = None,
) -> None:
    """Record whether the launcher typed the prompt that starts a
    successor's first turn (docs/adr/0119 section 6), why not, and how long
    after its ``SessionStart`` hook's exit. Written by the launcher, under
    the successor's host session id."""
    if not _recording(payload):
        return
    ref = str(payload.get("session_id") or "")
    if not ref:
        return
    record: dict[str, Any] = {
        **_base(ref, str(payload.get("cwd") or "")),
        "event": "successor_prompt",
        "typed": typed,
        **(timing or {}),
    }
    if reason:
        record["reason"] = reason
    _append(record)


def resets(lines: list[str]) -> dict[str, int]:
    """The resets the server decided, and what became of them: ``decided``
    reset records; ``missed``, those whose ``/clear`` the launcher did not
    type; ``succeeded``, those whose ended session a successor record names
    as accepted; ``orphaned``, the rest of the decided ones; and
    ``unprompted``, accepted successors whose launcher could not type the
    prompt that starts their first turn, so they wait for the person."""
    decided: set[str] = set()
    missed: set[str] = set()
    succeeded: set[str] = set()
    unprompted: set[str] = set()
    unnamed = 0
    for line in lines:
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if not isinstance(r, dict):
            continue
        if r.get("event") == "reset":
            if r.get("ended_session"):
                decided.add(str(r["ended_session"]))
            else:
                unnamed += 1
        elif r.get("event") == "clear" and r.get("typed") is False and r.get("ended_session"):
            missed.add(str(r["ended_session"]))
        elif r.get("event") == "successor" and r.get("opened") is True and r.get("succeeds"):
            succeeded.add(str(r["succeeds"]))
        elif r.get("event") == "successor_prompt" and r.get("typed") is False:
            unprompted.add(str(r.get("session")))
    took = len(decided & succeeded)
    return {
        "decided": len(decided) + unnamed,
        "missed": len(decided & missed),
        "succeeded": took,
        "orphaned": len(decided) - took + unnamed,
        "unprompted": len(unprompted),
    }


def observe(event: str, payload: dict[str, Any]) -> None:
    """Record what this hook event means for the shadow, if anything.

    The switches are read cheapest first: the environment, then the file.
    A ``ValueError`` from an unrecognised session switch reaches the hook's
    own guard, which logs it, and nothing is recorded."""
    # First, so a branch below for an event missing from EVENTS never runs
    # and its test says so, instead of running here and never being installed.
    if event not in EVENTS:
        return
    if not _recording(payload):
        return
    cwd = str(payload.get("cwd") or "")
    ref = str(payload.get("session_id") or "")
    if not ref:
        return
    base = _base(ref, cwd)

    if event == "UserPromptSubmit":
        progress = _load(ref)
        transcript = str(payload.get("transcript_path") or "")
        if transcript:
            read_transcript(transcript, progress)
        _emit_origins(base, progress)
        head = agent_host._git(cwd, "rev-parse", "HEAD")
        head_moved = progress.head is not None and head is not None and head != progress.head
        progress.prompts += 1
        rec = recommend(
            Observation(
                model=progress.model,
                context=progress.context,
                failed_since_last_prompt=progress.failed,
            )
        )
        _append(
            {
                **base,
                "event": "prompt",
                "model": progress.model,
                "context": progress.context,
                "calls": progress.calls,
                "prompts": progress.prompts,
                # An opaque id, not text: it joins this record to the origin
                # read from the transcript later.
                "prompt_id": str(payload.get("prompt_id") or "") or None,
                "head_moved": head_moved,
                "after_failure": progress.failed,
                "recommended": rec.action.value if rec else None,
                "basis": rec.basis.value if rec else None,
                "compact_margin_usd": rec.compact_margin_usd if rec else None,
                "parameters": PARAMETERS.version,
            }
        )
        progress.head = head or progress.head
        progress.failed = False
        if payload.get("prompt_id"):
            progress.awaiting.append(str(payload["prompt_id"]))
        _save(ref, progress)
    elif event in ("PostToolUseFailure", "StopFailure"):
        progress = _load(ref)
        if not progress.failed:
            progress.failed = True
            _save(ref, progress)
    elif event == "PostToolUse":
        if str(payload.get("tool_name") or "") in _DELEGATING_TOOLS:
            _append({**base, "event": "delegated"})
    elif event == "PreCompact":
        _append({**base, "event": "compact", "trigger": str(payload.get("trigger") or "")})
    elif event == "SessionStart":
        _append({**base, "event": "session_start", "source": str(payload.get("source") or "")})
    elif event == "SessionEnd":
        # The reason is the only place a /clear is seen from the session it
        # ends: Claude Code gives the cleared session a new id, so its
        # SessionStart (source "clear") lands on the next session, not this one.
        progress = _load(ref)
        transcript = str(payload.get("transcript_path") or "")
        if transcript and progress.awaiting:
            read_transcript(transcript, progress)
            _emit_origins(base, progress)
        _append({**base, "event": "session_end", "reason": str(payload.get("reason") or "")})
        _session_path(ref).unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# Reading it back
# ---------------------------------------------------------------------------


def _done_after(events: list[dict[str, Any]]) -> str:
    """What the session did between one prompt and the next.

    A compaction or a clear ends what the history was. Of several things
    done in one interval, those win over a delegation, which leaves the
    session's own history in place. A clear is read from the ending
    session's reason; a SessionStart with source "clear" under the same id
    is kept for a Claude Code that reuses it."""
    done = "continue"
    for e in events:
        kind = e.get("event")
        if kind == "compact":
            return f"compact_{e.get('trigger') or 'unknown'}"
        if kind == "session_start" and e.get("source") == "clear":
            return "restart_clean"
        if kind == "reset":
            # The server decided a reset: what ends the session next is the
            # rule's doing, not the person's (docs/adr/0119).
            return "reset"
        if kind == "session_end":
            return "restart_clean" if e.get("reason") == "clear" else "ended"
        if kind == "delegated":
            done = "delegate"
    return done


def summary(lines: list[str]) -> dict[str, Any]:
    """Recommended against done, per basis, over the prompts of the log.

    A decision point is a prompt the person wrote. A prompt the harness
    injected (origin "system": a subagent's hand-back, a task notification)
    is not one: what follows it belongs to the person's prompt before it.
    A prompt whose origin was never read (recorded before origins were, or
    in a session killed before its end) is kept as a decision point and
    counted as of unknown origin.

    The last decision of a session still open has no "done" yet, and is
    counted as pending rather than as continued. A prompt with no model is
    one before the session's first model call: there is no history to keep
    or compact and nothing was recommended, so it is counted as unobserved
    and paired with nothing."""
    by_session: dict[str, list[dict[str, Any]]] = {}
    for line in lines:
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if isinstance(r, dict) and r.get("session"):
            by_session.setdefault(str(r["session"]), []).append(r)
    pairs: Counter[tuple[str, str, str]] = Counter()
    #: The same pairs per arm of the restart experiment (docs/adr/0119); a
    #: session's arm is the one its records carry, "none" outside it.
    by_arm: dict[str, Counter[tuple[str, str, str]]] = {}
    pending = 0
    prompts = 0
    unobserved = 0
    injected = 0
    origin_unknown = 0
    for records in by_session.values():
        arm = next((str(r["arm"]) for r in records if r.get("arm") in ("A", "B")), "none")
        origin = {
            str(r.get("prompt_id")): str(r.get("source"))
            for r in records
            if r.get("event") == "origin"
        }
        decisions: list[tuple[dict[str, Any], list[dict[str, Any]]]] = []
        for r in records:
            if r.get("event") == "prompt":
                source = origin.get(str(r.get("prompt_id")))
                if source is not None and source != "typed":
                    injected += 1
                    continue
                if source is None:
                    origin_unknown += 1
                decisions.append((r, []))
            elif r.get("event") != "origin" and decisions:
                decisions[-1][1].append(r)
        for n, (rec, tail) in enumerate(decisions):
            prompts += 1
            if rec.get("model") is None:
                unobserved += 1
                continue
            last = n + 1 == len(decisions)
            if last and not any(e.get("event") == "session_end" for e in tail):
                pending += 1
                continue
            key = (str(rec.get("basis")), str(rec.get("recommended")), _done_after(tail))
            pairs[key] += 1
            by_arm.setdefault(arm, Counter())[key] += 1
    return {
        "prompts": prompts,
        "pending": pending,
        "unobserved": unobserved,
        "injected": injected,
        "origin_unknown": origin_unknown,
        "sessions": len(by_session),
        "pairs": _rows(pairs),
        "arms": {arm: _rows(c) for arm, c in sorted(by_arm.items())},
        "resets": resets(lines),
        "quality": {
            model: {
                "null": q.null,
                "anchoring_fail_upper": q.anchoring_fail_upper,
                "dilution_fail_upper": q.dilution_fail_upper,
                "source": q.source,
            }
            for model, q in PARAMETERS.quality.items()
        },
    }


def _rows(pairs: Counter[tuple[str, str, str]]) -> list[dict[str, Any]]:
    return [
        {"basis": b, "recommended": r, "done": d, "count": c}
        for (b, r, d), c in sorted(pairs.items())
    ]


def read_log() -> list[str]:
    out: list[str] = []
    for p in (log_path().with_suffix(".jsonl.1"), log_path()):
        try:
            out.extend(p.read_text(encoding="utf-8").splitlines())
        except FileNotFoundError:
            continue
    return out
