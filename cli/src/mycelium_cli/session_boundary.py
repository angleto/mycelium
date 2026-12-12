"""The boundary rule's hook: at the end of a turn of a session in arm B of
the restart experiment, ask for the handoff, then let the server queue the
reset (docs/adr/0118).

``mycelium-hook --boundary`` runs on ``Stop``, synchronously, because only a
synchronous ``Stop`` hook can keep the turn going with ``decision: block``.
Measured on Claude Code 2.1.346 (print mode): the reason given with the block
reaches the model, the continuation fires no ``UserPromptSubmit`` and keeps
the turn's ``prompt_id``, and the turn then ends with a second ``Stop``
carrying ``stop_hook_active``.

It costs a state-file read for every session that is not in arm B, which
is every session outside the experiment and half of those in it: the arm is
in the hooks' state file, written when the session was opened.

For a session in arm B it reads what only the machine knows, and the server
checks the rest (``sessions.reset_step``):

- whether anything failed in the turn: a tool result marked as an error, or
  an API error record, among the transcript's records since the turn's
  prompt. Read from the transcript, which is written when ``Stop`` fires,
  rather than from the failure hooks, which are asynchronous and may not
  have run yet;
- whether ``HEAD`` moved in the turn: its reflog's newest entry is not older
  than the turn's first record;
- whether the session runs under ``mycelium claude``: only its launcher can
  type the ``/clear`` that starts the new conversation.

Like every hook here it never fails the session it observes: an error is
logged and the turn ends as it would have.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

from mycelium_cli import agent_host

#: How much of the transcript is read per step backwards. A turn's records
#: are at its end; a long turn is read in a few steps, never the whole file.
_CHUNK = 1 << 20


def _uuid(value: Any) -> str | None:
    try:
        return str(uuid.UUID(str(value)))
    except ValueError:
        return None


def _parse_ts(raw: Any) -> dt.datetime | None:
    if not isinstance(raw, str):
        return None
    try:
        return dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None


def _lines_backwards(path: str) -> Iterator[bytes]:
    """The transcript's lines, last first, read in chunks from the end, so a
    turn costs what it wrote and not the whole file."""
    with open(path, "rb") as f:
        f.seek(0, os.SEEK_END)
        pos = f.tell()
        tail = b""
        while pos > 0:
            step = min(_CHUNK, pos)
            pos -= step
            f.seek(pos)
            parts = (f.read(step) + tail).split(b"\n")
            tail = parts[0]
            for line in reversed(parts[1:]):
                if line.strip():
                    yield line
        if tail.strip():
            yield tail


def read_turn(transcript: str, prompt_id: str) -> tuple[dt.datetime | None, bool]:
    """When the turn ``prompt_id`` began, and whether anything failed in it.

    The turn is the records since the first one carrying its ``promptId``
    (the person's prompt; every tool result of the turn carries it too).
    A failure is a tool result marked ``is_error`` or an assistant record
    marked ``isApiErrorMessage``, on the main thread: a subagent's own
    failures are its context's, not this one's. A turn whose start is not
    found began nowhere this hook can see, and is reported as such (None),
    which makes no boundary."""
    found = _Found()
    try:
        for raw in _lines_backwards(transcript):
            if _read_one(raw, prompt_id, found):
                break
    except OSError:
        return None, False
    return found.start, found.failed


@dataclass(slots=True)
class _Found:
    start: dt.datetime | None = None
    failed: bool = False


def _read_one(raw: bytes, prompt_id: str, found: _Found) -> bool:
    """Fold one record, read last first, into ``found``. True once the record
    belongs to an earlier turn: the turn has been read whole."""
    try:
        r = json.loads(raw)
    except ValueError:
        return False
    if not isinstance(r, dict) or r.get("isSidechain"):
        return False
    pid = r.get("promptId")
    if isinstance(pid, str) and pid != prompt_id:
        return True
    if pid == prompt_id:
        found.start = _parse_ts(r.get("timestamp")) or found.start
    if r.get("type") == "assistant" and r.get("isApiErrorMessage") is True:
        found.failed = True
    msg = r.get("message")
    content = msg.get("content") if isinstance(msg, dict) else None
    if isinstance(content, list) and any(
        isinstance(b, dict) and b.get("type") == "tool_result" and b.get("is_error") is True
        for b in content
    ):
        found.failed = True
    return False


def head_moved_since(cwd: str, since: dt.datetime) -> bool:
    """``HEAD``'s reflog in ``cwd`` has an entry at or after ``since``: a
    commit, a checkout, a reset or a merge happened in the turn. Not a git
    directory, or no reflog: False."""
    raw = agent_host._git(cwd, "reflog", "-1", "--date=unix", "--format=%gd")
    if not raw or "@{" not in raw:
        return False
    stamp = raw.rsplit("@{", 1)[1].rstrip("}")
    if not stamp.isdigit():
        return False
    return dt.datetime.fromtimestamp(int(stamp), dt.UTC) >= since.replace(microsecond=0)


def instruction(task_id: str, note_id: str | None, held: bool) -> str:
    """What the session is told when its turn ends at a boundary. Composed
    here from two ids the server returned, each checked to be a uuid, so no
    text from the server or the transcript reaches the model through it."""
    where = (
        f"its work note {note_id} (get_note, then add a part)"
        if note_id
        else f"its work note (get_or_create_task_note with task_id='{task_id}', then add a part)"
    )
    back = (
        " The next conversation will take the task back."
        if held
        else " The task is delivered; the next conversation will not take it back."
    )
    return (
        "Mycelium restart experiment (mycelium docs/adr/0118): this turn ended at a successful "
        "boundary, and this conversation will be cleared (/clear, typed by its launcher) once "
        f"its handoff is on the server.{back} Before ending the turn, write the handoff for task "
        f"{task_id} into "
        f"{where}, passing your worker_id on the write: what was done, the exact next step, and "
        "the question you were about to ask the person, if any. Then end your turn with that "
        "question. Start no new work. If you cannot write it, just end the turn: the conversation "
        "is then not cleared."
    )


def handle(payload: dict[str, Any], env: dict[str, str] | None = None) -> dict[str, Any] | None:
    """The hook's answer to a ``Stop``, or None to let the turn end."""
    if str(payload.get("hook_event_name") or "") != "Stop":
        return None
    ref = str(payload.get("session_id") or "")
    state = agent_host.load_state(ref) if ref else None
    if state is None or state.arm != "B":
        return None
    environ = os.environ if env is None else env
    from mycelium_cli import launcher

    if not os.path.isdir(str(environ.get(launcher.ENV) or "")):
        # Not under ``mycelium claude``: nothing could type /clear, so the
        # handoff is not asked for.
        return None
    prompt_id = str(payload.get("prompt_id") or "")
    transcript = str(payload.get("transcript_path") or "")
    if not prompt_id or not transcript:
        return None
    started, failed = read_turn(transcript, prompt_id)
    if started is None:
        return None
    cwd = str(payload.get("cwd") or state.cwd or "")
    moved = bool(cwd) and head_moved_since(cwd, started)

    from mycelium_cli import reset_shadow
    from mycelium_cli import session_sync as sync

    if not sync.logged_in():
        return None
    step = sync.reset_step(state.session_id, head_moved=moved, failed=failed)
    action = str(step.get("action") or "none")
    reset_shadow.note_boundary(payload, action, step.get("reason"))
    if action != "write_handoff" or payload.get("stop_hook_active"):
        return None
    task_id = _uuid(step.get("task_id"))
    if task_id is None:
        return None
    note_id = _uuid(step.get("note_id")) if step.get("note_id") else None
    return {
        "decision": "block",
        "reason": instruction(task_id, note_id, bool(step.get("held"))),
    }
