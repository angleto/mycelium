"""``mycelium timer`` — start, stop, status, report, entry add/edit/rm.

A shell unlocked by the person (``mycelium auth unlock``) times as the
person. Anywhere else the CLI is an agent, and an agent times as its worker,
beside the person's timer and never over it (docs/adr/0083)."""

from __future__ import annotations

import datetime as dt
import enum
from typing import Any

import typer

from mycelium_cli.cmds import worker as worker_cmd
from mycelium_cli.cmds._common import acts_as_person, client, get_json, resolve_id, short_id
from mycelium_cli.completion import complete_task_id
from mycelium_cli.http import CLIError
from mycelium_cli.ui import emit_json, emit_table, info, json_mode, out, success

app = typer.Typer(no_args_is_help=True, help="Time tracking: start/stop/status + entry CRUD.")

# The workspace owner reads every person's time entries, anyone else their own
# (docs/adr/0100). The CLI acts as a member unless it asks for more, so the
# commands that list, report or correct entries ask for owner; the server
# clamps it to the caller's membership. ``status`` keeps the default: it is
# the caller's own day.
_OWNER = "owner"


def _resolve_task(c: Any, partial: str) -> str:
    return resolve_id(c, partial, endpoint="/tasks", kind="task")


_WORKER_OPTION = typer.Option(
    None,
    "--worker",
    "-w",
    help=f"The worker an agent times as. Default: ${worker_cmd.ENV_VAR} (mycelium worker open).",
)


def _as_worker(explicit: str | None) -> str | None:
    """The worker this command times as: none in the person's shell, whose
    timer is their own; this shell's worker anywhere else, where the CLI is
    an agent and the server refuses an agent's timer without one."""
    if acts_as_person():
        return None
    raw = worker_cmd.current_worker(explicit)
    if raw is None:
        raise CLIError(
            "this shell acts as an agent, and an agent times as a worker; it has none.",
            hint='To time as yourself: mycelium auth unlock. As an agent: eval "$(mycelium '
            'worker open)" (or pass --worker)',
        )
    return worker_cmd.parse_worker(raw)


@app.command()
def start(
    task_id: str = typer.Argument(
        ...,
        autocompletion=complete_task_id,
        help="Task to bill the running entry to.",
    ),
    memo: str | None = typer.Option(None, "--memo", "-m"),
    parallel: bool = typer.Option(False, "--parallel", help="Run alongside other timers."),
    billable: bool | None = typer.Option(None, "--billable/--unbillable"),
    worker: str | None = _WORKER_OPTION,
) -> None:
    """Start a timer on a task."""
    payload: dict[str, Any] = {"parallel": parallel}
    if memo:
        payload["memo"] = memo
    if billable is not None:
        payload["billable"] = billable
    with client() as c:
        payload["worker_id"] = _as_worker(worker)
        c.worker = payload["worker_id"]
        payload["task_id"] = _resolve_task(c, task_id)
        entry = get_json(c.post("/time/start", json=payload))
    if json_mode():
        emit_json(entry)
        return
    success(f"timer started on [bold]{short_id(payload['task_id'])}[/bold]")


@app.command()
def stop(
    task_id: str | None = typer.Argument(
        None,
        autocompletion=complete_task_id,
        help="Task to stop (omit for the serial timer).",
    ),
    memo: str | None = typer.Option(None, "--memo", "-m"),
    worker: str | None = _WORKER_OPTION,
) -> None:
    """Stop a running timer."""
    payload: dict[str, Any] = {}
    if memo:
        payload["memo"] = memo
    with client() as c:
        payload["worker_id"] = _as_worker(worker)
        c.worker = payload["worker_id"]
        if task_id is not None:
            payload["task_id"] = _resolve_task(c, task_id)
        stopped = get_json(c.post("/time/stop", json=payload))
    if json_mode():
        emit_json(stopped)
        return
    success("timer stopped")


