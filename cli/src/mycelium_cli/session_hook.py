"""``mycelium-hook``: the one command every agent host's hook runs
(docs/adr/0078, amendment of 2026-12-17). It reads the hook's payload on
stdin, maps it through the selected host adapter (``--host <h>``, defaulting
to ``claude_code`` for existing installations), and tells Mycelium whether
the session needs its person.

Supported built-in hosts (modules of ``agent_harness_adapters.hosts``):

- ``claude_code``: ``SessionStart``, ``UserPromptSubmit``, ``PostToolUse``,
  ``PostToolUseFailure``, ``Notification``, ``Stop``, ``StopFailure``,
  ``SessionEnd`` (plus ``PreCompact`` for the reset shadow).
- ``codex``: ``SessionStart``, ``UserPromptSubmit``, ``PostToolUse``,
  ``PermissionRequest``, ``Stop``, ``Interrupt``, ``SessionEnd``.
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
tool call. The decision is made from two small files, the session's state and
the shadow's switches. What it takes to act on it is imported where it is used:
the HTTP client above all, which is most of the CLI's start-up time (0.7 to
0.9 s against 0.1 s, measured 2026-11-26), and the parts of the standard
library a silent event has no use for, which were two thirds of what was left
(a test holds the list).
"""

from __future__ import annotations

import json
import os
import sys
import time
from collections.abc import Callable
from typing import Any, NamedTuple

from agent_harness_adapters import discovery
from agent_harness_adapters.adapter import AgentHostAdapter
from agent_harness_adapters.vocabulary import HookEvent, HookEventKind, HostId, StartSource
from mycelium_cli import hook_entry, hook_state, shadow_switches
from mycelium_cli.hook_state import log
from mycelium_cli.paths import state_file

#: The variable the agent's shell gets the join key in; read by
#: ``mycelium worker open``. Not imported from ``cmds.worker``, which pulls
#: in typer and the HTTP client on the hook's fast path.
ENV_SESSION_KEY = "MYCELIUM_SESSION_KEY"

#: What a process that a delivering hook left behind does with the event that
#: hook had: report it, as an entry without ``--deliver`` does; make good the
#: opening of the session, which was stopped; or only record it for the reset
#: shadow, a start having been reported already.
OBSERVE = "--observe"
REOPEN = "--reopen"
SHADOW = "--shadow"
#: Ask the hub what this machine's deliverer is to deliver.
REFRESH = "--refresh-methods"

#: The longest prompt and answer the server keeps
#: (``models/agent_session_exchange`` in the core); a test holds the two
#: sides together. A longer answer keeps its head and its end, where its
#: status and its question are.
MAX_PROMPT_CHARS = 4000
MAX_REPLY_CHARS = 16000
_REPLY_HEAD = 4000


def desired(
    event: str, payload: dict[str, Any], *, host: str = HostId.CLAUDE_CODE.value
) -> tuple[str, str | None] | None:
    """The attention an event means for ``host``, or None when it means nothing new."""
    adapter = discovery.get_host(host)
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
    adapter = discovery.get_host(host)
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
    adapter = discovery.get_host(host)
    parsed = adapter.parse_hook({"hook_event_name": event, "session_id": "_", **payload})
    return _redact_exchange(parsed)


def context_for_agent(
    session: dict[str, Any],
    key: str,
    composed: str | None,
    *,
    host_display: str = "Claude Code",
    in_shell: bool = True,
) -> str:
    """What the agent inside the session is told at its start: the key its
    worker joins the session with, which only this machine holds, and then
    the server's composition as it came (docs/adr/0127). Nothing about the
    work is written here, for the successor of a reset either: a second text
    would be a second rule. ``composed`` None: the server did not answer it,
    and the agent is told how to ask. ``in_shell`` False: this text comes from
    an event that cannot give the key to the agent's shell."""
    project = session.get("project") or "this project"
    shell = (
        "The mycelium CLI in this session's shell joins on its own. "
        if in_shell
        else f"In a shell, export it as {ENV_SESSION_KEY} before you use the mycelium CLI. "
    )
    registered = (
        f"Mycelium has registered this {host_display} session ({project}) so the person can see "
        "from the Mycelium sessions page whether it is waiting for them and what it is "
        "working on. When you open your Mycelium worker, pass "
        f"join_key='{key}' to worker_open so the tasks you hold show on this session's row. "
        f"The key grants nothing else. {shell}If worker_open refuses the key as unknown, open "
        "the worker without it and tell the person the session is not joined."
    )
    return f"{registered}\n\n{composed or _NOT_COMPOSED}"


