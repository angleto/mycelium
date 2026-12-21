"""``mycelium today``: what waits for you, read from the server's Oggi
operation (``attention.today``, task dae41bb8); ``mycelium week``: the
tasks scheduled in the next seven days."""

from __future__ import annotations

import datetime as dt
from typing import Any

import typer
from rich.console import Group as RichGroup
from rich.text import Text

from mycelium_cli.cmds._common import client, get_json, short_id
from mycelium_cli.http import CLIError
from mycelium_cli.ui import emit_json, emit_table, info, json_mode, out


def fetch() -> dict[str, Any]:
    """The answer of GET /today: what waits for the person, already grouped,
    ordered and worded by the server (``attention.today``)."""
    with client() as c:
        page: dict[str, Any] = get_json(c.get("/today"))
    return page


def today() -> None:
    """What waits for you, in the order you act on it: what asks you
    something, what is addressed to you, what finished and you have not
    seen, and today's agenda. The same answer the web's Oggi page and the
    badge read, in the language chosen in Mycelium."""
    page = fetch()
    if json_mode():
        emit_json(page)
        return
    out().print(render(page))


def _at(raw: str | None, now: dt.datetime) -> str:
    """When a row started waiting, without words: the clock time today,
    the day and time before. Words would need the person's language, and
    the server renders those; a time reads the same in every one."""
    if not raw:
        return ""
    at = dt.datetime.fromisoformat(raw.replace("Z", "+00:00")).astimezone()
    if at.date() == now.astimezone().date():
        return at.strftime("%H:%M")
    return at.strftime("%m-%d %H:%M")


def render(page: dict[str, Any]) -> RichGroup:
    """The groups in the server's order, each with the server's title; a
    row is its word, its title and since when; the line under it, dim, is
    what it asks or says. Empty groups are not drawn."""
    now = dt.datetime.fromisoformat(str(page["now"]).replace("Z", "+00:00"))
    parts: list[Any] = []
    timer = page.get("timer")
    if timer:
        parts.append(
            Text(
                f"{timer['label']}: {timer.get('task_title') or ''} · "
                f"{_at(timer['started_at'], now)}",
                style="bold cyan",
            )
        )
    shown = False
    for g in page["groups"]:
        if not g["items"] and not g.get("more"):
            continue
        shown = True
        style = "bold yellow" if g["key"] == "asks_you" else "bold"
        parts.append(Text(""))
        parts.append(Text(g["title"], style=style))
        for i in g["items"]:
            word_style = "red" if i.get("blocked") else ("yellow" if g["key"] == "asks_you" else "")
            line = Text("  ")
            line.append(i["label"], style=word_style)
            if i.get("title"):
                line.append(f"  {i['title']}", style="bold")
            when = _at(i.get("since"), now)
            if when:
                line.append(f"  {when}", style="dim")
            parts.append(line)
            if i.get("detail"):
                detail = " ".join(str(i["detail"]).split())
                parts.append(Text(f"    {_truncate(detail, 160)}", style="dim"))
        for m in g.get("more") or []:
            parts.append(Text(f"  {m['label']}", style="dim italic"))
    if not shown:
        parts.append(Text(page["empty"], style="dim"))
    return RichGroup(*parts)


def week(
    start_spec: str | None = typer.Option(
        None,
        "--from",
        help="ISO start date (defaults to today's Monday).",
    ),
    tz: str | None = typer.Option(None, "--tz"),
) -> None:
    """Tasks scheduled in the next 7 days, grouped by day."""
    target_tz = _tz(tz)
    start = _parse_date(start_spec, target_tz) if start_spec else _monday_of(_today(target_tz))
    end = start + dt.timedelta(days=7)
    with client() as c:
        tasks = get_json(c.get("/tasks", params={"include_archived": "false"}))
    in_window = [t for t in tasks if _in_range(t, start, end)]
    by_day: dict[str, list[dict[str, Any]]] = {}
    for t in in_window:
        key = _slot_date(t).isoformat()
        by_day.setdefault(key, []).append(t)
    for tasks_today in by_day.values():
        tasks_today.sort(key=lambda t: (t.get("start_at") or "9999", -int(t.get("priority", 3))))

    if json_mode():
        emit_json({"from": start.isoformat(), "to": end.isoformat(), "by_day": by_day})
        return

    for offset in range(7):
        day = start + dt.timedelta(days=offset)
        label = f"{day.strftime('%a')} {day.isoformat()}"
        rows = by_day.get(day.isoformat(), [])
        if not rows:
            info(f"[bold]{label}[/bold] [dim]— empty[/dim]")
            continue
        emit_table(
            label,
            ["id", "title", "state", "when", "pri"],
            [
                (
                    short_id(t.get("id")),
                    _truncate(t.get("title", ""), 60),
                    t.get("state"),
                    _appt_when(t) or (t.get("due_date") or ""),
                    t.get("priority"),
                )
                for t in rows
            ],
        )


# --- helpers --------------------------------------------------------


def _tz(name: str | None) -> dt.tzinfo:
    if not name:
        return dt.datetime.now().astimezone().tzinfo or dt.UTC
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(name)
    except Exception as exc:
        raise CLIError(f"unknown timezone '{name}'.") from exc


def _today(tz: dt.tzinfo) -> dt.date:
    return dt.datetime.now(tz).date()


def _parse_date(spec: str | None, tz: dt.tzinfo) -> dt.date:
    if not spec or spec == "today":
        return _today(tz)
    if spec == "tomorrow":
        return _today(tz) + dt.timedelta(days=1)
    if spec.startswith(("+", "-")):
        try:
            delta = int(spec)
        except ValueError as exc:
            raise CLIError(f"invalid --date '{spec}'.") from exc
        return _today(tz) + dt.timedelta(days=delta)
    try:
        return dt.date.fromisoformat(spec)
    except ValueError as exc:
        raise CLIError(f"invalid --date '{spec}'.") from exc


def _monday_of(d: dt.date) -> dt.date:
    return d - dt.timedelta(days=d.weekday())


def _in_range(task: dict[str, Any], start: dt.date, end: dt.date) -> bool:
    due = task.get("due_date")
    if isinstance(due, str):
        try:
            if start <= dt.date.fromisoformat(due[:10]) < end:
                return True
        except ValueError:
            pass
    s = task.get("start_at")
    if isinstance(s, str):
        try:
            if start <= dt.date.fromisoformat(s[:10]) < end:
                return True
        except ValueError:
            pass
    return False


def _slot_date(task: dict[str, Any]) -> dt.date:
    s = task.get("start_at")
    if isinstance(s, str):
        try:
            return dt.date.fromisoformat(s[:10])
        except ValueError:
            pass
    due = task.get("due_date")
    if isinstance(due, str):
        try:
            return dt.date.fromisoformat(due[:10])
        except ValueError:
            pass
    return dt.date.today()


def _appt_when(task: dict[str, Any]) -> str:
    start = task.get("start_at")
    dur = task.get("duration_minutes")
    if isinstance(start, str) and dur:
        try:
            d = dt.datetime.fromisoformat(start.replace("Z", "+00:00")).astimezone()
            return f"{d.strftime('%H:%M')} ({dur}m)"
        except ValueError:
            return start
    return ""


def _truncate(s: str, n: int) -> str:
    return s if len(s) <= n else s[: n - 1] + "…"
