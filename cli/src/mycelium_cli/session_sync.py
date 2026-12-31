"""The calls an agent host's hooks make to Mycelium (docs/adr/0078), and the
one repair they share.

Imported only when a hook has something to say: this module pulls in the
HTTP client, which is most of the CLI's start-up time. ``session_hook``
decides first, with the standard library alone, whether there is anything to
send.

The repair: a session the server closed (its machine stopped listing it, or
it was silent for days) is refused with ``session.not_found`` on a report.
The hook opens it again under the same host id, which the server answers
with the same row, and sends the report again. The agent's worker stays
joined, because it joined that row.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import errno
import fcntl
import os
import time
import zlib
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from agent_harness_adapters import discovery
from agent_harness_adapters.vocabulary import HostId, LiveSession, StartSource
from mycelium_cli import agent_host, hook_state
from mycelium_cli.cmds._common import active_profile, client, get_json
from mycelium_cli.config import load_config
from mycelium_cli.http import CLIError
from mycelium_cli.paths import state_file

#: A hook runs while the person works; a server that does not answer in this
#: long is not one to wait for. The report is dropped, the next transition
#: sends the state again.
HOOK_TIMEOUT_S = 4.0


def profile_name() -> str:
    return load_config().current_profile


def logged_in() -> bool:
    try:
        active_profile()
    except CLIError:
        return False
    return True


#: The code the server answers a succession it does not recognise with
#: (docs/adr/0119 section 6).
SUCCESSION_INVALID = "session.succession_invalid"


def open_session(
    host_ref: str,
    cwd: str,
    *,
    agent: str | None = None,
    model: str | None = None,
    title: str | None = None,
    accepts_messages: bool | None = None,
    succeeds: str | None = None,
    succeeds_prompt: str | None = None,
    start: StartSource | None = None,
    reports_person_prompts: bool | None = None,
) -> tuple[dict[str, Any], str, dict[str, Any] | None]:
    """Open the session, or reopen it under the same host id. Returns the
    session, its join key, and, with ``succeeds`` and ``succeeds_prompt``,
    what it takes back from the session a reset ended at the end of that
    turn (docs/adr/0119).

    ``accepts_messages`` is decided by ``SessionStart``, the one hook that
    starts a relay; None, from a reopening in any other hook, repeats what
    the state file says, so a report that reopens a session does not turn
    its messages off. ``reports_person_prompts`` is said the same way, by
    ``SessionStart`` or repeated from the state file.

    A server older than a field reads past it, here and in ``report``: no
    field is held back for its sake. What a server refuses, and the whole
    opening with it, is a value it does not know in a field it has: a start
    source, a capability. A capability added to the closed set therefore
    reaches the server before a CLI that declares it.

    A state file that does not say what it holds is as none here, and only
    here: what the opening writes takes its place."""
    try:
        previous = agent_host.load_state(host_ref)
    except agent_host.HookStateError:
        previous = None
    resolved_agent = agent or (previous.agent if previous else HostId.CLAUDE_CODE.value)
    resolved_model = model or (previous.model if previous else None)
    if accepts_messages is None:
        accepts_messages = previous.accepts_messages if previous else False
    if reports_person_prompts is None:
        reports_person_prompts = previous.reports_person_prompts if previous else False
    body: dict[str, Any] = {
        "agent": resolved_agent,
        "host_ref": host_ref,
        "project": agent_host.project_name(cwd) if cwd else None,
        "machine": agent_host.machine_label(),
        "title": title,
        "join_key": previous.join_key if previous else None,
        "accepts_messages": accepts_messages,
        "start": start,
        "person_prompts_reported": reports_person_prompts,
    }
    body.update(_declaration(resolved_agent))
    if resolved_model:
        body["model"] = resolved_model
    if succeeds:
        body["succeeds"] = succeeds
        body["succeeds_prompt"] = succeeds_prompt
    with client(timeout=HOOK_TIMEOUT_S) as c:
        out = get_json(c.post("/sessions/open", json=body))
    session, key = out["session"], str(out["join_key"])
    agent_host.save_state(
        agent_host.HookState(
            host_ref=host_ref,
            session_id=str(session["id"]),
            sent=_encode(session["attention"], session.get("blocked_on")),
            profile=profile_name(),
            join_key=key,
            accepts_messages=accepts_messages,
            reports_person_prompts=reports_person_prompts,
            cwd=cwd or (previous.cwd if previous else None),
            arm=session.get("reset_arm"),
            agent=resolved_agent,
            model=resolved_model,
            last_prompt_hash=previous.last_prompt_hash if previous else None,
        )
    )
    return session, key, out.get("resume")


def opened(
    host_ref: str,
    cwd: str,
    *,
    agent: str | None = None,
    model: str | None = None,
    title: str | None = None,
) -> agent_host.HookState:
    """The session as this machine has it on file, after opening it if none of
    its hooks has. For every hook but the one of a start.

    Once, however many processes find it unopened together: an opening that
    does not present the key voids the one before, and an agent may have been
    told that. Seen on the real Claude Code with a start that was stopped: the
    observers of the next two events opened the session 0.9 s apart."""
    with contextlib.suppress(agent_host.HookStateError):
        if (state := agent_host.load_state(host_ref)) is not None:
            return state
    with _alone(host_ref):
        with contextlib.suppress(agent_host.HookStateError):
            if (state := agent_host.load_state(host_ref)) is not None:
                return state  # by the one that was waited for
        open_session(host_ref, cwd, agent=agent, model=model, title=title)
        state = agent_host.load_state(host_ref)
    if state is None:
        raise CLIError(f"the session state for {host_ref} could not be written")
    return state


@contextmanager
def _alone(host_ref: str) -> Iterator[None]:
    """One process of a session at a time, for as long as another may take to
    open it. After that it goes on: one that was suspended keeps its lock, and
    a session that is never opened is the worse of the two.

    A session is one byte of a file they share, so that no session leaves a
    file of its own behind. Two of the same byte wait for each other, once."""
    path = state_file("opening.lock")
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    with open(path, "ab") as shared:
        until = time.monotonic() + 2 * HOOK_TIMEOUT_S
        while True:
            try:
                fcntl.lockf(shared, fcntl.LOCK_EX | fcntl.LOCK_NB, 1, zlib.crc32(host_ref.encode()))
                break
            except OSError as exc:
                # Which of the two means "taken" is the system's choice; any
                # other is a file system that has no locks.
                if exc.errno not in (errno.EACCES, errno.EAGAIN) or time.monotonic() > until:
                    hook_state.log(f"open: session {host_ref} without its lock: {exc.strerror}")
                    break
                time.sleep(0.05)
        yield


def _declaration(host: str) -> dict[str, Any]:
    """The name and the capabilities the host's adapter declares: the server
    keeps no list of hosts, and shows what it is told. Nothing for a host
    whose adapter is gone (a package removed while its session ran): the
    server keeps what an earlier opening said."""
    try:
        adapter = discovery.get_host(host)
    except discovery.UnknownHostError:
        return {}
    return {
        "agent_name": adapter.display_name,
        "capabilities": adapter.capabilities.declared(),
    }


def start_context(session_id: str) -> str:
    """What the server composes for the start of a registered session
    (docs/adr/0127). The server resolves the project from the session."""
    with client(timeout=HOOK_TIMEOUT_S) as c:
        out = get_json(c.get("/sessions/start-context", params={"session_id": session_id}))
    return str(out["text"])


def _encode(attention: str, blocked_on: str | None) -> str:
    return f"{attention}:{blocked_on or ''}"


def report(
    host_ref: str,
    cwd: str,
    attention: str,
    blocked_on: str | None,
    *,
    agent: str | None = None,
    model: str | None = None,
    title: str | None = None,
    prompt: str | None = None,
    prompt_hash: str | None = None,
    reply: str | None = None,
    turn: str | None = None,
    person_idle: bool = False,
    person_prompt_at: str | None = None,
) -> None:
    """Send the session's attention, opening the session first if this
    machine never opened it (hooks installed mid-session) or the server
    closed it. ``prompt`` and ``reply`` are the turn's exchange, already
    redacted by the hook (the server redacts them again); ``turn`` names the
    turn they belong to."""
    state = opened(host_ref, cwd, agent=agent, model=model, title=title)
    resolved_agent = agent or state.agent
    body: dict[str, Any] = {
        "session_id": state.session_id,
        "attention": attention,
        "blocked_on": blocked_on,
        "title": title,
        "person_idle": person_idle,
    }
    if model:
        body["model"] = model
    if prompt is not None:
        body["prompt"] = prompt
    if reply is not None:
        body["reply"] = reply
    if turn is not None:
        body["turn"] = turn
    if person_prompt_at:
        body["person_prompt_at"] = person_prompt_at
    with client(timeout=HOOK_TIMEOUT_S) as c:
        resp = c.post("/sessions/report", json=body)
        if resp.status_code == 404 and "session.not_found" in resp.text:
            # Reopened with the key it had, so the agent's stays valid.
            session, _, _ = open_session(
                host_ref, cwd, agent=resolved_agent, model=model or state.model, title=title
            )
            body["session_id"] = session["id"]
            resp = c.post("/sessions/report", json=body)
        get_json(resp)
    state = agent_host.load_state(host_ref) or state
    state.sent = _encode(attention, blocked_on)
    if model:
        state.model = model
    if prompt_hash:
        state.last_prompt_hash = prompt_hash
    agent_host.save_state(state)


def close(host_ref: str) -> None:
    try:
        state = agent_host.load_state(host_ref)
    finally:
        agent_host.drop_state(host_ref)
    if state is None:
        return
    with client(timeout=HOOK_TIMEOUT_S) as c:
        resp = c.post("/sessions/close", json={"session_id": state.session_id})
        if resp.status_code == 404:
            return  # already closed: what the hook wanted
        get_json(resp)


def reconcile(
    *,
    force: bool = False,
    live: Iterable[LiveSession] | None = None,
    host: str = HostId.CLAUDE_CODE.value,
) -> bool:
    """Tell the server which sessions of ``host`` are alive on this machine.
    Throttled (:func:`hook_state.reconcile_due`) unless ``force``.
    Returns whether it ran."""
    if live is None:
        adapter = discovery.get_host(host)
        if not adapter.capabilities.live_registry:
            return False
    if not force and not hook_state.reconcile_due(host):
        return False
    stamp = Path(hook_state.reconcile_stamp(host))
    stamp.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    stamp.touch()
    if live is not None:
        alive = list(live)
    elif host == HostId.CLAUDE_CODE.value:
        alive = discovery.live_sessions()
    else:
        alive = discovery.live_sessions(host)
    refs = [s.host_ref for s in alive if s.agent == host]
    with client(timeout=HOOK_TIMEOUT_S) as c:
        out = get_json(
            c.post(
                "/sessions/reconcile",
                json={
                    "agent": host,
                    "machine": agent_host.machine_label(),
                    "alive": refs,
                },
            )
        )
    # Forget only what the server closed. Not "what the registry did not
    # list": a session that has just started may not be listed yet, and the
    # reconcile a SessionStart launches runs exactly then. Dropping its file
    # lost the join key, and the next reopening issued a new one, which left
    # the agent's context stale (measured end to end on 2026-11-26). The
    # server applies the grace that protects a new session; this follows it.
    closed = {str(x) for x in out.get("closed") or []}
    for ref, st in agent_host.all_states().items():
        if st.session_id in closed:
            agent_host.drop_state(ref)
    return True


def reset_decision(
    session_id: str,
    *,
    prompt_id: str,
    head_moved: bool,
    failed: bool,
    turn_started: dt.datetime | None = None,
) -> dict[str, Any]:
    """Ask the server what the end of the turn ``prompt_id`` (begun at
    ``turn_started``) means for the boundary rule (docs/adr/0119):
    ``write_handoff``, ``reset`` (with the single-use ``order_token`` the
    launcher redeems) or ``none``, decided before the turn ends."""
    body: dict[str, Any] = {
        "session_id": session_id,
        "prompt_id": prompt_id,
        "head_moved": head_moved,
        "failed": failed,
    }
    if turn_started is not None:
        body["turn_started"] = turn_started.isoformat()
    with client(timeout=HOOK_TIMEOUT_S) as c:
        return dict(get_json(c.post("/sessions/reset-decision", json=body)))


def reset_redeem(session_id: str, *, prompt_id: str, token: str) -> tuple[str, float]:
    """Redeem a decided reset's order, once, right before ``/clear`` is
    typed: the host's id of the conversation it is for, and when its turn
    began (wall clock). Raises :class:`CLIError` when the server refuses."""
    with client(timeout=HOOK_TIMEOUT_S, as_worker=False) as c:
        got = get_json(
            c.post(
                "/sessions/reset-redeem",
                json={"session_id": session_id, "prompt_id": prompt_id, "token": token},
            )
        )
    return str(got["host_ref"]), dt.datetime.fromisoformat(str(got["turn_started"])).timestamp()