@app.command()
def pause(
    task_id: str | None = typer.Argument(
        None,
        autocompletion=complete_task_id,
        help="Task to pause (omit for the serial timer).",
    ),
) -> None:
    """Pause a running timer without finalizing it (resume it later)."""
    payload: dict[str, Any] = {}
    with client() as c:
        if task_id is not None:
            payload["task_id"] = _resolve_task(c, task_id)
        paused = get_json(c.post("/time/pause", json=payload))
    if json_mode():
        emit_json(paused)
        return
    success("timer paused")


@app.command()
def resume(
    task_id: str | None = typer.Argument(
        None,
        autocompletion=complete_task_id,
        help="Task to resume (omit for the serial timer).",
    ),
) -> None:
    """Resume a paused timer."""
    payload: dict[str, Any] = {}
    with client() as c:
        if task_id is not None:
            payload["task_id"] = _resolve_task(c, task_id)
        resumed = get_json(c.post("/time/resume", json=payload))
    if json_mode():
        emit_json(resumed)
        return
    success("timer resumed")


@app.command()
def status() -> None:
    """List running timers + today's total billable time."""
    today_local = dt.date.today()
    with client() as c:
        running = get_json(c.get("/time/running"))
        # Today's entries to compute the cumulative count: clipped to
        # local-day boundary so the running interval still contributes.
        params = {
            "start_from": dt.datetime.combine(today_local, dt.time(0, 0)).isoformat(),
            "start_to": dt.datetime.combine(today_local, dt.time(23, 59, 59)).isoformat(),
        }
        entries = get_json(c.get("/time/entries", params=params))

    if json_mode():
        emit_json({"running": running, "today_entries": entries})
        return

    now = dt.datetime.now(dt.UTC)
    if running:
        rows = []
        for r in running:
            state = "paused" if r.get("resumed_at") is None else "running"
            rows.append(
                (
                    short_id(r.get("task_id")),
                    state,
                    _fmt_elapsed(_active_secs(r, now)),
                    r.get("memo") or "",
                )
            )
        emit_table("Running", ["task_id", "state", "elapsed", "memo"], rows)
    else:
        info("[dim]no running timer.[/dim]")

    total_secs = sum(int(e.get("duration_seconds") or 0) for e in entries)
    # Add the live portion (not yet stopped → no duration_seconds). A
    # paused entry contributes its frozen accumulated time, not wall clock.
    for r in running:
        total_secs += _active_secs(r, now)
    if total_secs:
        info(f"\n[bold]today total[/bold]: {_fmt_elapsed(total_secs)} ({len(entries)} entries)")


# --- entry CRUD -----------------------------------------------------

entry_app = typer.Typer(no_args_is_help=True, help="Manual time entries (add / edit / delete).")
app.add_typer(entry_app, name="entry")


@entry_app.command("add")
def entry_add(
    task_id: str = typer.Argument(
        ...,
        autocompletion=complete_task_id,
        help="Task this entry bills to.",
    ),
    start: str = typer.Option(..., "--start", help="ISO start datetime (e.g. 2026-05-24T09:00)."),
    end: str | None = typer.Option(None, "--end", help="ISO end datetime."),
    duration_minutes: int | None = typer.Option(
        None, "--duration", "-d", min=1, help="Alternative to --end."
    ),
    memo: str | None = typer.Option(None, "--memo", "-m"),
    billable: bool | None = typer.Option(None, "--billable/--unbillable"),
) -> None:
    """Create a manual time entry (e.g. forgot to start the timer)."""
    if not end and not duration_minutes:
        raise CLIError("provide either --end or --duration.")
    started_at = _parse_iso(start)
    payload: dict[str, Any] = {"started_at": started_at.isoformat()}
    if end:
        payload["ended_at"] = _parse_iso(end).isoformat()
    if duration_minutes:
        payload["duration_seconds"] = duration_minutes * 60
    if memo:
        payload["memo"] = memo
    if billable is not None:
        payload["billable"] = billable
    with client() as c:
        payload["task_id"] = _resolve_task(c, task_id)
        entry = get_json(c.post("/time/entries", json=payload))
    if json_mode():
        emit_json(entry)
        return
    success(f"entry {short_id(entry.get('id'))} created.")


