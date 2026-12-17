"""``mycelium-hook``: the one command every agent host's hook runs
(docs/adr/0078, amendment of 2026-12-17). It reads the hook's payload on
stdin, maps it through the selected host adapter (``--host <h>``, defaulting
to ``claude_code`` for existing installations), and tells Mycelium whether
the session needs its person.

Supported built-in hosts (discovered by presence under ``mycelium_cli.hosts``):

- ``claude_code``: ``SessionStart``, ``UserPromptSubmit``, ``PostToolUse``,
  ``PostToolUseFailure``, ``Notification``, ``Stop``, ``StopFailure``,
  ``SessionEnd`` (plus ``PreCompact`` for the reset shadow).
- ``codex``: ``SessionStart``, ``UserPromptSubmit``, ``PostToolUse``,
  ``PostToolUseFailure``, ``PermissionRequest``, ``Notification``, ``Stop``,
  ``StopFailure``, ``SessionEnd``.
- ``gemini_cli``: ``SessionStart``, ``BeforeAgent``, ``AfterTool``,
  ``Notification`` (``ToolPermission``), ``AfterAgent``, ``SessionEnd``.
- ``agy``: ``SessionStart``, ``PreInvocation``, ``PostToolUse``, ``Stop``
  (strict protojson camelCase).

``--with-relay`` is how a machine opts in to messages from the sessions page
(``session_relay``, docs/adr/0079): ``install-hooks --relay`` writes it on
``SessionStart``, and the session is opened as accepting messages only when
the host supports wake and the process offers its inbox.

Two properties decide its shape.

**It never fails the session it observes.** Every error is written to the
log in the state directory and the exit code is 0. A hook that blocked or
broke the harness because Mycelium was unreachable would be uninstalled
within the hour, and rightly.

**It is cheap when there is nothing to say.** Tool-use hooks fire on every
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
from mycelium_cli.agent_host import AgentHostAdapter, HookEvent, HookEventKind, HostId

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

#: Every Claude Code event this hook reads. ``install-hooks`` must write
#: each of them, and a test holds it to that: an event read here and never
#: installed is a branch that never runs.
READS: frozenset[str] = agent_host.get_host(HostId.CLAUDE_CODE.value).hook_events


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


def desired(
    event: str, payload: dict[str, Any], *, host: str = HostId.CLAUDE_CODE.value
) -> tuple[str, str | None] | None:
    """The attention an event means for ``host``, or None when it means nothing new."""
    adapter = agent_host.get_host(host)
    parsed = adapter.parse_hook({"hook_event_name": event, "session_id": "_", **payload})
    if parsed.kind is HookEventKind.ATTENTION and parsed.attention is not None:
        return parsed.attention, parsed.blocked_on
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


def turn_key(
    event: str, payload: dict[str, Any], *, host: str = HostId.CLAUDE_CODE.value
) -> str | None:
    """The turn an event begins or ends, as the server pairs a prompt with
    its answer (docs/adr/0079, amendment of 2026-12-08)."""
    adapter = agent_host.get_host(host)
    parsed = adapter.parse_hook({"hook_event_name": event, "session_id": "_", **payload})
    return parsed.turn_key


def _redact_exchange(event: HookEvent) -> dict[str, str]:
    if not event.prompt and not event.reply:
        return {}
    # Deferred import: keep the no-change tool-call fast path stdlib-only.
    from mycelium_cli import redact

    out: dict[str, str] = {}
    if event.prompt:
        out["prompt"] = redact.redact(event.prompt)[:MAX_PROMPT_CHARS]
    if event.reply:
        out["reply"] = clip(redact.redact(event.reply), MAX_REPLY_CHARS, head=_REPLY_HEAD)
    return out


def turn_text(
    event: str, payload: dict[str, Any], *, host: str = HostId.CLAUDE_CODE.value
) -> dict[str, str]:
    """The exchange an event carries, redacted and clipped, as the report's
    keyword: the prompt a turn begins with, or the answer it ends with
    (docs/adr/0079, amendment of 2026-12-08)."""
    adapter = agent_host.get_host(host)
    parsed = adapter.parse_hook({"hook_event_name": event, "session_id": "_", **payload})
    return _redact_exchange(parsed)


def context_for_agent(
    session: dict[str, Any],
    key: str,
    resume: dict[str, Any] | None = None,
    *,
    host_display: str = "Claude Code",
) -> str:
    """What the agent inside the session is told at its start. Short, and it
    names the one action it asks for, because it is read by a model at the
    top of every session. A session a reset started is also told what to
    take back and where its handoff is (docs/adr/0119 section 6); the ids in
    it are the server's, each checked to be a uuid."""
    project = session.get("project") or "this project"
    text = (
        f"Mycelium has registered this {host_display} session ({project}) so the person can see "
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


def _start(
    adapter: AgentHostAdapter,
    event: HookEvent,
    payload: dict[str, Any],
    *,
    relay: bool,
) -> int:
    # Deferred imports: keep the no-change tool-call fast path stdlib-only.
    from mycelium_cli import session_relay
    from mycelium_cli import session_sync as sync
    from mycelium_cli.http import CLIError

    if not sync.logged_in():
        log("SessionStart: the CLI is not logged in; run `mycelium auth login`")
        return 0
    ref = event.host_ref
    cwd = event.cwd
    inbox = (
        session_relay.Inbox.from_env(os.environ) if relay and adapter.capabilities.wake else None
    )
    cleared = _cleared_for_reset(payload) if adapter.host_id == HostId.CLAUDE_CODE.value else None
    succeeds, succeeds_prompt = cleared if cleared else (None, None)
    try:
        session, key, resume = sync.open_session(
            ref,
            cwd,
            agent=adapter.host_id,
            model=event.model,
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
        session, key, resume = sync.open_session(
            ref, cwd, agent=adapter.host_id, model=event.model, accepts_messages=inbox is not None
        )
    if succeeds:
        # Deferred import: reset_shadow is only needed for restart-experiment sessions.
        from mycelium_cli import reset_shadow

        reset_shadow.note_successor(payload, succeeds, opened=resume is not None)
        _tell_launcher(succeeds, session["id"] if resume is not None else None, ref)

    ctx = context_for_agent(session, key, resume, host_display=adapter.display_name)
    start_out = adapter.format_start_output(ctx)
    if start_out.env_file_var:
        env_file = os.environ.get(start_out.env_file_var)
        if env_file:
            with open(env_file, "a", encoding="utf-8") as f:
                f.write(f"export {ENV_SESSION_KEY}={shlex.quote(key)}\n")
    if start_out.stdout_payload is not None:
        json.dump(start_out.stdout_payload, sys.stdout)
    if inbox is not None:
        session_relay.point(inbox.host_pid, ref)
        _detached("--relay")
    if adapter.capabilities.live_registry:
        if adapter.host_id == HostId.CLAUDE_CODE.value:
            _detached("--reconcile")
        else:
            _detached("--reconcile", host=adapter.host_id)
    return 0


def _cleared_for_reset(payload: dict[str, Any]) -> tuple[str, str] | None:
    """The session a reset ended and the turn it was decided at, when this
    ``SessionStart`` is the new conversation the launcher's ``/clear``
    started (docs/adr/0119 section 6): source ``clear``, and the launcher's
    record of the clear it typed, which is taken here so no later ``/clear``
    reads it again. Any other start succeeds nothing."""
    # Deferred import: launcher is only needed on /clear succession starts.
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
    # Deferred import: launcher is only needed when running under mycelium claude.
    from mycelium_cli import launcher

    d = os.environ.get(launcher.ENV)
    if not d:
        return
    sent = launcher.report_start(d, previous=previous, session_id=successor, host_ref=host_ref)
    if sent.conn is not None:
        _HELD.append(sent.conn)
    if sent.answer.get("accepted") is not True:
        log(f"SessionStart: the launcher did not take the start: {sent.answer.get('reason')}")


def _detached(mode: str, *, host: str | None = None) -> None:
    """Run this module in ``mode`` in its own process, so a hook that must
    answer at once (SessionStart injects context, synchronously) waits for
    neither the registry nor the server. It inherits the environment, which
    is where the relay finds the session's inbox."""
    argv = [sys.executable, "-m", "mycelium_cli.session_hook", mode]
    if host:
        argv.extend(["--host", host])
    try:
        subprocess.Popen(  # noqa: S603  # this interpreter, this module and literal mode/host flags; no shell
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError as exc:
        log(f"{mode}: could not start: {exc}")


def _shadow(event: str, payload: dict[str, Any]) -> None:
    """The reset shadow sees every Claude Code event first. A fault in it is
    logged and goes no further: it must not stop the report of whether the
    session needs its person."""
    try:
        # Deferred import: reset_shadow is only needed for Claude Code hooks.
        from mycelium_cli import reset_shadow

        reset_shadow.observe(event, payload)
    except Exception as exc:  # the shadow never costs the session its attention report
        log(f"reset shadow: {type(exc).__name__}: {exc}")


def handle(
    payload: dict[str, Any],
    *,
    relay: bool = False,
    host: str = HostId.CLAUDE_CODE.value,
    adapter: AgentHostAdapter | None = None,
) -> int:
    resolved = adapter if adapter is not None else agent_host.get_host(host)
    parsed = resolved.parse_hook(payload, state=None)
    if not parsed.host_ref:
        return 0
    state = agent_host.load_state(parsed.host_ref)
    if state is not None:
        parsed = resolved.parse_hook(payload, state=state)

    is_claude = resolved.host_id == HostId.CLAUDE_CODE.value
    if parsed.kind is HookEventKind.START:
        # The shadow's record of a start comes after the open, which is what
        # writes the arm the server drew into the state file the record reads
        # (docs/adr/0119 section 7); and it is written whether or not the
        # open succeeded.
        try:
            return _start(resolved, parsed, payload, relay=relay)
        finally:
            if is_claude:
                _shadow(parsed.raw_event, payload)
    if is_claude:
        _shadow(parsed.raw_event, payload)
    if parsed.kind is HookEventKind.NOOP:
        return 0
    if parsed.kind is HookEventKind.CLOSE:
        # Deferred import: keep the no-change tool-call fast path stdlib-only.
        from mycelium_cli import session_sync as sync

        if sync.logged_in():
            sync.close(parsed.host_ref)
        return 0
    if parsed.kind is HookEventKind.PERSON_IDLE:
        return _person_idle(parsed.host_ref, parsed.cwd, agent=resolved.host_id)
    if parsed.kind is not HookEventKind.ATTENTION or parsed.attention is None:
        return 0

    exchange = _redact_exchange(parsed)
    unchanged = state is not None and state.sent == f"{parsed.attention}:{parsed.blocked_on or ''}"
    model_changed = bool(parsed.model and (state is None or state.model != parsed.model))
    if not unchanged or exchange or model_changed:
        # Deferred import: keep the no-change tool-call fast path stdlib-only.
        from mycelium_cli import session_sync as sync

        if not sync.logged_in():
            return 0
        # Only the keywords the event carries: the report sends what it is
        # given, and a key it is not given stays off the wire.
        named: dict[str, Any] = {
            **exchange,
            **({"turn": parsed.turn_key} if parsed.turn_key else {}),
            **({"model": parsed.model} if parsed.model else {}),
            **({"prompt_hash": parsed.prompt_hash} if parsed.prompt_hash else {}),
        }
        sync.report(
            parsed.host_ref,
            parsed.cwd,
            parsed.attention,
            parsed.blocked_on,
            agent=resolved.host_id,
            **named,
        )
    if parsed.is_turn_end and resolved.capabilities.live_registry:
        # Deferred import: keep the no-change tool-call fast path stdlib-only.
        from mycelium_cli import session_sync as sync

        sync.reconcile(host=resolved.host_id)
    return 0


def _person_idle(ref: str, cwd: str, *, agent: str = HostId.CLAUDE_CODE.value) -> int:
    """Repeat the wait this machine last sent for the session, saying its
    person is away. Nothing when the last thing sent was not a wait: the
    hook never invents an attention it did not see."""
    state = agent_host.load_state(ref)
    if state is None or not state.sent:
        return 0
    attention, _, blocked_on = state.sent.partition(":")
    if attention not in ("your_turn", "blocked"):
        return 0
    # Deferred import: keep the no-change tool-call fast path stdlib-only.
    from mycelium_cli import session_sync as sync

    if not sync.logged_in():
        return 0
    sync.report(
        ref,
        cwd,
        attention,
        blocked_on or None,
        agent=agent,
        person_idle=True,
    )
    return 0


def _parse_argv(args: list[str]) -> tuple[str, list[str]]:
    """Extract ``--host <h>`` (or ``--host=<h>``), defaulting to ``claude_code``."""
    host = HostId.CLAUDE_CODE.value
    rest: list[str] = []
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--host":
            if i + 1 >= len(args):
                raise ValueError("--host requires a host name")
            host = args[i + 1].strip()
            i += 2
            continue
        if arg.startswith("--host="):
            host = arg.split("=", 1)[1].strip()
            i += 1
            continue
        rest.append(arg)
        i += 1
    return host, rest


def main(argv: list[str] | None = None) -> int:
    raw_args = sys.argv[1:] if argv is None else argv
    try:
        host, args = _parse_argv(raw_args)
        if args == ["--reconcile"]:
            # Deferred import: keep the no-change tool-call fast path stdlib-only.
            from mycelium_cli import session_sync as sync

            if sync.logged_in():
                sync.reconcile(host=host)
            return 0
        if args == ["--boundary"]:
            # Deferred import: boundary hook only runs on synchronous Claude Stop.
            from mycelium_cli import session_boundary

            raw = sys.stdin.read()
            payload = json.loads(raw) if raw.strip() else {}
            answer = session_boundary.handle(payload) if isinstance(payload, dict) else None
            if answer is not None:
                json.dump(answer, sys.stdout)
            return 0
        if args == ["--relay"]:
            # Deferred import: relay only runs when launched from SessionStart.
            from mycelium_cli import session_relay

            inbox = session_relay.Inbox.from_env(os.environ)
            if inbox is not None:
                session_relay.run(inbox)
            return 0
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
        if not isinstance(payload, dict):
            return 0
        return handle(payload, relay=args == ["--with-relay"], host=host)
    except Exception as exc:  # the hook never fails the session it observes
        log(f"{type(exc).__name__}: {exc}\n{traceback.format_exc(limit=3)}")
        return 0


if __name__ == "__main__":
    sys.exit(main())
