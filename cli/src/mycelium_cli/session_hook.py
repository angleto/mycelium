"""``mycelium-hook``: the one command every Claude Code hook runs
(docs/adr/0078). It reads the hook's payload on stdin and tells Mycelium
whether the session needs its person.

| hook | what is sent |
|---|---|
| SessionStart | the session is opened, the agent is told its join key, the relay starts |
| UserPromptSubmit | working, with the person's prompt, redacted |
| PostToolUse, PostToolUseFailure | working |
| Notification permission_prompt | blocked on a permission |
| Notification elicitation_dialog | blocked on a question |
| Notification idle_prompt | the wait already sent, and that its person has not typed since |
| Stop | your turn, with the agent's last answer, redacted; and the machine's live sessions |
| StopFailure | your turn; and the machine's live sessions |
| SessionEnd | the session is closed |
| PreCompact | nothing to the server; the reset shadow records the compaction |

The machine's live sessions are sent at most once a minute.

``--with-relay`` is how a machine opts in to messages from the sessions page
(``session_relay``, docs/adr/0079): ``install-hooks --relay`` writes it on
``SessionStart``, and the session is opened as accepting messages only when
the process also offers its inbox.

In a project the person allowed, every event also passes through the reset
shadow (``reset_shadow``, docs/adr/0081), which writes a local record and
sends nothing.

``--boundary`` is the boundary rule's synchronous ``Stop`` hook
(``session_boundary``, docs/adr/0119): in arm B of the restart experiment it
asks the session for its handoff at a successful boundary, and lets the
server queue the reset once the handoff is there.

Two properties decide its shape.

**It never fails the session it observes.** Every error is written to the
log in the state directory and the exit code is 0. A hook that blocked or
broke Claude Code because Mycelium was unreachable would be uninstalled
within the hour, and rightly.

**It is cheap when there is nothing to say.** ``PostToolUse`` fires on every
tool call. The decision is made with the standard library and a state file;
only a change of state imports the HTTP client, which is most of the CLI's
start-up time (0.7 to 0.9 s against 0.1 s, measured 2026-11-26).
"""

from __future__ import annotations

import datetime as dt
import json
import os
import shlex
import subprocess
import sys
import traceback
import uuid
from typing import Any

from mycelium_cli import agent_host

#: The variable the agent's shell gets the join key in; read by
#: ``mycelium worker open``. Not imported from ``cmds.worker``, which pulls
#: in typer and the HTTP client on the hook's fast path.
ENV_SESSION_KEY = "MYCELIUM_SESSION_KEY"


#: The longest prompt and answer the server keeps
#: (``models/agent_session_exchange`` in the core); a test holds the two
#: sides together. A longer answer keeps its head and its end, where its
#: status and its question are.
MAX_PROMPT_CHARS = 4000
MAX_REPLY_CHARS = 16000
_REPLY_HEAD = 4000

#: What the hook sends for each event, before reading the payload further.
_WORKING = ("working", None)
_YOUR_TURN = ("your_turn", None)

#: ``notification_type`` values that mean the session cannot go on. Others
#: (auth, quota) say nothing about whether the person is needed beyond what
#: is already known; ``idle_prompt`` says something else, below.
_BLOCKING_NOTIFICATIONS = {
    "permission_prompt": ("blocked", "permission"),
    "elicitation_dialog": ("blocked", "question"),
    "elicitation_url_dialog": ("blocked", "question"),
}


#: Claude Code sends it about a minute after a turn ends when its person has
#: typed nothing since (and no background agent still runs). It is not a new
#: attention: it says the person is away from a wait already reported, which
#: is what lets the server tell them on their phone and not while they sit
#: at the keyboard (docs/adr/0104, amendment of 2026-12-13).
_IDLE_NOTIFICATION = "idle_prompt"


def log(message: str) -> None:
    try:
        p = agent_host.log_path()
        p.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        # Kept short: the log is for "why does my session not show", and a
        # line per failure with the time answers it.
        if p.exists() and p.stat().st_size > 256_000:
            p.write_text("", encoding="utf-8")
        with p.open("a", encoding="utf-8") as f:
            f.write(f"{dt.datetime.now().isoformat(timespec='seconds')} {message}\n")
    except OSError:
        pass


#: Every event ``desired`` and ``handle`` read. ``install-hooks`` must write
#: each of them, and a test holds it to that: an event read here and never
#: installed is a branch that never runs.
READS: frozenset[str] = frozenset(
    {
        "SessionStart",
        "SessionEnd",
        "UserPromptSubmit",
        "PostToolUse",
        "PostToolUseFailure",
        "Notification",
        "Stop",
        "StopFailure",
    }
)