@entry_app.command("list")
def entry_list(
    task: str | None = typer.Option(None, "--task", help="Filter by task id."),
    since: str | None = typer.Option(None, "--since", help="ISO start datetime (inclusive)."),
    until: str | None = typer.Option(None, "--until", help="ISO end datetime (exclusive)."),
    limit: int = typer.Option(30, "--limit", "-n", min=1, max=500),
) -> None:
    """List recent time entries."""
    params: dict[str, str] = {"limit": str(limit)}
    if since:
        params["start_from"] = _parse_iso(since).isoformat()
    if until:
        params["start_to"] = _parse_iso(until).isoformat()
    with client(role=_OWNER) as c:
        if task:
            params["task_id"] = _resolve_task(c, task)
        rows = get_json(c.get("/time/entries", params=params))
    if json_mode():
        emit_json(rows)
        return
    if not rows:
        info("[dim]no entries.[/dim]")
        return
    emit_table(
        None,
        ["id", "task", "started", "duration", "memo"],
        [
            (
                short_id(r.get("id")),
                short_id(r.get("task_id")),
                str(r.get("started_at") or "")[:16],
                _fmt_elapsed(int(r.get("duration_seconds") or 0)),
                r.get("memo") or "",
            )
            for r in rows
        ],
    )


@entry_app.command("edit")
def entry_edit(
    entry_id: str = typer.Argument(..., help="Entry UUID (full or unique short prefix)."),
    task: str | None = typer.Option(None, "--task"),
    memo: str | None = typer.Option(None, "--memo", "-m"),
    billable: bool | None = typer.Option(None, "--billable/--unbillable"),
    start: str | None = typer.Option(None, "--start"),
    end: str | None = typer.Option(None, "--end"),
) -> None:
    """Patch a time entry. Only fields you pass change."""
    with client(role=_OWNER) as c:
        full = resolve_id(c, entry_id, endpoint="/time/entries", kind="time entry")
        current = get_json(c.get(f"/time/entries/{full}"))
        payload: dict[str, Any] = {"expected_version": current["version"]}
        if task is not None:
            payload["task_id"] = _resolve_task(c, task)
        if memo is not None:
            payload["memo"] = memo
        if billable is not None:
            payload["billable"] = billable
        if start is not None:
            payload["started_at"] = _parse_iso(start).isoformat()
        if end is not None:
            payload["ended_at"] = _parse_iso(end).isoformat()
        result = get_json(c.patch(f"/time/entries/{full}", json=payload))
    if json_mode():
        emit_json(result)
        return
    success(f"entry {short_id(entry_id)} updated (v{result.get('version')})")


@entry_app.command("rm")
def entry_rm(entry_id: str = typer.Argument(...)) -> None:
    """Delete a time entry. Accepts a full UUID or a unique short prefix."""
    with client(role=_OWNER) as c:
        full = resolve_id(c, entry_id, endpoint="/time/entries", kind="time entry")
        resp = c.delete(f"/time/entries/{full}")
        if resp.status_code not in (200, 204):
            get_json(resp)
    success(f"entry {short_id(entry_id)} deleted.")


# --- report ----------------------------------------------------------


class _ReportGroup(enum.StrEnum):
    project = "project"
    client = "client"
    generic = "generic"
    user = "user"
    task = "task"


class _AgentMode(enum.StrEnum):
    elapsed = "elapsed"
    sum = "sum"


