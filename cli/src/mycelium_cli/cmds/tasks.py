"""``mycelium task`` — list, show, add, edit, transition, tag, comment, attach, remind."""

from __future__ import annotations

import contextlib
import datetime as dt
import enum
import json
from pathlib import Path
from typing import Any

import typer
from rich.markup import escape

from mycelium_cli.cmds import worker as worker_cmd
from mycelium_cli.cmds._common import (
    IDEMPOTENCY_HELP,
    client,
    get_json,
    post_create,
    print_similar,
    resolve_id,
    short_id,
    upload_attachments,
)
from mycelium_cli.completion import complete_task_id
from mycelium_cli.http import CLIError, error_code
from mycelium_cli.ui import (
    body_or_none,
    edit_in_editor,
    emit_json,
    emit_table,
    info,
    json_mode,
    out,
    success,
    warn,
)

app = typer.Typer(no_args_is_help=True, help="Tasks: list, show, create, edit, transition.")


# Default sort: due first (nulls last), then priority desc, then most
# recently updated. Stable so paging looks predictable.
_SORT_KEYS = {
    "due": lambda t: (
        t.get("due_date") or "9999-12-31",
        -int(t.get("priority") or 0),
        t.get("updated_at") or "",
    ),
    "priority": lambda t: (-int(t.get("priority") or 0), t.get("due_date") or "9999-12-31"),
    "updated": lambda t: (t.get("updated_at") or "",),
    "title": lambda t: (str(t.get("title") or "").lower(),),
}


def _resolve_task(c: Any, partial: str) -> str:
    return resolve_id(c, partial, endpoint="/tasks", kind="task")


def _resolve_tag(c: Any, name_or_id: str) -> str:
    """Kind-blind resolution, for the surfaces where any kind is a legal
    answer: the list filter and ``task tag add/rm`` (attaching a project
    tag there is a MOVE, ADR-0050, not a mistake to catch here)."""
    if len(name_or_id) >= 32:
        return name_or_id
    rows = get_json(c.get("/tags"))
    matches = [t for t in rows if str(t.get("name")).lower() == name_or_id.lower()]
    if not matches:
        raise CLIError(f"no tag named '{name_or_id}'.")
    return str(matches[0]["id"])


# The kinds ``--tag`` accepts on create. A task's client and project are
# structural (ADR-0050: exactly one of each) and have their own
# single-valued flags, so a repeated ``-t`` can no longer name a second
# client and be silently accepted.
_FREEFORM_KINDS = ("generic",)
_STRUCTURAL_HINT = "A task's client and project are structural: pass them as --client / --project."


def _tag_index(c: Any) -> list[dict[str, Any]]:
    """The whole tag vocabulary in one call, resolved once per command
    instead of once per ``--tag``. Archived tags are included on
    purpose: archiving hides a tag from the pickers, it never stops it
    from being attached."""
    return list(get_json(c.get("/tags", params={"include_archived": "true"})))


def _pick_tag(
    rows: list[dict[str, Any]], name_or_id: str, *, kinds: tuple[str, ...], flag: str
) -> str:
    """Resolve one tag name (case-insensitive) or UUID within ``kinds``.

    Names are unique per (org, kind), so the kind is part of the lookup
    key, not a post-hoc check: '--project Acme' and '--client Acme' can
    legitimately be two different tags.
    """
    needle = name_or_id.strip().lower()
    matches = [
        t
        for t in rows
        if str(t.get("id", "")).lower() == needle or str(t.get("name", "")).lower() == needle
    ]
    wanted = [t for t in matches if str(t.get("kind", "")) in kinds]
    if not wanted:
        if matches:
            raise CLIError(
                f"{flag}: '{name_or_id}' is a {matches[0].get('kind')} tag, not {'/'.join(kinds)}.",
                hint=_STRUCTURAL_HINT,
            )
        raise CLIError(f"{flag}: no {'/'.join(kinds)} tag named '{name_or_id}'.")
    if len(wanted) > 1:
        raise CLIError(
            f"{flag}: '{name_or_id}' matches {len(wanted)} tags.",
            hint="Pass the tag UUID instead.",
        )
    return str(wanted[0]["id"])


class _NotTakeable(enum.StrEnum):
    """Why the server's queue hands a task to no agent. Restated here for the
    reason ``_IndexScope`` is; ``test_why_a_task_is_not_taken`` holds the two
    together."""

    held = "held"
    waiting_for_person = "waiting_for_person"
    decided_against = "decided_against"
    waiting_for_task = "waiting_for_task"
    contract_missing = "contract_missing"


_CONTRACT_COMMAND_OPTION = typer.Option(
    None,
    "--command",
    help="A command assertion, as N:STATEMENT::COMMAND (1:the suite passes::make test). Repeat it.",
)
_CONTRACT_JUDGMENT_OPTION = typer.Option(
    None, "--judgment", help="A judgment, as N:STATEMENT. Repeat it."
)
_CONTRACT_SECTION_OPTION = typer.Option(
    None,
    "--section",
    help="A section, as NAME=TEXT, NAME one of goal, scope, io, data, edge_cases, constraints, "
    "non_changes. Repeat it.",
)


def _contract(
    command: list[str] | None, judgment: list[str] | None, section: list[str] | None
) -> dict[str, Any]:
    """What the contract options say, in the shape the server takes."""
    assertions: list[dict[str, Any]] = []
    for item in command or []:
        head, sep, cmd = item.partition("::")
        number, sep2, statement = head.partition(":")
        if not sep or not sep2 or not number.strip().isdigit():
            raise CLIError(f"--command takes N:STATEMENT::COMMAND; got {item!r}.")
        assertions.append(
            {
                "number": int(number),
                "kind": "command",
                "statement": statement.strip(),
                "command": cmd.strip(),
            }
        )
    for item in judgment or []:
        number, sep, statement = item.partition(":")
        if not sep or not number.strip().isdigit():
            raise CLIError(f"--judgment takes N:STATEMENT; got {item!r}.")
        assertions.append(
            {"number": int(number), "kind": "judgment", "statement": statement.strip()}
        )
    sections: dict[str, str] = {}
    for item in section or []:
        name, sep, text = item.partition("=")
        if not sep:
            raise CLIError(f"--section takes NAME=TEXT; got {item!r}.")
        sections[name.strip()] = text.strip()
    return {"assertions": assertions, "sections": sections}


@app.command("list")
def list_(
    state: str | None = typer.Option(
        None, "--state", "-s", help="Filter by state name (e.g. todo, in_progress, done)."
    ),
    tag: str | None = typer.Option(None, "--tag", "-t", help="Filter by tag name or UUID."),
    archived: bool = typer.Option(
        False, "--archived/--no-archived", help="Include archived tasks."
    ),
    all_states: bool = typer.Option(
        False,
        "--all",
        help="Include the tasks in a terminal state of their workflow; off by default.",
    ),
    not_takeable: _NotTakeable | None = typer.Option(
        None,
        "--not-takeable",
        help="Only the tasks the queue hands to no agent for this reason.",
    ),
    sort: str = typer.Option(
        "due", "--sort", help="Sort key: due | priority | updated | title.", show_default=True
    ),
    reverse: bool = typer.Option(False, "--reverse", "-r", help="Reverse the sort order."),
    limit: int = typer.Option(50, "--limit", "-n", min=1, max=500),
) -> None:
    """List tasks in the active workspace (open tasks only by default)."""
    params: dict[str, str] = {"include_archived": str(archived).lower()}
    if not state and not all_states:
        # Which states close a task is written on the workflow, so the server
        # answers it. A set of names kept here showed wontfix and duplicated
        # as open: 405 rows where the server counted 385 (task 750e6863).
        params["open_only"] = "true"
    if not_takeable is not None:
        params["not_takeable"] = not_takeable.value
    with client() as c:
        if tag:
            params["tag_id"] = _resolve_tag(c, tag)
        rows = get_json(c.get("/tasks", params=params))
        if state:
            rows = [t for t in rows if str(t.get("state")) == state]
    keyfn = _SORT_KEYS.get(sort)
    if keyfn is None:
        raise CLIError(f"unknown --sort '{sort}'. Valid: {', '.join(_SORT_KEYS)}.")
    rows.sort(key=keyfn, reverse=reverse)
    rows = rows[:limit]
    _render_tasks(rows)


@app.command()
def show(
    task_id: str = typer.Argument(
        ...,
        autocompletion=complete_task_id,
        help="Task UUID (short prefixes accepted if unique).",
    ),
) -> None:
    """Show one task with its description, tags, comments and reminders."""
    with client() as c:
        full = _resolve_task(c, task_id)
        task = get_json(c.get(f"/tasks/{full}"))
        # Comments, reminders and ended waits are each their own read with its
        # own scope (comments:read, notifications:read, dependencies:read), and
        # a credential may hold tasks:read without them: the self-service and
        # the extension scope sets hold none of the three. A read refused for
        # a missing scope is left out and said; any other failure still fails.
        left_out: list[dict[str, str]] = []
        comments = _optional_read(c.get(f"/tasks/{full}/comments"), "comments", left_out)
        reminders = _optional_read(c.get(f"/tasks/{full}/reminders"), "reminders", left_out)
        ended = _optional_read(
            c.get("/dependencies/ended", params={"task_id": full, "limit": 5}),
            "ended_waits",
            left_out,
        )
    if json_mode():
        emit_json(
            {
                "task": task,
                "comments": comments,
                "reminders": reminders,
                "ended_waits": ended["items"] if ended is not None else None,
                # Each part that is null above because it was refused, with
                # the server's code; null with no entry here does not occur.
                "left_out": left_out,
            }
        )
        return
    out().print(f"[bold]{task['title']}[/bold]  [dim]({task['state']})[/dim]")
    out().print(
        f"id: {task['id']}  pri: {task['priority']}  ver: {task['version']}"
        f"  assignee: {task.get('assignee_handle') or '-'}"
    )
    if against := task.get("decided_against"):
        by = f" by @{escape(against['decided_by'])}" if against.get("decided_by") else ""
        out().print(
            f"[bold]Decided not to be done[/bold]{by} on {against['decided_at'][:10]} "
            f"(decision {against['decision_id']})"
        )
        if not against["reason_withheld"]:
            cut = "..." if against["reason_truncated"] else ""
            out().print(f"  {escape(against['reason'])}{cut}")
    for hold in task.get("held_back_by") or []:
        out().print(
            f"[bold]Cannot start: it waits for[/bold] {escape(hold['title'])} ({hold['state']}) "
            f"[bold]{_WAITS_FOR[hold['type']]}[/bold]"
        )
        out().print(f"  {escape(_why(hold))}")
        out().print(
            f"  stop waiting: mycelium task unwait {short_id(task['id'])} "
            f"{short_id(hold['task_id'])}"
        )
    for gone in ended["items"] if ended is not None else []:
        out().print(
            f"[bold]Ended:[/bold] {escape(gone['successor_title'])} waited for "
            f"{escape(gone['predecessor_title'])} {_WAITS_FOR[gone['type']]}"
        )
        out().print(f"  {escape(_why(gone))}")
        out().print(f"  {escape(_ended(gone))}; put back: mycelium task rewait {gone['id']}")
    if ended is not None and ended["next_cursor"]:
        out().print("  [dim]and more ended before: GET /dependencies/ended[/dim]")
    if task.get("verifier_id"):
        # Who checks the work in the checking station; a person here asked
        # to, and an agent does not close the task while they are.
        out().print(
            f"verifier: {task.get('verifier_handle') or task['verifier_id']}"
            f"  ({task.get('verifier_kind') or '?'})"
        )
    if task.get("due_date"):
        out().print(f"due: {task['due_date']}")
    if task.get("start_at"):
        out().print(f"start: {task['start_at']}  ({task.get('duration_minutes', '?')}m)")
    if task.get("tags"):
        out().print("tags: " + ", ".join(t.get("name", "") for t in task["tags"]))
    if task.get("description"):
        out().print("\n" + task["description"])
    if reminders:
        out().print("\n[bold]reminders[/bold]")
        for r in reminders:
            out().print(f"  -{r.get('offset_minutes')}m  id={short_id(r.get('id'))}")
    if comments:
        out().print("\n[bold]comments[/bold]")
        for cm in comments:
            out().print(f"  [{short_id(cm.get('id'))}] {cm.get('body')}")
    for part in left_out:
        out().print(
            f"[dim]{_LEFT_OUT[part['part']]} not shown: this credential may not read them "
            f"({part['code']}).[/dim]"
        )