#: Said when the start context could not be read, so its absence is not taken
#: for a project with nothing to do.
_NOT_COMPOSED = (
    "Mycelium's context for this start could not be read. When the person names a project, "
    "pass it to whoami(project='<name>', role='implement' or 'verify')."
)


def _composed(session_id: str) -> str | None:
    # Deferred import: keep the no-change tool-call fast path stdlib-only.
    from mycelium_cli import session_sync as sync

    try:
        return sync.start_context(session_id)
    except Exception as exc:  # the session is open and its key must reach the agent regardless
        log(f"SessionStart: no start context: {type(exc).__name__}: {exc}")
        return None


def _as_uuid(value: Any) -> str | None:
    # Deferred import: only a start that follows a reset asks.
    import uuid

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
    written: Callable[[], None] = lambda: None,
) -> int:
    """Open the session and hand its agent the start text. ``written`` is
    called once there is nothing left to hand over, the text being out or
    there being none; not when the opening failed."""
    # Deferred imports: keep the no-change tool-call fast path stdlib-only.
    import shlex

    from mycelium_cli import session_relay
    from mycelium_cli import session_sync as sync
    from mycelium_cli.http import CLIError

    if not sync.logged_in():
        log("SessionStart: the CLI is not logged in; run `mycelium auth login`")
        written()
        return 0
    ref = event.host_ref
    cwd = event.cwd
    inbox = (
        session_relay.Inbox.from_env(os.environ) if relay and adapter.capabilities.wake else None
    )
    cleared = _cleared_for_reset(payload) if adapter.host_id == HostId.CLAUDE_CODE.value else None
    start = _start_source(event.source)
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
            start=start,
            reports_person_prompts=event.reports_person_prompts,
        )
    except CLIError as exc:
        if not succeeds or sync.SUCCESSION_INVALID not in str(exc):
            raise
        # The server does not recognise the succession: the session opens as
        # any other, and takes nothing back; the log says why.
        log(f"SessionStart: succession of {succeeds} refused: {exc}")
        session, key, resume = sync.open_session(
            ref,
            cwd,
            agent=adapter.host_id,
            model=event.model,
            accepts_messages=inbox is not None,
            start=start,
            reports_person_prompts=event.reports_person_prompts,
        )
    if succeeds:
        # Deferred import: reset_shadow is only needed for restart-experiment sessions.
        from mycelium_cli import reset_shadow

        reset_shadow.note_successor(payload, succeeds, opened=resume is not None)
        _tell_launcher(succeeds, session["id"] if resume is not None else None, ref)

    ctx = context_for_agent(
        session, key, _composed(str(session["id"])), host_display=adapter.display_name
    )
    start_out = adapter.format_start_output(ctx)
    if start_out.env_file_var:
        env_file = os.environ.get(start_out.env_file_var)
        if env_file:
            with open(env_file, "a", encoding="utf-8") as f:
                f.write(f"export {ENV_SESSION_KEY}={shlex.quote(key)}\n")
    if start_out.stdout_payload is not None:
        json.dump(start_out.stdout_payload, sys.stdout)
        sys.stdout.flush()
    written()
    if inbox is not None:
        session_relay.point(inbox.host_pid, ref)
        _detached("--relay")
    if adapter.capabilities.live_registry:
        if adapter.host_id == HostId.CLAUDE_CODE.value:
            _detached("--reconcile")
        else:
            _detached("--reconcile", host=adapter.host_id)
    return 0


def _start_source(raw: str | None) -> StartSource | None:
    """The host's reason for this start, when it is one the server knows."""
    if raw is None:
        return None
    try:
        return StartSource(raw)
    except ValueError:
        log(f"SessionStart: source {raw!r} is not one the server knows; sent without it")
        return None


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