def desired(event: str, payload: dict[str, Any]) -> tuple[str, str | None] | None:
    """The attention an event means, or None when it means nothing new."""
    if event in ("UserPromptSubmit", "PostToolUse", "PostToolUseFailure"):
        return _WORKING
    if event in ("Stop", "StopFailure"):
        return _YOUR_TURN
    if event == "Notification":
        return _BLOCKING_NOTIFICATIONS.get(str(payload.get("notification_type") or ""))
    return None


def clip(text: str, limit: int, *, head: int) -> str:
    """At most ``limit`` characters: the first ``head`` and the end, with a
    mark between. The status of an answer is in its first line and its
    question at its end, so a long middle is what goes."""
    if len(text) <= limit:
        return text
    gap = "\n\n[…]\n\n"
    tail = limit - head - len(gap)
    return text[:head] + gap + text[-tail:]


#: The events that begin or end a turn, and so name it.
_TURN_EVENTS = frozenset({"UserPromptSubmit", "Stop", "StopFailure"})


def turn_key(event: str, payload: dict[str, Any]) -> str | None:
    """The turn an event begins or ends, as the server pairs a prompt with
    its answer (docs/adr/0079, amendment of 2026-12-08).

    It is ``prompt_id``, which Claude Code passes to ``UserPromptSubmit``
    and again, the same value, to the ``Stop`` of that turn: measured on
    2.1.340, in print mode over two turns and interactively over a typed
    prompt and one written into the session's inbox, each turn a new id. The
    hooks are asynchronous, so the server cannot pair them by arrival. A host
    that passes no id sends no key, and the server then pairs an answer with
    a prompt only when no other prompt arrived in between."""
    if event not in _TURN_EVENTS:
        return None
    return str(payload.get("prompt_id") or "").strip() or None


def turn_text(event: str, payload: dict[str, Any]) -> dict[str, str]:
    """The exchange an event carries, redacted and clipped, as the report's
    keyword: the prompt a turn begins with, or the answer it ends with
    (docs/adr/0079, amendment of 2026-12-08). Every prompt and every answer
    is sent, even when the attention did not change: the row shows the last
    turn, and a turn that is not sent leaves the previous one on it.

    The answer is ``last_assistant_message``, which Claude Code passes to
    ``Stop`` (measured on 2.1.340). A host that does not pass it sends no
    answer, and the row shows the prompt alone."""
    from mycelium_cli import redact

    if event == "UserPromptSubmit":
        prompt = str(payload.get("prompt") or "").strip()
        if prompt:
            return {"prompt": redact.redact(prompt)[:MAX_PROMPT_CHARS]}
    if event == "Stop":
        reply = str(payload.get("last_assistant_message") or "").strip()
        if reply:
            return {"reply": clip(redact.redact(reply), MAX_REPLY_CHARS, head=_REPLY_HEAD)}
    return {}


def context_for_agent(
    session: dict[str, Any], key: str, resume: dict[str, Any] | None = None
) -> str:
    """What the agent inside the session is told at its start. Short, and it
    names the one action it asks for, because it is read by a model at the
    top of every session. A session a reset started is also told what to
    take back and where its handoff is (docs/adr/0119 section 6); the ids in
    it are the server's, each checked to be a uuid."""
    project = session.get("project") or "this project"
    text = (
        f"Mycelium has registered this Claude Code session ({project}) so the person can see "
        "from the Mycelium sessions page whether it is waiting for them and what it is "
        "working on. When you open your Mycelium worker, pass "
        f"join_key='{key}' to worker_open so the tasks you hold show on this session's row. "
        "The key grants nothing else. The mycelium CLI in this session's shell joins on its "
        "own. If worker_open refuses the key as unknown, open the worker without it and tell "
        "the person the session is not joined."
    )
    task_id = _as_uuid((resume or {}).get("task_id"))
    if task_id is None:
        return text
    note_id = _as_uuid((resume or {}).get("note_id"))
    where = (
        f"the work note {note_id}"
        if note_id
        else f"the task's work note (get_or_create_task_note with task_id='{task_id}')"
    )
    retake = (
        f"Then take the task back: task_lease_acquire(task_id='{task_id}', worker_id=<yours>). "
        "If it answers task.lease.held_by_other, someone took it in between: say so to the "
        "person and do not work on it. "
        if (resume or {}).get("retake")
        else ""
    )
    return (
        f"{text}\n\nThis conversation was started by Mycelium's restart experiment (mycelium "
        "docs/adr/0119): it typed /clear after the previous conversation reached a successful "
        f"boundary of task {task_id}. At your first turn, open your worker with the join key "
        f"above. {retake}Read the handoff the previous conversation wrote in {where}: its last "
        "part. Ask the person the question it records, if any, and go no further without "
        "their answer."
    )