_SCOPE_DENIED = "agent.scope_denied"
_LEFT_OUT = {"comments": "Comments", "reminders": "Reminders", "ended_waits": "Ended waits"}


def _optional_read(resp: Any, part: str, left_out: list[dict[str, str]]) -> Any:
    """The body of a read `task show` can do without, or None when the
    server refused it for a scope the credential lacks, recorded in
    ``left_out``. Only that refusal: a 403 for a role or a person-only act,
    or any other failure, raises as every read does."""
    if resp.status_code == 403 and error_code(resp) == _SCOPE_DENIED:
        left_out.append({"part": part, "code": _SCOPE_DENIED})
        return None
    return get_json(resp)


class _IndexScope(enum.StrEnum):
    """The values of the server's ``index_scope``. Restated here because
    the CLI speaks REST and does not import the core package; a wrong
    value would otherwise reach the API as a 422 instead of being
    refused by typer with the valid set."""

    org = "org"
    none = "none"


@app.command()
def add(
    title: str = typer.Argument(..., help="Task title."),
    description: str | None = typer.Option(
        None,
        "--description",
        "-d",
        help="Task description. Use '-' to read from stdin; omit to open $EDITOR.",
    ),
    due: str | None = typer.Option(
        None, "--due", help="Due date (YYYY-MM-DD or 'today'/'tomorrow')."
    ),
    importance: int | None = typer.Option(
        None,
        "--importance",
        "-I",
        min=1,
        max=5,
        help="Eisenhower importance (1..5, 1=Critical). Default Low (4).",
    ),
    urgency: int | None = typer.Option(
        None,
        "--urgency",
        "-U",
        min=1,
        max=5,
        help="Eisenhower urgency (1..5, 1=Now). Default Low (4).",
    ),
    client_tag: str | None = typer.Option(
        None,
        "--client",
        help="Client tag name or UUID. Optional: the project decides the client, "
        "so this only asserts the one you expect.",
    ),
    project_tag: str | None = typer.Option(
        None,
        "--project",
        help="Project tag name or UUID. Omitted = the workspace default project.",
    ),
    tag: list[str] = typer.Option(
        [], "--tag", "-t", help="Generic tag name or UUID; pass multiple times."
    ),
    parent: str | None = typer.Option(
        None,
        "--parent",
        autocompletion=complete_task_id,
        help="File it under this task: its UUID or a unique prefix.",
    ),
    command: list[str] | None = _CONTRACT_COMMAND_OPTION,
    judgment: list[str] | None = _CONTRACT_JUDGMENT_OPTION,
    section: list[str] | None = _CONTRACT_SECTION_OPTION,
    no_editor: bool = typer.Option(
        False, "--no-editor", help="Do not open $EDITOR even if description is empty."
    ),
    index_scope: _IndexScope | None = typer.Option(
        None,
        "--index-scope",
        help="org|none. 'none' creates the task already out of the search index, "
        "instead of indexing it and unindexing it a moment later.",
    ),
    idempotency_key: str | None = typer.Option(None, "--idempotency-key", help=IDEMPOTENCY_HELP),
) -> None:
    """Create a task. With no -d/--description, opens $EDITOR for the body.

    --command and --judgment write its contract, what done means: no agent
    takes a task another agent created without one."""
    if description == "-":
        import sys as _sys

        description = body_or_none(_sys.stdin.read())
    elif description is None and not no_editor:
        description = body_or_none(edit_in_editor(f"# {title}\n\n"))
    # ``priority`` is intentionally not a CLI option: it is a calculated
    # field (importance x urgency, clamped 1..25). Pass --importance /
    # --urgency instead; defaults to Low/Low (4/4 -> priority 16) at the
    # backend when omitted.
    payload: dict[str, Any] = {"title": title}
    if importance is not None:
        payload["importance"] = importance
    if urgency is not None:
        payload["urgency"] = urgency
    if description:
        payload["description"] = description
    due_date = _parse_due(due)
    if due_date:
        payload["due_date"] = due_date.isoformat()
    if index_scope is not None:
        payload["index_scope"] = index_scope.value
    if command or judgment or section:
        payload["contract"] = _contract(command, judgment, section)
    with client() as c:
        if client_tag or project_tag or tag:
            rows = _tag_index(c)
            ids: list[str] = []
            if client_tag:
                ids.append(_pick_tag(rows, client_tag, kinds=("client",), flag="--client"))
            if project_tag:
                ids.append(_pick_tag(rows, project_tag, kinds=("project",), flag="--project"))
            ids += [_pick_tag(rows, t, kinds=_FREEFORM_KINDS, flag="--tag") for t in tag]
            # POST /tasks takes one flat bag; the server sorts it by kind
            # in tag_assignment.resolve_structural. So the structural
            # pair rides WITH the create instead of being attached
            # afterwards, and a --client contradicting --project is
            # refused before any row exists (ADR-0050).
            payload["tag_ids"] = ids
        if parent is not None:
            payload["parent_task_id"] = _resolve_task(c, parent)
        created = post_create(c, "/tasks", json=payload, idempotency_key=idempotency_key)
    if json_mode():
        emit_json(created)
        return
    success(f"Created task [bold]{short_id(created['id'])}[/bold] — {created['title']}")
    if _NotTakeable.contract_missing.value in created.get("not_takeable", []):
        warn(
            "no agent takes it until it says what done means. Write it with:\n"
            f"  mycelium task contract-set {short_id(created['id'])} --judgment '1:WHAT DONE MEANS'"
        )
    print_similar(created)


@app.command()
def edit(
    task_id: str = typer.Argument(..., autocompletion=complete_task_id),
    title: str | None = typer.Option(None, "--title"),
    description: str | None = typer.Option(
        None,
        "--description",
        "-d",
        help="New description. '-' = stdin; '@' = open $EDITOR pre-loaded with current body.",
    ),
    due: str | None = typer.Option(
        None, "--due", help="YYYY-MM-DD, 'today', 'tomorrow', or '-' to clear."
    ),
    importance: int | None = typer.Option(None, "--importance", "-I", min=1, max=5),
    urgency: int | None = typer.Option(None, "--urgency", "-U", min=1, max=5),
    billable: bool | None = typer.Option(None, "--billable/--unbillable"),
    location: str | None = typer.Option(None, "--location"),
    index_scope: _IndexScope | None = typer.Option(
        None,
        "--index-scope",
        help="org|none. 'none' keeps title and description out of the search index. "
        "It does not hide the task: it stays readable and stays matched by 'task list -q'.",
    ),
) -> None:
    """Patch task fields. Only fields you pass are changed. ``priority``
    is a calculated field (importance x urgency); patch the axes."""
    with client() as c:
        full = _resolve_task(c, task_id)
        current = get_json(c.get(f"/tasks/{full}"))
        payload: dict[str, Any] = {"expected_version": current["version"]}
        if title is not None:
            payload["title"] = title
        if description == "-":
            import sys as _sys

            payload["description"] = _sys.stdin.read()
        elif description == "@":
            edited = edit_in_editor(current.get("description") or "")
            # Same rule as the note body: a failed editor changes nothing.
            if edited is None:
                raise CLIError("editor failed; nothing was changed.")
            payload["description"] = edited
        elif description is not None:
            payload["description"] = description
        if due == "-":
            payload["due_date"] = None
        elif due is not None:
            d = _parse_due(due)
            payload["due_date"] = d.isoformat() if d else None
        for key, val in (
            ("importance", importance),
            ("urgency", urgency),
            ("billable", billable),
            ("location", location),
            ("index_scope", index_scope.value if index_scope else None),
        ):
            if val is not None:
                payload[key] = val
        result = get_json(c.patch(f"/tasks/{full}", json=payload))
    if json_mode():
        emit_json(result)
        return
    success(f"updated task {short_id(full)} (v{result.get('version')})")


_WORKER_OPTION = typer.Option(
    None,
    "--worker",
    "-w",
    help=f"The worker to move it as. Default: ${worker_cmd.ENV_VAR} (mycelium worker open).",
)
# What a checker reports with the move that ends its check (docs/adr/0103),
# and what its possession of the task cost it.
_SHA_OPTION = typer.Option(None, "--sha", help="The commit checked.")
_RAN_OPTION = typer.Option(
    None,
    "--ran",
    help="An acceptance command run, as EXIT:COMMAND (0:make test), or EXIT/COUNT:COMMAND "
    "with how many elements it examined (0/412:pytest core/tests). Repeat it, in order.",
)
_CAUSE_OPTION = typer.Option(
    None,
    "--cause",
    help="Why the check failed, sending the work back: spec, implementation, gate or tool. "
    "Required of an agent sending work back from the checking station.",
)
_ASSERT_OPTION = typer.Option(
    None,
    "--assert",
    help="The check of an assertion of the task's contract (mycelium task contract): "
    "N:pass, N:fail or N:inconclusive for a judgment, N:EXIT:COMMAND or "
    "N:EXIT/COUNT:COMMAND for a command assertion. Repeat it, one per assertion.",
)
_ATTACK_OPTION = typer.Option(
    None,
    "--attack",
    help="An attack on the delivery, as KIND:EXPECTED:EXIT:COMMAND, KIND one of mutant, "
    "perturbation or absence (perturbation:1:1:pytest -k broken). A mutant's clean run, "
    "base tests, changed paths and criteria go in --report-file.",
)
_REPORT_FILE_OPTION = typer.Option(
    None,
    "--report-file",
    help="A JSON object with more of the report (base_tests, changed_paths, criteria, "
    "attacks with their clean run): its keys are added to what the other options give.",
)
_TOKENS_OPTION = typer.Option(None, "--tokens", min=0, help="Tokens this possession cost.")
_CREDITS_OPTION = typer.Option(None, "--credits", min=0.0, help="Credits it cost.")
# The question a task returned to a person carries (docs/adr/0122): written
# by the agent that returns it, answered by the person.
_CONTEXT_OPTION = typer.Option(None, "--context", help="What the person needs to know.")
_QUESTION_OPTION = typer.Option(None, "--question", help="The question they decide.")
_ASK_OPTION = typer.Option(
    None,
    "--option",
    help="An option, as 'label::consequence'; repeat it, one per option. The label says "
    "what the option is, never a number or a letter.",
)
_RECOMMEND_OPTION = typer.Option(None, "--recommend", help="The label you recommend.")
_WHY_OPTION = typer.Option(None, "--why", help="Why you recommend it.")
_NO_OTHER_OPTION = typer.Option(
    False, "--no-other", help="The person may only pick an option, not answer in words."
)