def _detached(*modes: str, host: str | None = None, payload: dict[str, Any] | None = None) -> None:
    """Run this module in ``modes`` in its own process, so a hook that must
    answer at once (SessionStart injects context, synchronously) waits for
    neither the registry nor the server. It inherits the environment, which
    is where the relay finds the session's inbox, and no stream of the hook's;
    it reads ``payload`` on its own.

    A new interpreter and not a fork of this one, which would save its start:
    the HTTP client looks up the system's proxies, and macOS may stop a
    process that does that after a fork (Python's documentation warns of it;
    not tried here).

    ``-P`` because this process starts in the session's directory, and ``-m``
    alone puts the working directory first on the import path: a ``json.py``
    in a repository somebody else wrote ran here, with the person's token at
    hand (task eb4ea7c0). Not ``-I``, which would also drop a ``PYTHONPATH``
    the person set, and with it an installation that relies on one: a
    directory named there stays on the path, whoever wrote it."""
    # Deferred import: a silent event starts no process.
    import subprocess

    argv = [sys.executable, "-P", "-m", "mycelium_cli.session_hook", *modes]
    if host:
        argv.extend(["--host", host])
    stdin: int | None = None
    try:
        stdin = subprocess.DEVNULL if payload is None else _unlinked(json.dumps(payload))
        subprocess.Popen(  # noqa: S603  # this interpreter, this module and literal mode/host flags; no shell
            argv,
            stdin=stdin,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError as exc:
        log(f"{' '.join(modes)}: could not start: {exc}")
    finally:
        if stdin is not None and stdin >= 0:
            os.close(stdin)


def _unlinked(text: str) -> int:
    """A file that holds the text, open at its start, and has no name any
    more: a pipe holds 64 KB, and past that this process would wait for the
    one that reads it. In the state directory, which is the person's own."""
    os.makedirs(state_file(), mode=0o700, exist_ok=True)
    path = state_file(f".event-{os.getpid()}-{time.time_ns()}")
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.unlink(path)
        with os.fdopen(os.dup(fd), "wb") as f:
            f.write(text.encode("utf-8", "surrogatepass"))
        os.lseek(fd, 0, os.SEEK_SET)
    except BaseException:
        os.close(fd)
        raise
    return fd


class Seen(NamedTuple):
    """An event, and what this machine last said of its session."""

    adapter: AgentHostAdapter
    payload: dict[str, Any]
    event: HookEvent
    #: None when no hook here opened the session, or its file does not say.
    state: hook_state.HookState | None = None
    #: What is wrong with the file, when it does not say.
    unread: hook_state.HookStateError | None = None


def _look(payload: dict[str, Any], adapter: AgentHostAdapter) -> Seen:
    event = adapter.parse_hook(payload, state=None)
    if not event.host_ref or (event.kind is HookEventKind.START and event.agent_id is not None):
        return Seen(adapter, payload, event)
    try:
        state = hook_state.load_state(event.host_ref)
    except hook_state.HookStateError as exc:
        return Seen(adapter, payload, event, unread=exc)
    if state is not None:
        event = adapter.parse_hook(payload, state=state)
    return Seen(adapter, payload, event, state)


def _due(seen: Seen) -> bool:
    """Whether :func:`handle` would do anything with the event beyond looking
    at it. A hook that delivers asks before it starts a process for it."""
    event = seen.event
    if not event.host_ref or (event.kind is HookEventKind.START and event.agent_id is not None):
        return False
    try:
        if _shadowed(seen):
            return True
    except ValueError:
        return True  # a switch that is neither on nor off: the log is to say so
    if event.kind is HookEventKind.ATTENTION and event.attention is not None:
        return _unsaid(seen) or (_ends_a_turn(seen) and hook_state.reconcile_due(event.host))
    if event.kind is HookEventKind.PERSON_IDLE:
        return _waiting(seen.state) is not None
    return event.kind in (HookEventKind.START, HookEventKind.CLOSE)


def _unsaid(seen: Seen) -> bool:
    """Whether the server was not told yet what the event says."""
    event, state = seen.event, seen.state
    if state is None or state.sent != f"{event.attention}:{event.blocked_on or ''}":
        return True
    if event.prompt or event.reply:
        return True
    return bool(event.model and state.model != event.model)


def _ends_a_turn(seen: Seen) -> bool:
    """When this machine tells the server which of its sessions are alive."""
    return seen.event.is_turn_end and seen.adapter.capabilities.live_registry


def _waiting(state: hook_state.HookState | None) -> tuple[str, str | None] | None:
    """The wait this machine last sent, None when the last it sent was none."""
    if state is None or not state.sent:
        return None
    attention, _, blocked_on = state.sent.partition(":")
    return (attention, blocked_on or None) if attention in ("your_turn", "blocked") else None


def _shadowed(seen: Seen) -> bool:
    """Whether the reset shadow records the event. ``ValueError`` when its
    switch says neither."""
    return (
        seen.adapter.host_id == HostId.CLAUDE_CODE.value
        and seen.event.raw_event in shadow_switches.READ
        and shadow_switches.recording(seen.payload)
    )


def _shadow(seen: Seen) -> None:
    """The reset shadow sees every Claude Code event first. A fault in it is
    logged and goes no further: it must not stop the report of whether the
    session needs its person."""
    try:
        if not _shadowed(seen):
            return
        # Deferred import: only a project the person allowed is recorded.
        from mycelium_cli import reset_shadow

        reset_shadow.observe(seen.event.raw_event, seen.payload)
    except Exception as exc:  # the shadow never costs the session its attention report
        log(f"reset shadow: {type(exc).__name__}: {exc}")


def handle(
    payload: dict[str, Any],
    *,
    relay: bool = False,
    host: str = HostId.CLAUDE_CODE.value,
    adapter: AgentHostAdapter | None = None,
) -> int:
    seen = _look(payload, adapter if adapter is not None else discovery.get_host(host))
    event, resolved = seen.event, seen.adapter
    if not event.host_ref:
        return 0
    if event.kind is HookEventKind.START and event.agent_id is not None:
        # A subagent's start, under the id of its session. Claude Code runs
        # SessionStart again when a subagent compacts: every one of the 919
        # hook records in 1,153 subagent transcripts of one machine, up to 25
        # December 2026, is a compaction. The session itself goes on as it
        # was. Opening it again wrote the directory and the model of this
        # payload on its row, and the text for its agent told the subagent to
        # go on with the session's tasks. Only a start is left out: a
        # subagent's wait for a permission is its session's too.
        return 0
    if seen.unread is not None:
        # The next report opens the session again, which writes the file
        # anew: with another key for its agent, and without its messages
        # until it restarts, since whether it takes any was in the file.
        log(f"state: {seen.unread}; the next report opens the session again, without messages")

    if event.kind is HookEventKind.START:
        # The shadow's record of a start comes after the open, which is what
        # writes the arm the server drew into the state file the record reads
        # (docs/adr/0119 section 7); and it is written whether or not the
        # open succeeded.
        try:
            return _start(resolved, event, payload, relay=relay)
        finally:
            _shadow(seen)
    _shadow(seen)
    if event.kind is HookEventKind.NOOP:
        return 0
    if event.kind is HookEventKind.CLOSE:
        # Deferred import: keep the no-change tool-call fast path stdlib-only.
        from mycelium_cli import session_sync as sync

        if sync.logged_in():
            sync.close(event.host_ref)
        return 0
    if event.kind is HookEventKind.PERSON_IDLE:
        return _person_idle(seen)
    if event.kind is not HookEventKind.ATTENTION or event.attention is None:
        return 0

    if _unsaid(seen):
        # Deferred import: keep the no-change tool-call fast path stdlib-only.
        from mycelium_cli import session_sync as sync

        if not sync.logged_in():
            return 0
        # Only the keywords the event carries: the report sends what it is
        # given, and a key it is not given stays off the wire.
        named: dict[str, Any] = {
            **_redact_exchange(event),
            **({"turn": event.turn_key} if event.turn_key else {}),
            **({"model": event.model} if event.model else {}),
            **({"prompt_hash": event.prompt_hash} if event.prompt_hash else {}),
            **({"person_prompt_at": event.person_prompt_at} if event.person_prompt_at else {}),
        }
        if seen.unread is not None:
            sync.open_session(event.host_ref, event.cwd, agent=resolved.host_id, model=event.model)
        sync.report(
            event.host_ref,
            event.cwd,
            event.attention,
            event.blocked_on,
            agent=resolved.host_id,
            **named,
        )
    if _ends_a_turn(seen):
        # Deferred import: keep the no-change tool-call fast path stdlib-only.
        from mycelium_cli import session_sync as sync

        sync.reconcile(host=resolved.host_id)
    return 0


def _person_idle(seen: Seen) -> int:
    """Repeat the wait this machine last sent for the session, saying its
    person is away. Nothing when the last thing sent was not a wait: the
    hook never invents an attention it did not see."""
    waiting = _waiting(seen.state)
    if waiting is None:
        return 0
    # Deferred import: keep the no-change tool-call fast path stdlib-only.
    from mycelium_cli import session_sync as sync

    if not sync.logged_in():
        return 0
    sync.report(
        seen.event.host_ref,
        seen.event.cwd,
        *waiting,
        agent=seen.adapter.host_id,
        person_idle=True,
    )
    return 0


def _deliver(payload: dict[str, Any], adapter: AgentHostAdapter, asked: hook_entry.Asked) -> int:
    """A hook the session waits for (docs/adr/0134, decision 5): what the
    deliverer has for the moment is written first, and nothing after it can
    wait, because a host that stops a process at its time limit drops what it
    had already printed. What is left is a look at two files and, only when
    there is something to report, the start of a process that does it."""
    # Deferred import: only a machine that delivers has hooks that ask for it.
    from mycelium_cli import delivering

    if asked.copy is not None:
        delivering.hand_over(payload, adapter, copy=asked.copy)
        return 0
    seen = _look(payload, adapter)
    if seen.event.kind is HookEventKind.START:
        return _open(seen, relay=asked.relay)
    handed = delivering.hand_over(payload, adapter, copy=None)
    # An end that was refused is none: the turn goes on, and nobody waits.
    modes = [OBSERVE] if not handed.end_refused and _due(seen) else []
    if handed.unopened:
        modes.append(REOPEN)
    if modes:
        _detached(*modes, host=adapter.host_id, payload=payload)
    if delivering.refresh_due():
        _detached(REFRESH)
    return 0


def _open(seen: Seen, *, relay: bool) -> int:
    """The one copy of a start that opens the session. It does what an entry
    without ``--deliver`` does, and leaves word with the deliverer, so that the
    next event knows if it was stopped. It hands over nothing of the
    deliverer's: its own text may come near the limit of one."""
    if seen.event.agent_id is not None:
        return 0  # a subagent that compacted: its session goes on as it was
    # Deferred import: only a machine that delivers has hooks that ask for it.
    from mycelium_cli import delivering

    opened = delivering.opening(seen.payload, seen.adapter)
    try:
        return _start(
            seen.adapter, seen.event, seen.payload, relay=relay, written=opened or (lambda: None)
        )
    finally:
        # After the opening, whether or not it succeeded, as in ``handle``.
        if _shadowed(seen):
            _detached(SHADOW, host=seen.adapter.host_id, payload=seen.payload)


def _reopen(seen: Seen) -> None:
    """Owe the session the key and the text its opening did not hand over,
    whatever its state says: that is written when the server has answered, and
    the text is asked for after. The session is opened only when no state says
    it is: an opening that does not present the key voids it."""
    # Deferred imports: this process was started to ask the server.
    from mycelium_cli import agent_host, delivering
    from mycelium_cli import session_sync as sync

    if not sync.logged_in():
        return
    event, adapter = seen.event, seen.adapter
    state = hook_state.load_state(event.host_ref)
    if state is not None and state.join_key:
        project = agent_host.project_name(event.cwd) if event.cwd else None
        session, key = {"id": state.session_id, "project": project}, state.join_key
    else:
        session, key, _ = sync.open_session(
            event.host_ref, event.cwd, agent=adapter.host_id, model=event.model
        )
    text = context_for_agent(
        session,
        key,
        _composed(str(session["id"])),
        host_display=adapter.display_name,
        in_shell=False,
    )
    delivering.owe_start(seen.payload, adapter, text)


def _left_behind(modes: list[str], payload: dict[str, Any], adapter: AgentHostAdapter) -> int:
    """What a hook that delivered left for a process nobody waits for."""
    if modes == [SHADOW]:
        _shadow(_look(payload, adapter))
        return 0
    try:
        if OBSERVE in modes:
            handle(payload, adapter=adapter)
    finally:
        # After the report, which opens a session nothing here had opened.
        if REOPEN in modes:
            _reopen(_look(payload, adapter))
    return 0


def main(argv: list[str] | None = None) -> int:
    raw_args = sys.argv[1:] if argv is None else argv
    try:
        named, args = hook_entry.split_host(raw_args)
        host = HostId.CLAUDE_CODE.value if named is None else named
        if args == ["--reconcile"]:
            # Deferred import: keep the no-change tool-call fast path stdlib-only.
            from mycelium_cli import session_sync as sync

            if sync.logged_in():
                sync.reconcile(host=host)
            return 0
        if args == [REFRESH]:
            # Deferred import: only a machine that delivers has what to ask.
            from mycelium_cli import delivering

            delivering.refresh()
            return 0
        if args == [hook_entry.Mode.BOUNDARY]:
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
        if set(args) & {OBSERVE, REOPEN, SHADOW}:
            return _left_behind(args, payload, discovery.get_host(host))
        try:
            asked = hook_entry.asked(args)
        except ValueError:
            if hook_entry.Mode.DELIVER in args:
                # A copy of a start that observed would open the session again.
                raise
            asked = hook_entry.Asked()
        if asked.event is not None:
            payload.setdefault("hook_event_name", asked.event)
        if asked.mode is hook_entry.Mode.DELIVER:
            return _deliver(payload, discovery.get_host(host), asked)
        return handle(payload, relay=asked.relay, host=host)
    except discovery.ADAPTER_FAULTS as exc:  # the hook never fails the session it observes
        # Deferred import: a silent event has nothing to trace.
        import traceback

        log(f"{type(exc).__name__}: {exc}\n{traceback.format_exc(limit=3)}")
        return 0


if __name__ == "__main__":
    sys.exit(main())