def _as_uuid(value: Any) -> str | None:
    try:
        return str(uuid.UUID(str(value)))
    except ValueError:
        return None


def _start(payload: dict[str, Any], *, relay: bool) -> int:
    from mycelium_cli import session_relay
    from mycelium_cli import session_sync as sync
    from mycelium_cli.http import CLIError

    if not sync.logged_in():
        log("SessionStart: the CLI is not logged in; run `mycelium auth login`")
        return 0
    ref = str(payload.get("session_id") or "")
    cwd = str(payload.get("cwd") or "")
    inbox = session_relay.Inbox.from_env(os.environ) if relay else None
    cleared = _cleared_for_reset(payload)
    succeeds, succeeds_prompt = cleared if cleared else (None, None)
    try:
        session, key, resume = sync.open_session(
            ref,
            cwd,
            accepts_messages=inbox is not None,
            succeeds=succeeds,
            succeeds_prompt=succeeds_prompt,
        )
    except CLIError as exc:
        if not succeeds or sync.SUCCESSION_INVALID not in str(exc):
            raise
        # The server does not recognise the succession: the session opens as
        # any other, and takes nothing back; the log says why.
        log(f"SessionStart: succession of {succeeds} refused: {exc}")
        session, key, resume = sync.open_session(ref, cwd, accepts_messages=inbox is not None)
    if succeeds:
        from mycelium_cli import reset_shadow

        reset_shadow.note_successor(payload, succeeds, opened=resume is not None)
        _tell_launcher(succeeds, session["id"] if resume is not None else None, ref)
    env_file = os.environ.get("CLAUDE_ENV_FILE")
    if env_file:
        with open(env_file, "a", encoding="utf-8") as f:
            f.write(f"export {ENV_SESSION_KEY}={shlex.quote(key)}\n")
    json.dump(
        {
            "hookSpecificOutput": {
                "hookEventName": "SessionStart",
                "additionalContext": context_for_agent(session, key, resume),
            }
        },
        sys.stdout,
    )
    if inbox is not None:
        session_relay.point(inbox.host_pid, ref)
        _detached("--relay")
    _detached("--reconcile")
    return 0


def _cleared_for_reset(payload: dict[str, Any]) -> tuple[str, str] | None:
    """The session a reset ended and the turn it was decided at, when this
    ``SessionStart`` is the new conversation the launcher's ``/clear``
    started (docs/adr/0119 section 6): source ``clear``, and the launcher's
    record of the clear it typed, which is taken here so no later ``/clear``
    reads it again. Any other start succeeds nothing."""
    from mycelium_cli import launcher

    d = os.environ.get(launcher.ENV)
    if payload.get("source") != "clear" or not d:
        return None
    cleared = os.path.join(d, launcher.CLEARED)
    try:
        with open(cleared, encoding="utf-8") as f:
            record = json.load(f)
        os.unlink(cleared)
    except (OSError, ValueError):
        return None
    if not isinstance(record, dict):
        return None
    sid = _as_uuid(record.get("session_id"))
    prompt = record.get("prompt_id")
    if sid is None or not isinstance(prompt, str) or not prompt:
        return None
    return sid, prompt


#: The connection to the launcher a successor's start was reported over,
#: held until this process exits: the launcher reads its end as this hook's
#: exit, and only then prompts the successor.
_HELD: list[Any] = []


def _tell_launcher(previous: str, successor: str | None, host_ref: str) -> None:
    """Tell the launcher whose ``/clear`` started this conversation what the
    server answered its succession, so it prompts an accepted successor
    once this hook has exited."""
    from mycelium_cli import launcher

    d = os.environ.get(launcher.ENV)
    if not d:
        return
    sent = launcher.report_start(d, previous=previous, session_id=successor, host_ref=host_ref)
    if sent.conn is not None:
        _HELD.append(sent.conn)
    if sent.answer.get("accepted") is not True:
        log(f"SessionStart: the launcher did not take the start: {sent.answer.get('reason')}")