def _request(
    context: str | None,
    question: str | None,
    options: list[str] | None,
    recommend: str | None,
    why: str | None,
    no_other: bool,
) -> dict[str, Any] | None:
    """The question for the person from the options, or None when none was
    given. Whether it is readable is the server's to check."""
    given = (context, question, options, recommend, why)
    if all(v is None for v in given):
        return None
    if any(v is None for v in given):
        raise CLIError(
            "A question for the person takes --context, --question, at least one --option, "
            "--recommend and --why."
        )
    parsed: list[dict[str, str]] = []
    for raw in options or []:
        label, sep, consequence = raw.partition("::")
        if not sep:
            raise CLIError(f"--option takes 'label::consequence'; got {raw!r}.")
        parsed.append({"label": label.strip(), "consequence": consequence.strip()})
    return {
        "context": context,
        "question": question,
        "options": parsed,
        "recommended": recommend,
        "recommendation": why,
        "admits_other": not no_other,
    }


def _ran(item: str, option: str) -> dict[str, Any]:
    """EXIT:COMMAND or EXIT/COUNT:COMMAND, the count being how many elements
    the command examined."""
    head, sep, command = item.partition(":")
    code, slash, count = head.partition("/")
    try:
        exit_code: int | None = int(code)
        checked_count: int | None = int(count) if slash else None
    except ValueError:
        exit_code = None
        checked_count = None
    if not sep or exit_code is None or (slash and checked_count is None) or not command.strip():
        raise CLIError(
            f"{option} takes EXIT:COMMAND or EXIT/COUNT:COMMAND, as 0:make test or "
            f"0/412:pytest; got {item!r}."
        )
    entry: dict[str, Any] = {"command": command.strip(), "exit_code": exit_code}
    if checked_count is not None:
        entry["checked_count"] = checked_count
    return entry


_OUTCOMES = ("pass", "fail", "inconclusive")


def _assertion(item: str) -> dict[str, Any]:
    number, sep, rest = item.partition(":")
    if not sep or not number.strip().isdigit():
        raise CLIError(f"--assert takes N:OUTCOME or N:EXIT:COMMAND; got {item!r}.")
    if rest.strip() in _OUTCOMES:
        return {"number": int(number), "outcome": rest.strip()}
    return {"number": int(number), **_ran(rest, "--assert")}


def _attack(item: str) -> dict[str, Any]:
    parts = item.split(":", 3)
    try:
        kind, expected, code, command = parts
        return {
            "kind": kind.strip(),
            "expected_exit": int(expected),
            "exit_code": int(code),
            "command": command.strip(),
        }
    except ValueError:
        raise CLIError(
            f"--attack takes KIND:EXPECTED:EXIT:COMMAND, as perturbation:1:1:pytest; got {item!r}."
        ) from None


