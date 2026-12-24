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

import datetime as dt
import time
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from mycelium_cli import agent_host
from mycelium_cli.cmds._common import active_profile, client, get_json
from mycelium_cli.config import load_config, state_dir
from mycelium_cli.http import CLIError

#: A hook runs while the person works; a server that does not answer in this
#: long is not one to wait for. The report is dropped, the next transition
#: sends the state again.
HOOK_TIMEOUT_S = 4.0

#: At most one reconcile per machine and host in this window. Every turn of
#: every session ends in a ``Stop``; ten sessions would otherwise each ask the
#: registry (0.5 to 0.7 s) and the server, every turn, to learn the same
#: thing.
RECONCILE_EVERY_S = 60.0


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
    start: agent_host.StartSource | None = None,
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

    ``start`` and ``reports_person_prompts`` go on the wire only when set:
    a server older than the fields refuses an opening that names them, and
    the session would not open at all. What the service declares of itself
    has no such opening to spare: it goes with every one, so this CLI needs
    a server that has migration 0120.

    A state file that does not say what it holds is as none here, and only
    here: what the opening writes takes its place."""
    try:
        previous = agent_host.load_state(host_ref)
    except agent_host.HookStateError:
        previous = None
    resolved_agent = agent or (previous.agent if previous else agent_host.HostId.CLAUDE_CODE.value)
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
    }
    body.update(_declaration(resolved_agent))
    if resolved_model:
        body["model"] = resolved_model
    if start is not None:
        body["start"] = start.value
    if reports_person_prompts:
        body["person_prompts_reported"] = True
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


def _declaration(host: str) -> dict[str, Any]:
    """The name and the capabilities the host's adapter declares: the server
    keeps no list of hosts, and shows what it is told. Nothing for a host
    whose adapter is gone (a package removed while its session ran): the
    server keeps what an earlier opening said."""
    try:
        adapter = agent_host.get_host(host)
    except agent_host.UnknownHostError:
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
    state = agent_host.load_state(host_ref)
    resolved_agent = agent or (state.agent if state else agent_host.HostId.CLAUDE_CODE.value)
    if state is None:
        open_session(host_ref, cwd, agent=resolved_agent, model=model, title=title)
        state = agent_host.load_state(host_ref)
        if state is None:
            raise CLIError(f"the session state for {host_ref} could not be written")
    body: dict[str, Any] = {
        "session_id": state.session_id,
        "attention": attention,
        "blocked_on": blocked_on,
        "title": title,
    }
    if model:
        body["model"] = model
    if prompt is not None:
        body["prompt"] = prompt
    if reply is not None:
        body["reply"] = reply
    if turn is not None:
        body["turn"] = turn
    if person_idle:
        # Only when true: a server older than the field refuses no report
        # but this one.
        body["person_idle"] = True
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


def _stamp(host: str) -> Path:
    safe = "".join(c for c in host if c.isalnum() or c in "-_") or "host"
    return state_dir() / f"reconcile-{safe}.stamp"


def reconcile(
    *,
    force: bool = False,
    live: Iterable[agent_host.LiveSession] | None = None,
    host: str = agent_host.HostId.CLAUDE_CODE.value,
) -> bool:
    """Tell the server which sessions of ``host`` are alive on this machine.
    Throttled to one per :data:`RECONCILE_EVERY_S` per host unless ``force``.
    Returns whether it ran."""
    if live is None:
        adapter = agent_host.get_host(host)
        if not adapter.capabilities.live_registry:
            return False
    stamp = _stamp(host)
    if not force:
        try:
            if time.time() - stamp.stat().st_mtime < RECONCILE_EVERY_S:
                return False
        except OSError:
            pass
    stamp.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    stamp.touch()
    if live is not None:
        alive = list(live)
    elif host == agent_host.HostId.CLAUDE_CODE.value:
        alive = agent_host.live_sessions()
    else:
        alive = agent_host.live_sessions(host)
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