def _detached(mode: str) -> None:
    """Run this module in ``mode`` in its own process, so a hook that must
    answer at once (SessionStart injects context, synchronously) waits for
    neither the registry nor the server. It inherits the environment, which
    is where the relay finds the session's inbox."""
    try:
        subprocess.Popen(  # noqa: S603  # this interpreter, this module and a literal mode; no shell
            [sys.executable, "-m", "mycelium_cli.session_hook", mode],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError as exc:
        log(f"{mode}: could not start: {exc}")


def _shadow(event: str, payload: dict[str, Any]) -> None:
    """The reset shadow sees every event first. A fault in it is logged and
    goes no further: it must not stop the report of whether the session
    needs its person."""
    try:
        from mycelium_cli import reset_shadow

        reset_shadow.observe(event, payload)
    except Exception as exc:  # the shadow never costs the session its attention report
        log(f"reset shadow: {type(exc).__name__}: {exc}")


def handle(payload: dict[str, Any], *, relay: bool = False) -> int:
    event = str(payload.get("hook_event_name") or "")
    ref = str(payload.get("session_id") or "")
    if not ref:
        return 0
    if event == "SessionStart":
        # The shadow's record of a start comes after the open, which is what
        # writes the arm the server drew into the state file the record reads
        # (docs/adr/0119 section 7); and it is written whether or not the
        # open succeeded.
        try:
            return _start(payload, relay=relay)
        finally:
            _shadow(event, payload)
    _shadow(event, payload)
    # After the shadow, which reads events of its own (PreCompact). A branch
    # below for an event missing from READS never runs, and its test says so.
    if event not in READS:
        return 0
    if event == "SessionEnd":
        from mycelium_cli import session_sync as sync

        if sync.logged_in():
            sync.close(ref)
        return 0
    if event == "Notification" and payload.get("notification_type") == _IDLE_NOTIFICATION:
        return _person_idle(ref, payload)
    want = desired(event, payload)
    if want is None:
        return 0
    exchange = turn_text(event, payload)
    key = turn_key(event, payload)
    state = agent_host.load_state(ref)
    unchanged = state is not None and state.sent == f"{want[0]}:{want[1] or ''}"
    if not unchanged or exchange:
        from mycelium_cli import session_sync as sync

        if not sync.logged_in():
            return 0
        # Only the keywords the event carries: the report sends what it is
        # given, and a key it is not given stays off the wire.
        named: dict[str, Any] = {**exchange, **({"turn": key} if key else {})}
        sync.report(ref, str(payload.get("cwd") or ""), want[0], want[1], **named)
    if event in ("Stop", "StopFailure"):
        from mycelium_cli import session_sync as sync

        sync.reconcile()
    return 0


def _person_idle(ref: str, payload: dict[str, Any]) -> int:
    """Repeat the wait this machine last sent for the session, saying its
    person is away. Nothing when the last thing sent was not a wait: the
    hook never invents an attention it did not see."""
    state = agent_host.load_state(ref)
    if state is None or not state.sent:
        return 0
    attention, _, blocked_on = state.sent.partition(":")
    if attention not in ("your_turn", "blocked"):
        return 0
    from mycelium_cli import session_sync as sync

    if not sync.logged_in():
        return 0
    sync.report(
        ref,
        str(payload.get("cwd") or ""),
        attention,
        blocked_on or None,
        person_idle=True,
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    try:
        if args == ["--reconcile"]:
            from mycelium_cli import session_sync as sync

            if sync.logged_in():
                sync.reconcile()
            return 0
        if args == ["--boundary"]:
            from mycelium_cli import session_boundary

            raw = sys.stdin.read()
            payload = json.loads(raw) if raw.strip() else {}
            answer = session_boundary.handle(payload) if isinstance(payload, dict) else None
            if answer is not None:
                json.dump(answer, sys.stdout)
            return 0
        if args == ["--relay"]:
            from mycelium_cli import session_relay

            inbox = session_relay.Inbox.from_env(os.environ)
            if inbox is not None:
                session_relay.run(inbox)
            return 0
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
        if not isinstance(payload, dict):
            return 0
        return handle(payload, relay=args == ["--with-relay"])
    except Exception as exc:  # the hook never fails the session it observes
        log(f"{type(exc).__name__}: {exc}\n{traceback.format_exc(limit=3)}")
        return 0


if __name__ == "__main__":
    sys.exit(main())