def _check_report(
    sha: str | None,
    ran: list[str] | None,
    cause: str | None,
    request: dict[str, Any] | None = None,
    asserted: list[str] | None = None,
    attacks: list[str] | None = None,
    report_file: Path | None = None,
) -> dict[str, Any] | None:
    """The report of a check from the options, or None when none was given.
    The shape is the server's to check; the options are only split here."""
    report: dict[str, Any] = {}
    if report_file is not None:
        try:
            extra = json.loads(report_file.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise CLIError(f"--report-file: {exc}") from None
        if not isinstance(extra, dict):
            raise CLIError("--report-file holds a JSON object.")
        report.update(extra)
    report.update(
        {k: v for k, v in (("sha", sha), ("cause", cause), ("request", request)) if v is not None}
    )
    commands = [_ran(item, "--ran") for item in ran or []]
    if commands:
        report["commands"] = commands
    if asserted:
        report["assertions"] = [_assertion(item) for item in asserted]
    if attacks:
        report["attacks"] = [*report.get("attacks", []), *(_attack(a) for a in attacks)]
    return report or None


def _cost(tokens: int | None, credits: float | None) -> dict[str, Any] | None:
    cost = {k: v for k, v in (("tokens", tokens), ("credits", credits)) if v is not None}
    return cost or None


@app.command()
def done(
    task_id: str = typer.Argument(
        ..., autocompletion=complete_task_id, help="Task to mark as done."
    ),
    worker: str | None = _WORKER_OPTION,
    sha: str | None = _SHA_OPTION,
    ran: list[str] | None = _RAN_OPTION,
    asserted: list[str] | None = _ASSERT_OPTION,
    attack: list[str] | None = _ATTACK_OPTION,
    report_file: Path | None = _REPORT_FILE_OPTION,
    tokens: int | None = _TOKENS_OPTION,
    credits: float | None = _CREDITS_OPTION,
) -> None:
    """Transition the task to the 'done' state.

    The CLI moves as an agent, so it closes only from a checking station,
    work it did not author in this round, on a task with no person as
    verifier; its own work goes to 'verify'. The close is recorded as a
    check, with ``--sha``, each ``--ran``, the check of every assertion of
    the contract (``--assert``) and each ``--attack``."""
    _transition(
        task_id,
        target_name="done",
        worker=worker,
        report=_check_report(
            sha, ran, None, asserted=asserted, attacks=attack, report_file=report_file
        ),
        cost=_cost(tokens, credits),
    )


@app.command()
def verify(
    task_id: str = typer.Argument(
        ..., autocompletion=complete_task_id, help="Task to mark as awaiting verification."
    ),
    worker: str | None = _WORKER_OPTION,
) -> None:
    """Transition the task to the 'verify' state (pre-done, user gate)."""
    _transition(task_id, target_name="verify", worker=worker)


@app.command()
def to(
    task_id: str = typer.Argument(..., autocompletion=complete_task_id),
    state: str = typer.Argument(..., help="Target state name."),
    worker: str | None = _WORKER_OPTION,
    duplicate_of: str | None = typer.Option(
        None,
        "--duplicate-of",
        autocompletion=complete_task_id,
        help="The task this one duplicates, when the state asks for it (duplicated).",
    ),
    decision: str | None = typer.Option(
        None,
        "--decision",
        help="The id of the decision a person recorded that the work will not be "
        "done (mycelium task decide wontfix), when the state asks for it (wontfix).",
    ),
    sha: str | None = _SHA_OPTION,
    ran: list[str] | None = _RAN_OPTION,
    cause: str | None = _CAUSE_OPTION,
    context: str | None = _CONTEXT_OPTION,
    question: str | None = _QUESTION_OPTION,
    option: list[str] | None = _ASK_OPTION,
    recommend: str | None = _RECOMMEND_OPTION,
    why: str | None = _WHY_OPTION,
    no_other: bool = _NO_OTHER_OPTION,
    asserted: list[str] | None = _ASSERT_OPTION,
    attack: list[str] | None = _ATTACK_OPTION,
    report_file: Path | None = _REPORT_FILE_OPTION,
    base_sha: str | None = typer.Option(
        None, "--base-sha", help="Taking the work: the commit it starts from, frozen with it."
    ),
    repository: str | None = typer.Option(
        None, "--repository", help="Taking the work: the repository it is done in."
    ),
    tokens: int | None = _TOKENS_OPTION,
    credits: float | None = _CREDITS_OPTION,
) -> None:
    """Generic transition: ``mycelium task to <id> in_progress``.

    Closing from the checking station as its checker, a state may ask for
    more than the check: ``--duplicate-of`` names the task this one
    duplicates, ``--decision`` the decision a person recorded.

    Leaving the checking station ends a check, which is recorded: ``--sha``
    the commit checked, ``--ran`` each acceptance command with its exit
    code, and, sending the work back, ``--cause``. A send-back that returns
    the task to a person (the one that reaches the workflow's threshold, or
    one with cause spec) carries the question they decide: ``--context``,
    ``--question``, each ``--option``, ``--recommend`` and ``--why``. ``--tokens`` and
    ``--credits`` are what holding the task cost."""
    _transition(
        task_id,
        target_name=state,
        worker=worker,
        duplicate_of=duplicate_of,
        decision=decision,
        report=_check_report(
            sha,
            ran,
            cause,
            _request(context, question, option, recommend, why, no_other),
            asserted=asserted,
            attacks=attack,
            report_file=report_file,
        ),
        cost=_cost(tokens, credits),
        base={
            k: v for k, v in (("base_sha", base_sha), ("repository", repository)) if v is not None
        },
    )


@app.command()
def verifier(
    task_id: str = typer.Argument(..., autocompletion=complete_task_id),
    who: str | None = typer.Argument(
        None, help="A handle (angelo, @angelo) or a member's email. Omit with --clear."
    ),
    clear: bool = typer.Option(False, "--clear", help="Name nobody as the verifier."),
) -> None:
    """Name who checks this task's work in the checking station, or nobody.

    Not the assignee, who does the work. A person named here asked to check
    it themselves, and an agent does not close the task while they are.
    The CLI's token is an agent's: it can name a person, and only a
    person's session (``mycelium auth unlock``) removes or replaces one."""
    if (who is None) == (not clear):
        raise CLIError("name a verifier or pass --clear, not both and not neither.")
    with client() as c:
        full = _resolve_task(c, task_id)
        task = get_json(c.get(f"/tasks/{full}"))
        body: dict[str, Any] = {"task_id": full, "expected_version": task["version"]}
        if who is not None:
            body["verifier_handle"] = who
        got = get_json(c.post("/tasks/verifier", json=body))
    if json_mode():
        emit_json(got)
        return
    name = got.get("verifier_handle")
    success(f"task {short_id(full)} verifier: [bold]{name or '-'}[/bold]")


@app.command()
def checks(task_id: str = typer.Argument(..., autocompletion=complete_task_id)) -> None:
    """The checks of a task, oldest first: who checked it and with which
    model, the outcome, the commit, the commands with their exit codes and
    how many elements each examined, why
    a failed one failed, and whether the work it closed was reopened."""
    with client() as c:
        full = _resolve_task(c, task_id)
        rows = get_json(c.get("/tasks/checks", params={"task_id": full}))
    if json_mode():
        emit_json(rows)
        return
    if not rows:
        info("no checks recorded.")
        return
    for r in rows:
        who = r.get("model") or r["checker_class"]
        line = f"{r['recorded_at'][:16]}  round {r['work_round']}  {r['outcome']:<10}  {who}"
        if r.get("cause"):
            line += f"  cause: {r['cause']}"
        if r.get("sha"):
            line += f"  sha: {r['sha'][:12]}"
        if r.get("reopened_at"):
            line += f"  reopened {r['reopened_at'][:16]}"
        out().print(line)
        for cmd in r.get("commands") or []:
            count = cmd.get("checked_count")
            seen = "" if count is None else f", {count} checked"
            out().print(f"    [{cmd['exit_code']}{seen}] {cmd['command']}")


@app.command()
def contract(
    task_id: str = typer.Argument(..., autocompletion=complete_task_id),
    history: bool = typer.Option(
        False, "--history", help="Every revision and every attempt's commitment, oldest first."
    ),
) -> None:
    """The task's contract: its numbered assertions, each a command that
    passes by exiting 0 or a judgment, the current attempt's commitment (the
    contract frozen when the work was taken, with its base commit) and how
    complete it is."""
    with client() as c:
        full = _resolve_task(c, task_id)
        if history:
            got = get_json(c.get("/tasks/contract-history", params={"task_id": full}))
        else:
            got = get_json(c.get("/tasks/contract", params={"task_id": full}))
    if json_mode():
        emit_json(got)
        return
    revisions = got["revisions"] if history else [got["contract"]] if got["contract"] else []
    if not revisions:
        info("no contract: " + ("its description" if got.get("implicit") else "none written"))
    for rev in revisions:
        out().print(
            f"revision {rev['revision']}  by {rev['author_class']}  {rev['created_at'][:16]}"
        )
        for a in rev["assertions"]:
            tail = f"  [{a['command']}]" if a.get("command") else ""
            out().print(f"  {a['number']}. ({a['kind']}) {a['statement']}{tail}")
    for cm in got["commitments"] if history else [got["commitment"]] if got["commitment"] else []:
        base = f"  base {cm['base_sha'][:12]}" if cm.get("base_sha") else ""
        out().print(f"attempt {cm['check_round']}: {cm['state']}{base}")
    if not history:
        done_ = got["completeness"]
        out().print(f"completeness {done_['score']}/{done_['of']}")


@app.command("contract-set")
def contract_set(
    task_id: str = typer.Argument(..., autocompletion=complete_task_id),
    command: list[str] | None = _CONTRACT_COMMAND_OPTION,
    judgment: list[str] | None = _CONTRACT_JUDGMENT_OPTION,
    section: list[str] | None = _CONTRACT_SECTION_OPTION,
    reason: str | None = typer.Option(None, "--reason", help="Why it changes."),
) -> None:
    """Write a revision of the task's contract. Once the work is taken it is
    frozen: an agent that authored the round does not revise it."""
    contract = _contract(command, judgment, section)
    with client() as c:
        full = _resolve_task(c, task_id)
        body: dict[str, Any] = {"task_id": full, **contract}
        if reason is not None:
            body["reason"] = reason
        got = get_json(c.post("/tasks/contract", json=body))
    if json_mode():
        emit_json(got)
        return
    success(f"task {short_id(full)} contract revision {got['contract']['revision']}")


def _print_handoff(got: dict[str, Any]) -> None:
    by = got.get("worker_label") or (got["worker_id"] or "a person")
    out().print(
        f"handoff of {got['written_at'][:16]}  by {by}"
        + ("" if got["this_round"] else "  (an earlier round)"),
        markup=False,
    )
    for title, key in (
        ("OUTSIDE THE HUB", "outside_text"),
        ("DONE", "done"),
        ("REMAINING", "remaining"),
        ("DECIDED", "decided"),
        ("DOUBTS", "doubts"),
    ):
        out().print(f"\n{title}", markup=False)
        if key == "outside_text" and got.get("reread_first"):
            out().print(got["reread_first"], markup=False)
        out().print(got[key] or "nothing", markup=False)


@app.command()
def handoff(task_id: str = typer.Argument(..., autocompletion=complete_task_id)) -> None:
    """The last handoff written on the task: what lives outside Mycelium
    first, with the command that reads each state again, then what was done,
    what remains, what was decided and the doubts."""
    with client() as c:
        full = _resolve_task(c, task_id)
        read = get_json(c.get("/tasks/handoff", params={"task_id": full}))
    got = read["handoff"]
    stray = read.get("of_no_task")
    if stray is not None:
        warn(stray["message"])
    if json_mode():
        emit_json(got)
        return
    if got is None:
        info("no handoff written on this task.")
        return
    _print_handoff(got)


_TAKE_BASE_OPTION = typer.Option(
    None, "--base-sha", help="The commit the work starts from, frozen with the take."
)
_TAKE_REPOSITORY_OPTION = typer.Option(
    None, "--repository", help="The repository the work is done in."
)
_TAKE_CONTEXT_OPTION = typer.Option(
    True, "--context/--no-context", help="Print what the worker needs to work the task."
)


def _taking_worker(worker: str | None) -> str:
    raw_worker = worker_cmd.current_worker(worker)
    if raw_worker is None:
        raise CLIError(
            "the CLI takes a task as a worker, and this shell has none.",
            hint='Run: eval "$(mycelium worker open)"   (or pass --worker)',
        )
    return worker_cmd.parse_worker(raw_worker)


def _print_taken(lease: dict[str, Any], context: dict[str, Any] | None) -> None:
    success(f"task {short_id(lease['task_id'])} taken until {lease['expires_at'][:16]}")
    if context is not None:
        out().print(f"\n{context['text']}", markup=False, highlight=False)
        # The text does not repeat what it left out: the list is beside it.
        for left in context.get("omitted") or []:
            how = left.get("ask") or f"read_text(cursor='{left['cursor']}')"
            out().print(f"- {left['section']}: {left['reason']}: {how}", markup=False)


@app.command()
def take(
    task_id: str = typer.Argument(..., autocompletion=complete_task_id),
    worker: str | None = _WORKER_OPTION,
    base_sha: str | None = _TAKE_BASE_OPTION,
    repository: str | None = _TAKE_REPOSITORY_OPTION,
    decision: str | None = typer.Option(
        None,
        "--decision",
        help="The person's decision that the task is not to be done (its full id, from "
        "`task show`), to take it and bring it to its close.",
    ),
    context: bool = _TAKE_CONTEXT_OPTION,
) -> None:
    """Take a task for this shell's worker, and print its context: a person's
    decision against it, why it was last sent back, what it asks for, its
    contract and plan, the last handoff, where the work is and the step to do
    first."""
    worker_id = _taking_worker(worker)
    with client() as c:
        c.worker = worker_id
        full = _resolve_task(c, task_id)
        with worker_cmd.explain_worker_errors(worker_id):
            got = get_json(
                c.post(
                    f"/tasks/{full}/leases",
                    json={
                        "worker_id": worker_id,
                        "include_context": context,
                        **({"base_sha": base_sha} if base_sha is not None else {}),
                        **({"repository": repository} if repository is not None else {}),
                        **({"decision_id": decision} if decision is not None else {}),
                    },
                )
            )
    if json_mode():
        emit_json(got)
        return
    _print_taken(got, got.get("context"))


@app.command()
def pull(
    state: str = typer.Argument(..., help="The state to take from, by name (todo, verify)."),
    into: str | None = typer.Option(
        None, "--into", help="Move the task into this state as it is taken."
    ),
    worker: str | None = _WORKER_OPTION,
    base_sha: str | None = _TAKE_BASE_OPTION,
    repository: str | None = _TAKE_REPOSITORY_OPTION,
    context: bool = _TAKE_CONTEXT_OPTION,
) -> None:
    """Take the next free task of a state of the default workflow, and print
    its context as ``take`` does."""
    worker_id = _taking_worker(worker)
    with client() as c:
        c.worker = worker_id
        default = next((w for w in get_json(c.get("/workflows")) if w.get("is_default")), None)
        if default is None:
            raise CLIError("this workspace has no default workflow.")
        states = {
            str(s["name"]): str(s["id"])
            for s in get_json(c.get(f"/workflows/{default['id']}/states"))
        }
        for name in (state, into):
            if name is not None and name not in states:
                raise CLIError(f"no state '{name}'. Available: {', '.join(states)}")
        with worker_cmd.explain_worker_errors(worker_id):
            got = get_json(
                c.post(
                    "/tasks/leases/pull",
                    json={
                        "worker_id": worker_id,
                        "state_id": states[state],
                        "include_context": context,
                        **({"transition_to": states[into]} if into is not None else {}),
                        **({"base_sha": base_sha} if base_sha is not None else {}),
                        **({"repository": repository} if repository is not None else {}),
                    },
                )
            )
    if json_mode():
        emit_json(got)
        return
    _print_taken(got["lease"], got.get("context"))


_HANDOFF_DONE_OPTION = typer.Option(None, "--done", help="One thing done. Repeat it.")
_HANDOFF_OUTSIDE_OPTION = typer.Option(
    None,
    "--outside",
    help="What lives outside Mycelium, as WHAT::STATE::COMMAND, the command the one that reads "
    "its state again (CI run 812::running::gh run view 812). Repeat it.",
)
_HANDOFF_FILE_OPTION = typer.Option(
    None,
    "--file",
    help="The whole handoff as JSON (done, remaining, decided, doubts, outside), where each "
    "thing done carries its sha, command, exit_code and assertion.",
    exists=True,
    dir_okay=False,
)


@app.command("handoff-write")
def handoff_write(
    task_id: str = typer.Argument(..., autocompletion=complete_task_id),
    done_: list[str] | None = _HANDOFF_DONE_OPTION,
    remaining: str = typer.Option("", "--remaining", help="What remains, the next step first."),
    decided: str = typer.Option("", "--decided", help="What was decided, and why."),
    doubts: str = typer.Option("", "--doubts", help="What you are not sure of."),
    outside: list[str] | None = _HANDOFF_OUTSIDE_OPTION,
    file: Path | None = _HANDOFF_FILE_OPTION,
    worker: str | None = _WORKER_OPTION,
) -> None:
    """Write this worker's handoff on the task, into its work note. The CLI
    moves and releases as an agent, so it needs one in the round before
    'verify' and before giving the task back."""
    raw_worker = worker_cmd.current_worker(worker)
    if raw_worker is None:
        raise CLIError(
            "the CLI writes a handoff as a worker, and this shell has none.",
            hint='Run: eval "$(mycelium worker open)"   (or pass --worker)',
        )
    body: dict[str, Any]
    if file is not None:
        if done_ or outside or remaining or decided or doubts:
            raise CLIError("pass the handoff with --file or with the options, not both.")
        try:
            body = json.loads(file.read_text(encoding="utf-8"))
        except ValueError as exc:
            raise CLIError(f"{file} is not JSON: {exc}") from exc
        if not isinstance(body, dict):
            raise CLIError(f"{file} does not hold a JSON object.")
    else:
        if not done_:
            raise CLIError("say what was done with --done; nothing done is said as one entry.")
        entries: list[dict[str, str]] = []
        for item in outside or []:
            parts = item.split("::", 2)
            if len(parts) != 3:
                raise CLIError(f"--outside takes WHAT::STATE::COMMAND; got {item!r}.")
            what, state, command = (x.strip() for x in parts)
            entries.append({"what": what, "state": state, "command": command})
        body = {
            "done": [{"what": x} for x in done_],
            "remaining": remaining,
            "decided": decided,
            "doubts": doubts,
            "outside": entries,
        }
    with client() as c:
        c.worker = worker_cmd.parse_worker(raw_worker)
        full = _resolve_task(c, task_id)
        got = get_json(c.post("/tasks/handoff", json={**body, "task_id": full}))
    if json_mode():
        emit_json(got)
        return
    success(f"handoff written on task {short_id(full)}")


@app.command()
def escapes(
    since: str | None = typer.Option(
        None, "--since", help="Count checks recorded from this instant on (ISO-8601 with offset)."
    ),
) -> None:
    """How many defects escape the check, per configuration: of the work each
    configuration closed, the share reopened afterwards."""
    with client() as c:
        rows = get_json(
            c.get("/tasks/escape-rates", params={"since": since} if since is not None else None)
        )
    if json_mode():
        emit_json(rows)
        return
    if not rows:
        info("no closed checks recorded.")
        return
    for r in rows:
        same = {True: "same model", False: "other model", None: "undeclared"}[r.get("same_model")]
        rate = f"{r['rate']:.1%}" if r.get("rate") is not None else "-"
        out().print(
            f"{r['checker_class']:<7} {r.get('model') or '-':<24} {same:<12} "
            f"closed {r['closed']:>4}  reopened {r['reopened']:>4}  rate {rate}"
        )


@app.command()
def archive(task_id: str = typer.Argument(..., autocompletion=complete_task_id)) -> None:
    """Archive (soft-hide) a task."""
    _versioned_action(task_id, "archive")


@app.command()
def unarchive(task_id: str = typer.Argument(..., autocompletion=complete_task_id)) -> None:
    """Restore an archived task to the active list."""
    _versioned_action(task_id, "unarchive")


@app.command("delete")
def delete_(task_id: str = typer.Argument(..., autocompletion=complete_task_id)) -> None:
    """Soft-delete a task (recoverable from trash)."""
    _versioned_action(task_id, "delete")


@app.command()
def restore(task_id: str = typer.Argument(..., autocompletion=complete_task_id)) -> None:
    """Restore a soft-deleted task."""
    _versioned_action(task_id, "restore")


# --- tag / comment / remind / attach sub-groups -----------------------

tag_app = typer.Typer(no_args_is_help=True, help="Add/remove tags on a task.")
app.add_typer(tag_app, name="tag")

comment_app = typer.Typer(no_args_is_help=True, help="Comments on a task.")
app.add_typer(comment_app, name="comment")

remind_app = typer.Typer(no_args_is_help=True, help="Reminders on a task.")
app.add_typer(remind_app, name="remind")

attach_app = typer.Typer(no_args_is_help=True, help="Attachments on a task.")
app.add_typer(attach_app, name="attach")

desc_app = typer.Typer(
    no_args_is_help=True,
    help="Partial writes on a task's description (append/prepend) without resending the body.",
)
app.add_typer(desc_app, name="desc")


@tag_app.command("add")
def tag_add(
    task_id: str = typer.Argument(..., autocompletion=complete_task_id),
    tag: str = typer.Argument(...),
) -> None:
    """Attach a tag (by name or UUID) to a task."""
    with client() as c:
        full = _resolve_task(c, task_id)
        tag_id = _resolve_tag(c, tag)
        resp = c.post(f"/tasks/{full}/tags", json={"tag_id": tag_id})
        if resp.status_code not in (200, 204):
            get_json(resp)
    success(f"tagged {short_id(full)} with '{tag}'")


@tag_app.command("rm")
def tag_rm(
    task_id: str = typer.Argument(..., autocompletion=complete_task_id),
    tag: str = typer.Argument(...),
) -> None:
    """Detach a tag from a task."""
    with client() as c:
        full = _resolve_task(c, task_id)
        tag_id = _resolve_tag(c, tag)
        resp = c.delete(f"/tasks/{full}/tags/{tag_id}")
        if resp.status_code not in (200, 204):
            get_json(resp)
    success(f"detached '{tag}' from {short_id(full)}")


@comment_app.command("add")
def comment_add(
    task_id: str = typer.Argument(..., autocompletion=complete_task_id),
    body: str | None = typer.Option(
        None, "--body", "-m", help="Comment body. Use '-' for stdin; omit to open $EDITOR."
    ),
    idempotency_key: str | None = typer.Option(None, "--idempotency-key", help=IDEMPOTENCY_HELP),
) -> None:
    """Post a comment on a task."""
    if body == "-":
        import sys as _sys

        body = _sys.stdin.read()
    elif body is None:
        body = edit_in_editor("")
    body = body_or_none(body)
    if body is None:
        raise CLIError("empty comment body, aborting.")
    with client() as c:
        full = _resolve_task(c, task_id)
        cm = post_create(
            c, f"/tasks/{full}/comments", json={"body": body}, idempotency_key=idempotency_key
        )
    if json_mode():
        emit_json(cm)
        return
    success(f"comment {short_id(cm.get('id'))} added on {short_id(full)}")


@comment_app.command("list")
def comment_list(task_id: str = typer.Argument(..., autocompletion=complete_task_id)) -> None:
    """List comments on a task."""
    with client() as c:
        full = _resolve_task(c, task_id)
        rows = get_json(c.get(f"/tasks/{full}/comments"))
    if json_mode():
        emit_json(rows)
        return
    if not rows:
        info("[dim]no comments.[/dim]")
        return
    emit_table(
        None,
        ["id", "author", "body"],
        [
            (short_id(r.get("id")), short_id(r.get("author_identity_id")), r.get("body"))
            for r in rows
        ],
    )


@comment_app.command("resolve")
def comment_resolve(
    annotation_id: str = typer.Argument(..., help="Comment id (full UUID)."),
) -> None:
    """Mark a task comment resolved."""
    with client() as c:
        version = int(get_json(c.get(f"/annotations/{annotation_id}"))["version"])
        get_json(
            c.post(f"/annotations/{annotation_id}/resolve", json={"expected_version": version})
        )
    success(f"resolved comment {short_id(annotation_id)}")


@remind_app.command("add")
def remind_add(
    task_id: str = typer.Argument(..., autocompletion=complete_task_id),
    offset_minutes: int = typer.Argument(
        ..., help="Minutes before due_date to fire (e.g. 60 = 1h, 1440 = 1 day)."
    ),
) -> None:
    """Add a pre-due reminder."""
    with client() as c:
        full = _resolve_task(c, task_id)
        r = get_json(c.post(f"/tasks/{full}/reminders", json={"offset_minutes": offset_minutes}))
    if json_mode():
        emit_json(r)
        return
    success(f"reminder {short_id(r.get('id'))} set -{offset_minutes}m on {short_id(full)}")


@remind_app.command("rm")
def remind_rm(
    task_id: str = typer.Argument(..., autocompletion=complete_task_id),
    reminder_id: str = typer.Argument(..., help="Reminder UUID (full or unique short prefix)."),
) -> None:
    """Remove a reminder."""
    with client() as c:
        full = _resolve_task(c, task_id)
        # Reminders live under a nested collection, so we cannot use the
        # generic ``resolve_id`` helper (which assumes a top-level list
        # endpoint). Do the prefix match against the task's own reminder
        # list instead.
        rem_full = reminder_id
        if len(reminder_id) < 32:
            rows = get_json(c.get(f"/tasks/{full}/reminders"))
            matches = [r for r in rows if str(r.get("id", "")).startswith(reminder_id)]
            if len(matches) == 1:
                rem_full = str(matches[0]["id"])
            elif not matches:
                raise CLIError(f"no reminder matches '{reminder_id}' on this task.")
            else:
                raise CLIError(
                    f"ambiguous reminder prefix '{reminder_id}' "
                    f"({len(matches)} matches). Use more characters."
                )
        resp = c.delete(f"/tasks/{full}/reminders/{rem_full}")
        if resp.status_code not in (200, 204):
            get_json(resp)
    success(f"reminder {short_id(reminder_id)} removed.")


@attach_app.command("add")
def attach_add(
    task_id: str = typer.Argument(..., autocompletion=complete_task_id),
    paths: list[Path] = typer.Argument(
        ..., exists=True, dir_okay=False, readable=True, help="One or more files."
    ),
) -> None:
    """Upload one or more files as attachments on a task, printing a
    paste-ready markdown reference for each."""
    with client() as c:
        full = _resolve_task(c, task_id)
        uploaded = upload_attachments(c, collection="tasks", parent_id=full, paths=paths)
    if json_mode():
        emit_json(uploaded)
        return
    for att in uploaded:
        success(f"uploaded '{att['filename']}' to task {short_id(full)}")
        typer.echo(f"markdown: {att['markdown_ref']}")


@attach_app.command("list")
def attach_list(task_id: str = typer.Argument(..., autocompletion=complete_task_id)) -> None:
    """List attachments on a task."""
    with client() as c:
        full = _resolve_task(c, task_id)
        rows = get_json(c.get(f"/tasks/{full}/attachments"))
    if json_mode():
        emit_json(rows)
        return
    emit_table(
        None,
        ["id", "filename", "size", "mime"],
        [
            (
                short_id(r.get("id")),
                r.get("filename"),
                r.get("size_bytes"),
                r.get("mime_type"),
            )
            for r in rows
        ],
    )


@desc_app.command("append")
def desc_append(
    task_id: str = typer.Argument(..., autocompletion=complete_task_id),
    text: str | None = typer.Option(
        None, "--text", "-m", help="Text to append. Use '-' for stdin; omit to open $EDITOR."
    ),
    separator: str = typer.Option(
        "\n\n", "--separator", help="Inserted between the old body and the new text."
    ),
) -> None:
    """Append text to the END of a task's description without resending
    the body (task 5662a07f). Joined to the existing body by --separator."""
    text = _read_body_text(text)
    with client() as c:
        full = _resolve_task(c, task_id)
        current = get_json(c.get(f"/tasks/{full}"))
        resp = get_json(
            c.post(
                f"/tasks/{full}/description/append",
                json={
                    "text": text,
                    "separator": separator,
                    "expected_version": current["version"],
                },
            )
        )
    if json_mode():
        emit_json(resp)
        return
    success(
        f"appended {resp.get('appended_chars')} chars to task {short_id(full)} "
        f"description (v{resp.get('version')})"
    )


@desc_app.command("prepend")
def desc_prepend(
    task_id: str = typer.Argument(..., autocompletion=complete_task_id),
    text: str | None = typer.Option(
        None, "--text", "-m", help="Text to prepend. Use '-' for stdin; omit to open $EDITOR."
    ),
    separator: str = typer.Option(
        "\n\n", "--separator", help="Inserted between the new text and the old body."
    ),
) -> None:
    """Prepend text to the FRONT of a task's description without resending
    the body (task 5662a07f). Joined to the existing body by --separator."""
    text = _read_body_text(text)
    with client() as c:
        full = _resolve_task(c, task_id)
        current = get_json(c.get(f"/tasks/{full}"))
        resp = get_json(
            c.post(
                f"/tasks/{full}/description/prepend",
                json={
                    "text": text,
                    "separator": separator,
                    "expected_version": current["version"],
                },
            )
        )
    if json_mode():
        emit_json(resp)
        return
    success(
        f"prepended {resp.get('appended_chars')} chars to task {short_id(full)} "
        f"description (v{resp.get('version')})"
    )


# --- graph -----------------------------------------------------------


@app.command()
def graph(
    task_id: str | None = typer.Argument(
        None,
        autocompletion=complete_task_id,
        help="Focus on one task (predecessors/successors). Omit for the whole graph.",
    ),
    project_tag_id: str | None = typer.Option(
        None, "--project", help="Restrict the whole-graph view to one project."
    ),
) -> None:
    """Show task dependencies as an ASCII tree.

    With an argument: what the task waits for above it, what waits for it below.
    Without: the full graph as an adjacency listing (cheap rendering;
    use the SPA for a real diagram).
    """
    with client() as c:
        if task_id:
            full = _resolve_task(c, task_id)
            task = get_json(c.get(f"/tasks/{full}"))
            deps = get_json(c.get("/dependencies", params={"task_id": full}))
            _render_task_graph(task, deps, full)
        else:
            params: dict[str, str] = {}
            if project_tag_id:
                params["project_tag_id"] = project_tag_id
            g = get_json(c.get("/graph", params=params))
            _render_full_graph(g)


def _render_task_graph(task: dict[str, Any], deps: list[dict[str, Any]], focus_id: str) -> None:
    if json_mode():
        emit_json({"task": task, "dependencies": deps})
        return
    predecessors = [d for d in deps if str(d.get("successor_id")) == focus_id]
    successors = [d for d in deps if str(d.get("predecessor_id")) == focus_id]
    title = task.get("title", "?")
    state = task.get("state", "?")

    out().print("")

    def line(d: dict[str, Any], end: str) -> str:
        lag = d.get("lag_working_minutes") or 0
        return (
            f"{short_id(d[f'{end}_id'])}  {escape(_truncate(d[f'{end}_title'], 60))} "
            f"[dim]({d[f'{end}_state']})[/dim] {_WAITS_FOR[d['type']]}{f' +{lag}m' if lag else ''}"
            f"  [dim]{escape(_why(d))}[/dim]"
        )

    if predecessors:
        out().print("[bold]Waits for[/bold]")
        for d in predecessors:
            out().print(f"  ├── {line(d, 'predecessor')}")
        out().print("  │")
    out().print(f"  [bold]● {short_id(focus_id)}[/bold]  {title}  [dim]({state})[/dim]")
    if successors:
        out().print("  │")
        out().print("[bold]Waited for by[/bold]")
        for d in successors:
            out().print(f"  └── {line(d, 'successor')}")
    if not predecessors and not successors:
        info("[dim]waits for nothing, and nothing waits for it.[/dim]")


def _render_full_graph(graph_data: dict[str, Any]) -> None:
    if json_mode():
        emit_json(graph_data)
        return
    nodes = {str(n.get("id")): n for n in graph_data.get("nodes") or []}
    edges = graph_data.get("edges") or []
    if not nodes:
        info("[dim]no tasks in graph.[/dim]")
        return
    by_pred: dict[str, list[dict[str, Any]]] = {}
    has_pred: set[str] = set()
    for e in edges:
        by_pred.setdefault(str(e.get("predecessor")), []).append(e)
        has_pred.add(str(e.get("successor")))
    # Roots = nodes with no incoming edges; we render each subtree from
    # there. Anything left over (cycles or orphan) is appended.
    roots = sorted(n for n in nodes if n not in has_pred)
    rendered: set[str] = set()

    def _walk(node_id: str, prefix: str, is_last: bool) -> None:
        rendered.add(node_id)
        node = nodes.get(node_id) or {}
        connector = "└── " if is_last else "├── "
        flag = " [red](waits)[/red]" if node.get("blocked") else ""
        out().print(
            f"{prefix}{connector}{short_id(node_id)}  "
            f"{_truncate(node.get('title', ''), 60)}  [dim]({node.get('state', '?')})[/dim]{flag}"
        )
        children = by_pred.get(node_id) or []
        next_prefix = prefix + ("    " if is_last else "│   ")
        for i, e in enumerate(children):
            child = str(e.get("successor"))
            if child in rendered:
                out().print(f"{next_prefix}└── [dim]→ {short_id(child)} (cycle)[/dim]")
                continue
            _walk(child, next_prefix, i == len(children) - 1)

    for i, root in enumerate(roots):
        _walk(root, "", i == len(roots) - 1)
    leftover = [n for n in nodes if n not in rendered]
    if leftover:
        out().print("\n[bold]Cycles / unreachable[/bold]")
        for nid in sorted(leftover):
            node = nodes.get(nid) or {}
            out().print(
                f"  {short_id(nid)}  {_truncate(node.get('title', ''), 60)}  "
                f"[dim]({node.get('state', '?')})[/dim]"
            )


# --- internals -------------------------------------------------------

# How long a hold taken only to move the task lasts if it is not given back:
# the server's shortest lease (``task_lease_min_ttl_seconds``), which it
# raises a smaller figure to. The move follows the take at once.
_MOVE_HOLD_SECONDS = 60


def _transition(
    task_id: str,
    *,
    target_name: str,
    worker: str | None,
    duplicate_of: str | None = None,
    decision: str | None = None,
    report: dict[str, Any] | None = None,
    cost: dict[str, Any] | None = None,
    base: dict[str, str] | None = None,
) -> None:
    """Move a task as this shell's worker, taking it first if needed.

    The server refuses a move by an agent credential that does not hold
    the task, and the CLI's token is one. So the move is two calls: take
    the task for the worker, then move it naming that worker, which also
    gives the hold back (moving a task ends its lease). A hold this call
    took for a move the server then refused is given back too: the
    person asked for a move, not for the task to sit taken until its
    lease runs out. The server takes it back only with this worker's
    handoff written, which a move refused for want of one does not have, so
    a hold taken for the move alone is asked for the shortest time there is
    and ends by itself when it cannot be given back."""
    raw_worker = worker_cmd.current_worker(worker)
    if raw_worker is None:
        raise CLIError(
            "the CLI moves a task as a worker, and this shell has none.",
            hint='Run: eval "$(mycelium worker open)"   (or pass --worker)',
        )
    worker_id = worker_cmd.parse_worker(raw_worker)
    with client() as c:
        c.worker = worker_id
        full = _resolve_task(c, task_id)
        task = get_json(c.get(f"/tasks/{full}"))
        states = get_json(c.get(f"/tasks/{full}/states"))
        target = next((s for s in states if str(s.get("name")) == target_name), None)
        # Resolved before anything is taken, so a wrong id is refused with the
        # task still free.
        evidence: dict[str, str] = {}
        if duplicate_of is not None:
            evidence["duplicate_of"] = _resolve_task(c, duplicate_of)
        if decision is not None:
            evidence["decision_id"] = decision
        if target is None:
            available = ", ".join(str(s.get("name")) for s in states)
            raise CLIError(f"no reachable state '{target_name}'. Available: {available}")
        if str(target["id"]) == str(task["state_id"]):
            info(f"already in state '{target_name}'.")
            return
        # Whether this worker held the task before this command, so that a
        # refused move gives back only a hold the command itself took. The
        # list returns every unreleased lease, expired ones included, and an
        # expired lease is no hold.
        now = dt.datetime.now(dt.UTC)
        held_before = any(
            worker_cmd.same_worker(x.get("holder_worker_id"), worker_id)
            and dt.datetime.fromisoformat(str(x["expires_at"])) > now
            for x in get_json(c.get(f"/tasks/{full}/leases"))
        )
        # Always taken, never assumed from that list: the server decides
        # whether this worker holds the task, and taking it again is
        # idempotent for the same worker (it extends the hold). Taking a
        # task writes the lease, not the task row, so the version read
        # above is still the one to send.
        with worker_cmd.explain_worker_errors(worker_id):
            get_json(
                c.post(
                    f"/tasks/{full}/leases",
                    json={
                        "worker_id": worker_id,
                        # Nobody reads an answer to a hold taken to move the
                        # task, and composing the context would mark what the
                        # finished predecessors say as read.
                        "include_context": False,
                        **({} if held_before else {"ttl_seconds": _MOVE_HOLD_SECONDS}),
                        **(base or {}),
                    },
                )
            )
        try:
            get_json(
                c.post(
                    f"/tasks/{full}/state",
                    json={
                        "state_id": target["id"],
                        "expected_version": task["version"],
                        "worker_id": worker_id,
                        **evidence,
                        **({"report": report} if report is not None else {}),
                        **({"cost": cost} if cost is not None else {}),
                    },
                )
            )
        except BaseException:
            # Any failure, a lost reply included: the person asked for a
            # move, not for the task to sit taken until its lease runs out.
            if not held_before:
                with contextlib.suppress(Exception):
                    get_json(c.post(f"/tasks/{full}/leases/release", json={"worker_id": worker_id}))
            raise
    success(f"task {short_id(task_id)} → [bold]{target_name}[/bold]")


def _versioned_action(task_id: str, action: str) -> None:
    with client() as c:
        full = _resolve_task(c, task_id)
        current = get_json(c.get(f"/tasks/{full}"))
        get_json(
            c.post(
                f"/tasks/{full}/{action}",
                json={"expected_version": current["version"]},
            )
        )
    success(f"task {short_id(full)} {action}d")


#: How a wait reads, the same words the web uses. FF and SF hold no start.
_WAITS_FOR = {
    "FS": "to finish",
    "SS": "to start",
    "FF": "to finish, for the planned dates only",
    "SF": "to start, for the planned dates only",
}


def _why(wait: dict[str, Any]) -> str:
    """Why a wait is there, who set it and who put it back, or that nobody
    recorded the reason."""
    reason = wait.get("reason") or "not recorded"
    who = wait.get("set_by")
    by = ""
    if who:
        by = f" by an agent ({who})" if wait.get("set_by_agent") else f" by {who}"
    back = wait.get("put_back")
    again = ""
    if back:
        who = back.get("by") or "unknown"
        by_whom = f"an agent ({who})" if back.get("by_agent") else who
        again = f"; put back by {by_whom} on {str(back['at'])[:10]}"
    return f"why: {reason}  (set{by} on {str(wait.get('set_at') or '?')[:10]}{again})"


def _ended(gone: dict[str, Any]) -> str:
    """Who ended a wait and when."""
    who = gone.get("ended_by")
    by = ""
    if who:
        by = f" by an agent ({who})" if gone.get("ended_by_agent") else f" by {who}"
    return f"ended{by} on {str(gone['ended_at'])[:10]}"


def _find_wait(c: Any, task_id: str, other_id: str) -> dict[str, Any]:
    """The wait of ``task_id`` for ``other_id``."""
    rows = get_json(c.get("/dependencies", params={"task_id": task_id}))
    found = [
        w
        for w in rows
        if str(w["successor_id"]) == task_id and str(w["predecessor_id"]) == other_id
    ]
    if not found:
        raise CLIError(f"task {short_id(task_id)} does not wait for {short_id(other_id)}.")
    # Two of different types hold it in two ways: the one that holds now first.
    found.sort(key=lambda w: not w["holding"])
    return dict(found[0])


@app.command("wait")
def wait(
    task_id: str = typer.Argument(
        ..., autocompletion=complete_task_id, help="The task that has to wait."
    ),
    other: str = typer.Argument(
        ..., autocompletion=complete_task_id, help="The task it waits for."
    ),
    why: str = typer.Option(
        ..., "--why", help="Why it has to wait: whoever meets the wait decides from it."
    ),
    until: str = typer.Option("finish", "--until", help="finish | start: what it waits for."),
) -> None:
    """Make a task wait for another one."""
    kinds = {"finish": "FS", "start": "SS"}
    if until not in kinds:
        raise CLIError(f"unknown --until '{until}'. Valid: {', '.join(kinds)}.")
    with client() as c:
        made = get_json(
            c.post(
                "/dependencies",
                json={
                    "predecessor_id": _resolve_task(c, other),
                    "successor_id": _resolve_task(c, task_id),
                    "type": kinds[until],
                    "reason": why,
                },
            )
        )
    if json_mode():
        emit_json(made)
        return
    success(
        escape(f"'{made['successor_title']}' waits for '{made['predecessor_title']}' ")
        + f"{_WAITS_FOR[made['type']]}"
    )


@app.command("unwait")
def unwait(
    task_id: str = typer.Argument(..., autocompletion=complete_task_id, help="The waiting task."),
    other: str = typer.Argument(
        ..., autocompletion=complete_task_id, help="The task it waits for."
    ),
    yes: bool = typer.Option(False, "--yes", "-y", help="Do not ask for confirmation."),
) -> None:
    """Stop a task waiting for another one. Says both tasks and what happens
    before it does it; ``rewait`` puts the wait back."""
    with client() as c:
        found = _find_wait(c, _resolve_task(c, task_id), _resolve_task(c, other))
        title = found["successor_title"]
        if not found["holding"]:
            then = f"Nothing changes now: this is not keeping '{title}' from starting."
        elif found["other_holds"]:
            then = f"'{title}' will still wait for {found['other_holds']} more."
        else:
            then = f"'{title}' will be able to start immediately."
        if not yes:
            typer.echo(
                f"'{title}' waits for '{found['predecessor_title']}' {_WAITS_FOR[found['type']]}\n"
                f"{_why(found)}\n{then}",
                err=True,
            )
            typer.confirm("Stop waiting?", abort=True, err=True)
        resp = c.delete(f"/dependencies/{found['id']}")
        if resp.status_code not in (200, 204):
            get_json(resp)
    if json_mode():
        emit_json({"dependency_id": found["id"], "removed": True})
        return
    success(
        escape(f"'{title}' no longer waits for '{found['predecessor_title']}'. ")
        + f"Undo: mycelium task rewait {found['id']}"
    )


@app.command("rewait")
def rewait(
    dependency_id: str = typer.Argument(..., help="The id ``unwait`` printed."),
) -> None:
    """Put back a wait that was removed, as it was, its reason included."""
    with client() as c:
        back = get_json(c.post("/dependencies/restore", json={"dependency_id": dependency_id}))
    if json_mode():
        emit_json(back)
        return
    success(
        escape(f"'{back['successor_title']}' waits again for '{back['predecessor_title']}' ")
        + f"{_WAITS_FOR[back['type']]}"
    )


#: What the state column says of a task the queue hands to no agent.
_WHY_NOT_TAKEN = {
    _NotTakeable.held.value: "held",
    _NotTakeable.waiting_for_person.value: "waits for a person",
    _NotTakeable.decided_against.value: "decided against",
    _NotTakeable.waiting_for_task.value: "waits",
    _NotTakeable.contract_missing.value: "no contract",
}


def _state_cell(task: dict[str, Any]) -> str:
    why = [_WHY_NOT_TAKEN.get(reason, reason) for reason in task.get("not_takeable") or []]
    return f"{task.get('state')} ({', '.join(why)})" if why else str(task.get("state"))


def _render_tasks(rows: list[dict[str, Any]]) -> None:
    if json_mode():
        emit_json(rows)
        return
    if not rows:
        info("[dim]no tasks.[/dim]")
        return
    emit_table(
        None,
        ["id", "title", "state", "due", "pri", "tags"],
        [
            (
                short_id(t.get("id")),
                _truncate(t.get("title", ""), 60),
                _state_cell(t),
                t.get("due_date") or "",
                t.get("priority"),
                ",".join(tg.get("name", "") for tg in t.get("tags") or []),
            )
            for t in rows
        ],
    )


def _read_body_text(text: str | None) -> str:
    """Resolve a ``--text`` option to a non-empty string: ``-`` reads
    stdin, ``None`` opens $EDITOR, anything else is taken literally.
    Raises ``CLIError`` on empty input."""
    if text == "-":
        import sys as _sys

        text = _sys.stdin.read()
    elif text is None:
        text = edit_in_editor("")
    if not text:
        raise CLIError("empty text, aborting.")
    return text


def _parse_due(spec: str | None) -> dt.date | None:
    if not spec:
        return None
    today = dt.date.today()
    if spec == "today":
        return today
    if spec == "tomorrow":
        return today + dt.timedelta(days=1)
    try:
        return dt.date.fromisoformat(spec)
    except ValueError as exc:
        raise CLIError(f"invalid --due '{spec}'. Use YYYY-MM-DD, 'today', or 'tomorrow'.") from exc


def _truncate(s: str, n: int) -> str:
    return s if len(s) <= n else s[: n - 1] + "…"


# ----- a task returned to a person as a decision (docs/adr/0104) ----------


def _spent(spent: dict[str, Any], key: str) -> str:
    """What was spent, said as what is known of it: an agent that declared no
    cost did not spend zero, and one that holds the task has not said yet."""
    amount, missing = spent[key], spent.get(f"{key}_undeclared")
    if missing is None:
        # Seconds, which the server measures.
        return str(amount)
    why = []
    if missing:
        why.append(f"possessions with no declared cost: {missing} of {spent['possessions']}")
    if spent["held"]:
        why.append("an agent holds the task and declares its cost when it ends")
    if not why:
        return str(amount)
    if amount is not None:
        said = f"at least {amount}"
    else:
        said = "unknown" if missing else "not declared yet"
    return f"{said} ({'; '.join(why)})"


def _against_the_budget(st: dict[str, Any], key: str) -> str:
    checks = st.get("budget_check")
    if checks is not None:
        return f"{_spent(st['spent'], key)} of {st['budget'][key]}: {checks[key]}"
    # The command is installed apart from the server. One older than it sums
    # what was declared, and does not say whether anything was not.
    said = f"{st['spent'][key]}{'' if key == 'seconds' else ' declared'}"
    unsaid = "not known (this server is older than the command and does not say)"
    return f"{said} of {st['budget'][key]}: {unsaid}"


@app.command()
def escalation(task_id: str = typer.Argument(..., autocompletion=complete_task_id)) -> None:
    """Whether the task waits for a person's decision, and why: its
    escalations with the question each asks and its answer, the send-backs counted
    against the workflow's threshold, and the budget against what it spent."""
    with client() as c:
        full = _resolve_task(c, task_id)
        st = get_json(c.get("/tasks/escalations", params={"task_id": full}))
    if json_mode():
        emit_json(st)
        return
    out().print(
        f"{'waiting for a person' if st['waiting'] else 'not waiting'}; "
        f"send-backs {st['failures']} of {st['threshold']}"
    )
    if st.get("round_is_a_persons"):
        out().print("  in a round only a person may close")
    for key in ("tokens", "credits", "seconds"):
        if st["budget"].get(key) is not None:
            out().print(f"  {key}: {_against_the_budget(st, key)}")
    for e in st["escalations"]:
        q = e["question"]
        state = f"answered: {q['answer']}" if q.get("answer") else q["status"]
        out().print(f"{e['raised_at'][:16]}  {e['reason']:<7} {state}")
        out().print(f"    {q['question']}")
        for o in q["options"]:
            mark = " (recommended)" if o["label"] == q["recommended"] else ""
            out().print(f"    - {o['label']}{mark}: {o['consequence']}")
        if q["status"] == "open":
            out().print(f"    {q['url']}")


@app.command()
def waiting(
    limit: int = typer.Option(100, "--limit", min=1, max=500, help="At most this many."),
    cursor: str | None = typer.Option(
        None, "--cursor", help="The next page: the cursor the previous one printed."
    ),
) -> None:
    """Every task waiting for a person, oldest first: an escalation open on
    it, or a round only a person may close (in any state but one that
    closes the work)."""
    params: dict[str, Any] = {"limit": limit}
    if cursor is not None:
        params["cursor"] = cursor
    with client() as c:
        got = get_json(c.get("/tasks/waiting-for-person", params=params))
    if json_mode():
        emit_json(got)
        return
    if not got["tasks"]:
        info("nothing waits for a person.")
        return
    for t in got["tasks"]:
        why = list(t["reasons"])
        if t["round_is_a_persons"]:
            why.append("round is a person's to close")
        archived = " (archived)" if t["is_archived"] else ""
        out().print(f"{short_id(t['task_id'])}  {_truncate(t['title'], 60)}{archived}")
        out().print(f"    {', '.join(why)}")
    info(f"{len(got['tasks'])} of {got['total']} waiting.")
    if got.get("next_cursor"):
        info(f"more: mycelium task waiting --cursor {got['next_cursor']}")


def _all_pages(c: Any, path: str, params: dict[str, Any]) -> list[dict[str, Any]]:
    """Every row of a keyset-paged read, following next_cursor to the end:
    a reading is a window (since, until), and the window bounds it."""
    rows: list[dict[str, Any]] = []
    cursor: str | None = None
    seen: set[str] = set()
    while True:
        got = get_json(c.get(path, params={**params, **({"cursor": cursor} if cursor else {})}))
        rows.extend(got["items"])
        cursor = got.get("next_cursor")
        if not cursor:
            return rows
        # A cursor given twice is a server that pages in a circle: stop, do
        # not loop and do not return a list with rows counted twice.
        if cursor in seen:
            raise CLIError(f"{path} gave the same page cursor twice; the reading is incomplete.")
        seen.add(cursor)


def _window(since: str | None, until: str | None) -> dict[str, str]:
    return {k: v for k, v in (("since", since), ("until", until)) if v is not None}


_SINCE_OPT = typer.Option(None, "--since", help="From this instant on (ISO-8601 with offset).")
_UNTIL_OPT = typer.Option(None, "--until", help="Before this instant (ISO-8601 with offset).")


class _MoveKind(enum.StrEnum):
    move = "move"
    take = "take"
    handoff = "handoff"


@app.command()
def moves(
    task_id: str | None = typer.Argument(None, autocompletion=complete_task_id),
    since: str | None = _SINCE_OPT,
    until: str | None = _UNTIL_OPT,
    from_state: str | None = typer.Option(None, "--from-state", help="Only moves out of it (id)."),
    into_state: str | None = typer.Option(None, "--into-state", help="Only moves into it (id)."),
    kind: _MoveKind | None = typer.Option(None, "--kind", help="move, take or handoff."),
) -> None:
    """Who moved which task from where to where, and when, oldest first:
    every change of state, possession taken and handoff into a checking
    station. With no task, the whole workspace in the window."""
    params: dict[str, Any] = _window(since, until)
    if from_state is not None:
        params["from_state_id"] = from_state
    if into_state is not None:
        params["into_state_id"] = into_state
    if kind is not None:
        params["kind"] = kind.value
    with client() as c:
        if task_id is not None:
            params["task_id"] = _resolve_task(c, task_id)
        rows = _all_pages(c, "/tasks/moves", params)
    if json_mode():
        emit_json(rows)
        return
    if not rows:
        info("no moves in this window.")
        return
    for r in rows:
        who = r["mover_class"] + (f" {short_id(r['worker_id'])}" if r.get("worker_id") else "")
        out().print(
            f"{r['moved_at'][:16]}  {short_id(r['task_id'])}  {r['kind']:<7} "
            f"{r.get('from_state') or '-'} → {r.get('into_state') or '-'}  {who}"
        )


@app.command("check-log")
def check_log(since: str | None = _SINCE_OPT, until: str | None = _UNTIL_OPT) -> None:
    """The checks of the whole workspace recorded in the window, oldest first:
    the same rows `task checks` gives for one task."""
    with client() as c:
        rows = _all_pages(c, "/tasks/check-log", _window(since, until))
    if json_mode():
        emit_json(rows)
        return
    if not rows:
        info("no checks in this window.")
        return
    for r in rows:
        who = r.get("model") or r["checker_class"]
        out().print(
            f"{r['recorded_at'][:16]}  {short_id(r['task_id'])}  round {r['work_round']}  "
            f"{r['outcome']:<10}  {who}"
        )


@app.command()
def leases(
    task_id: str | None = typer.Argument(None, autocompletion=complete_task_id),
    history: bool = typer.Option(False, "--history", help="Released possessions too."),
    since: str | None = typer.Option(
        None, "--since", help="Possessions taken from this instant on (ISO-8601 with offset)."
    ),
) -> None:
    """Who holds which task and until when; with --history, who held it.
    With no task, the whole workspace, newest first."""
    params: dict[str, Any] = {"include_released": str(history).lower()}
    if since is not None:
        params["since"] = since
    rows: list[dict[str, Any]] = []
    with client() as c:
        if task_id is not None:
            full = _resolve_task(c, task_id)
            rows = get_json(c.get(f"/tasks/{full}/leases", params=params))
        else:
            params["limit"] = 500
            while True:
                page = get_json(c.get("/tasks/leases", params=params))
                rows.extend(page)
                if len(page) < params["limit"]:
                    break
                params["after_acquired_at"] = page[-1]["acquired_at"]
                params["after_id"] = page[-1]["id"]
    if json_mode():
        emit_json(rows)
        return
    if not rows:
        info("no possessions.")
        return
    for x in rows:
        until = x.get("released_at") or x["expires_at"]
        mark = "released" if x.get("released_at") else "until"
        # A lease lives as long as its worker (migration 0098): a worker alive
        # and no longer writing on the task is said, not hidden.
        idle = f"  idle since {x['idle_since'][:16]}" if x.get("idle_since") else ""
        out().print(
            f"{x['acquired_at'][:16]}  {short_id(x['task_id'])}  "
            f"{x['holder_label']}  {mark} {until[:16]}{idle}"
        )


@app.command()
def decide(
    kind: str = typer.Argument(..., help="wontfix: the tasks are not to be done."),
    task_ids: list[str] = typer.Argument(..., autocompletion=complete_task_id),
    message: str = typer.Option(..., "-m", "--message", help="Why: the reason recorded."),
    close_into: str | None = typer.Option(
        None,
        "--close-into",
        help="Also close every task into this state (wontfix) citing the decision, in the "
        "same act: if any close is refused, nothing is recorded.",
    ),
) -> None:
    """Record your decision about these tasks, with the reason: wontfix, they
    are not to be done. An agent checking one of them may then close it as
    wontfix, citing the decision; ``--close-into`` closes them yourself in the
    same act. A person's act: from an unlocked terminal (mycelium auth
    unlock), not with an agent token."""
    with client() as c:
        full = [_resolve_task(c, t) for t in task_ids]
        if close_into is None:
            got = get_json(
                c.post("/tasks/decisions", json={"kind": kind, "task_ids": full, "reason": message})
            )
            decision = got
        else:
            closes = []
            for tid in full:
                task = get_json(c.get(f"/tasks/{tid}"))
                states = get_json(c.get(f"/tasks/{tid}/states"))
                target = next((s for s in states if str(s.get("name")) == close_into), None)
                if target is None:
                    available = ", ".join(str(s.get("name")) for s in states)
                    raise CLIError(
                        f"{short_id(tid)}: no reachable state '{close_into}'. "
                        f"Available: {available}"
                    )
                closes.append(
                    {"task_id": tid, "expected_version": task["version"], "state_id": target["id"]}
                )
            got = get_json(
                c.post(
                    "/tasks/decisions/close",
                    json={"kind": kind, "closes": closes, "reason": message},
                )
            )
            decision = got["decision"]
    if json_mode():
        emit_json(got)
        return
    closed = f", closed into '{close_into}'" if close_into is not None else ""
    success(f"decision {decision['id']} ({kind}) on {len(full)} task(s){closed}.")


@app.command()
def decisions(task_id: str = typer.Argument(..., autocompletion=complete_task_id)) -> None:
    """The decisions a person recorded about the task, newest first: the id
    an agent cites (``--decision``) to close it as wontfix."""
    with client() as c:
        full = _resolve_task(c, task_id)
        got = get_json(c.get("/tasks/decisions", params={"task_id": full}))
    if json_mode():
        emit_json(got)
        return
    if not got["decisions"]:
        info("no decision recorded about this task.")
        return
    for d in got["decisions"]:
        ended = f"  revoked {d['revoked_at'][:16]}" if d.get("revoked_at") else ""
        ended = ended or ("" if d["stands"] else "  no longer in force")
        out().print(f"{d['created_at'][:16]}  {d['kind']:<8} {d['id']}{ended}")
        out().print(f"    {d['reason']}")


@app.command("revoke-decision")
def revoke_decision(decision_id: str = typer.Argument(..., help="The decision's id.")) -> None:
    """Withdraw a decision: from now on no agent closes a task citing it.
    Once, and not undone. A person's act: from an unlocked terminal
    (mycelium auth unlock), not with an agent token."""
    with client() as c:
        got = get_json(c.post("/tasks/decisions/revoke", json={"decision_id": decision_id}))
    if json_mode():
        emit_json(got)
        return
    success(f"decision {got['id']} revoked.")


@app.command()
def escalate(
    task_id: str = typer.Argument(..., autocompletion=complete_task_id),
    reason: str = typer.Argument(..., help="scope (cut, split or drop it) or spec."),
    context: str | None = _CONTEXT_OPTION,
    question: str | None = _QUESTION_OPTION,
    option: list[str] | None = _ASK_OPTION,
    recommend: str | None = _RECOMMEND_OPTION,
    why: str | None = _WHY_OPTION,
    no_other: bool = _NO_OTHER_OPTION,
    worker: str | None = _WORKER_OPTION,
) -> None:
    """Send a task back to a person as a decision, with the question they
    decide, instead of cutting, splitting or dropping it yourself, or when
    its acceptance is ambiguous. Your hold on it ends; no agent takes it
    until the person answers."""
    raw_worker = worker_cmd.current_worker(worker)
    worker_id = worker_cmd.parse_worker(raw_worker) if raw_worker is not None else None
    request = _request(context, question, option, recommend, why, no_other)
    if request is None:
        raise CLIError(
            "Escalating takes the question for the person: --context, --question, at least "
            "one --option, --recommend and --why."
        )
    with client() as c:
        if worker_id is not None:
            c.worker = worker_id
        full = _resolve_task(c, task_id)
        body: dict[str, Any] = {"task_id": full, "reason": reason, "request": request}
        if worker_id is not None:
            body["worker_id"] = worker_id
        get_json(c.post("/tasks/escalate", json=body))
    success(f"{short_id(full)} waits for a person's decision.")


@app.command()
def budget(
    task_id: str = typer.Argument(..., autocompletion=complete_task_id),
    tokens: int | None = typer.Option(None, "--tokens", min=0, help="Model tokens."),
    credits: float | None = typer.Option(None, "--credits", min=0.0, help="Credits."),
    seconds: int | None = typer.Option(None, "--seconds", min=0, help="Seconds held."),
) -> None:
    """Set what the task may cost before it comes back to a person; every
    limit not given is cleared. A person's act, from an unlocked terminal."""
    with client() as c:
        full = _resolve_task(c, task_id)
        got = get_json(
            c.post(
                "/tasks/budget",
                json={"task_id": full, "tokens": tokens, "credits": credits, "seconds": seconds},
            )
        )
    if json_mode():
        emit_json(got)
        return
    success(f"{short_id(full)} budget: {got}")