@app.command()
def report(
    group_by: _ReportGroup = typer.Option(
        _ReportGroup.project, "--group-by", "-g", help="Group rows by this dimension."
    ),
    since: str | None = typer.Option(
        None, "--since", help="ISO start datetime (inclusive). Default: 30 days ago."
    ),
    until: str | None = typer.Option(None, "--until", help="ISO end datetime (exclusive)."),
    billable: bool | None = typer.Option(
        None, "--billable/--unbillable", help="Filter by billable flag."
    ),
    client_id: str | None = typer.Option(
        None, "--client", help="Restrict to a client (UUID or short prefix)."
    ),
    project: str | None = typer.Option(
        None, "--project", help="Restrict to a project (UUID or short prefix)."
    ),
    agent_mode: _AgentMode = typer.Option(
        _AgentMode.elapsed,
        "--agent-mode",
        help="Agents' time: elapsed (an hour two agents share counts once) or sum.",
    ),
) -> None:
    """Aggregate time entries by project / client / user / task / day.

    Default window is the last 30 days when --since is omitted. Use
    --json for raw numbers; otherwise the table converts seconds to
    hours with two decimal places.
    """
    params: dict[str, str] = {"group_by": group_by.value, "agent_mode": agent_mode.value}
    if since:
        params["start_from"] = _parse_iso(since).isoformat()
    else:
        params["start_from"] = (dt.datetime.now(dt.UTC) - dt.timedelta(days=30)).isoformat()
    if until:
        params["start_to"] = _parse_iso(until).isoformat()
    if billable is not None:
        params["billable"] = str(billable).lower()
    with client(role=_OWNER) as c:
        if client_id:
            params["client_tag_id"] = resolve_id(c, client_id, endpoint="/clients", kind="client")
        if project:
            params["project_tag_id"] = resolve_id(c, project, endpoint="/projects", kind="project")
        rows = get_json(c.get("/time/report", params=params))
    if json_mode():
        emit_json(rows)
        return
    if not rows:
        info("[dim]no time in window.[/dim]")
        return
    rows = sorted(rows, key=lambda r: -int(r.get("seconds") or 0))
    total_secs = sum(int(r.get("seconds") or 0) for r in rows)
    total_bill = sum(int(r.get("billable_seconds") or 0) for r in rows)
    emit_table(
        f"Time by {group_by.value}",
        ["label", "hours", "billable", "amount", "ccy"],
        [
            (
                r.get("label") or r.get("key") or "(none)",
                _fmt_hours(int(r.get("seconds") or 0)),
                _fmt_hours(int(r.get("billable_seconds") or 0)),
                str(r.get("amount") or ""),
                r.get("currency") or "",
            )
            for r in rows
        ],
    )
    out().print(
        f"\n[bold]total[/bold]: {_fmt_hours(total_secs)} ({_fmt_hours(total_bill)} billable)"
    )


def _fmt_hours(secs: int) -> str:
    return f"{secs / 3600:.2f}h"


# --- internals ------------------------------------------------------


def _fmt_elapsed(secs: int) -> str:
    h, rem = divmod(secs, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}h{m:02d}m"
    return f"{m:02d}m{s:02d}s"


def _active_secs(r: dict[str, Any], now: dt.datetime) -> int:
    """Active seconds of a live (running or paused) entry, mirroring the
    server: banked ``accumulated_seconds`` plus the current segment when
    running. A paused entry (``resumed_at`` null) is frozen at the banked
    total, so wall-clock time during a pause is not counted."""
    acc = int(r.get("accumulated_seconds") or 0)
    resumed = _parse_dt(r.get("resumed_at"))
    if resumed is None:
        return acc
    return acc + int((now - resumed).total_seconds())


def _parse_dt(s: Any) -> dt.datetime | None:
    if isinstance(s, str):
        try:
            return dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
        except ValueError:
            return None
    return None


def _parse_iso(s: str) -> dt.datetime:
    try:
        # Accept compact form like "2026-05-24T09:00" by letting fromisoformat
        # add the missing seconds; assume local tz if naive.
        out = dt.datetime.fromisoformat(s)
    except ValueError as exc:
        raise CLIError(f"invalid ISO datetime '{s}'.") from exc
    if out.tzinfo is None:
        out = out.astimezone()
    return out
