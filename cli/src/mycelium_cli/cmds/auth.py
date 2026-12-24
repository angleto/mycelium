"""``mycelium auth`` — login (mint PAT), logout, unlock, lock, whoami, status."""

from __future__ import annotations

import datetime as dt
import socket
from typing import Any

import typer
from rich.text import Text

from mycelium_cli import terminal
from mycelium_cli.cmds._common import client, get_json, login_jwt, login_session
from mycelium_cli.cmds.mfa import app as mfa_app
from mycelium_cli.config import Profile, load_config, save_config
from mycelium_cli.credentials import (
    Credential,
    credentials_path,
    delete_credential,
    load_credential,
    save_credential,
)
from mycelium_cli.http import (
    CLIError,
    address,
    anon_client,
    authed_client,
    jwt_client,
    raise_for_response,
    read_object,
    refuses_credential,
)
from mycelium_cli.ui import emit_json, fail, info, json_mode, out, plain, success, warn

app = typer.Typer(no_args_is_help=True, help="Authenticate this machine to a Mycelium workspace.")
app.add_typer(mfa_app, name="mfa")


@app.command()
def login(
    base_url: str = typer.Option(
        "https://mycelium.xeno.garden/api",
        "--base-url",
        "-u",
        help="Mycelium API base URL (override for local dev / staging).",
    ),
    email: str | None = typer.Option(None, "--email", "-e", help="Account email."),
    password: str | None = typer.Option(
        None,
        "--password",
        "-p",
        help="Account password (omit for an interactive prompt).",
    ),
    workspace: str | None = typer.Option(
        None,
        "--workspace",
        "-w",
        help="Workspace ID or name to bind this profile to (defaults to the only/first one).",
    ),
    token_name: str | None = typer.Option(
        None,
        "--token-name",
        help="Name for the new agent token (defaults to mycelium-cli@<hostname>).",
    ),
    ttl_days: int = typer.Option(
        365,
        "--ttl-days",
        min=0,
        help="Token lifetime in days (0 = never expires).",
    ),
    profile: str = typer.Option("default", "--profile", help="CLI profile to write to."),
) -> None:
    """Interactive login. Trades email/password (+ TOTP if enabled) for a
    long-lived agent token (PAT) stored at ``~/.config/flow/credentials.toml``.
    Subsequent commands use that PAT.
    """
    email = email or typer.prompt("Email")
    password = password or typer.prompt("Password", hide_input=True)
    jwt = login_jwt(base_url, email=email, password=password)

    # Resolve identity and the workspace this PAT will be bound to.
    with jwt_client(base_url, jwt) as c:
        me = _get_json(c.get("/auth/me"))
        workspaces = _get_json(c.get("/workspaces"))

    if not isinstance(workspaces, list) or not workspaces:
        raise CLIError("No workspaces available for this account.")
    selected = _pick_workspace(workspaces, workspace)
    info(
        Text.assemble(
            "Binding profile '",
            plain(profile, "bold"),
            "' to workspace ",
            plain(selected["name"], "cyan"),
            plain(f" ({selected['id']})."),
        )
    )

    # Mint the agent token. Requires owner; we send X-Workspace-Role=owner
    # so the request runs at the owner tier when the user is owner. A
    # non-owner caller will get a clean ForbiddenError from the API.
    with jwt_client(base_url, jwt) as c:
        c.headers["X-Workspace-Id"] = str(selected["id"])
        c.headers["X-Workspace-Role"] = "owner"
        body: dict[str, Any] = {
            "name": token_name or f"mycelium-cli@{socket.gethostname()}",
            "scope": "cli",
        }
        if ttl_days > 0:
            body["ttl_days"] = ttl_days
        minted = _get_json(c.post("/agent-tokens", json=body))

    raw_token = minted.get("raw")
    if not isinstance(raw_token, str) or not raw_token:
        raise CLIError("Server did not return a raw token; refusing to save.")
    expires_at = _parse_dt(minted.get("expires_at"))

    cfg = load_config()
    cfg.current_profile = profile
    cfg.profiles[profile] = Profile(
        base_url=base_url,
        workspace_id=str(selected["id"]),
        workspace_name=str(selected["name"]),
    )
    save_config(cfg)
    save_credential(
        profile,
        Credential(
            token=raw_token,
            token_id=str(minted.get("id") or ""),
            user_id=str(me.get("user_id") or ""),
            email=str(me.get("email") or email),
            workspace_id=str(selected["id"]),
            expires_at=expires_at,
        ),
    )

    success(Text.assemble("Logged in as ", plain(me.get("email", email), "bold"), "."))
    info(plain(f"Profile '{profile}' written to {credentials_path()} (mode 0600)."))


@app.command()
def logout(
    profile: str = typer.Option("default", "--profile", help="CLI profile to clear."),
    revoke_remote: bool = typer.Option(
        True,
        "--revoke/--keep-remote",
        help="Also revoke the token server-side (recommended).",
    ),
) -> None:
    """Forget the saved PAT for this profile (and revoke it server-side)."""
    cred = load_credential(profile)
    if cred is None:
        warn(f"No credential stored for profile '{profile}'. Nothing to do.")
        raise typer.Exit(0)
    cfg = load_config()
    base_url = cfg.profiles.get(profile, Profile()).base_url
    if revoke_remote and cred.token_id:
        try:
            with authed_client(base_url, cred, role="owner") as c:
                resp = c.delete(f"/agent-tokens/{cred.token_id}")
                raise_for_response(resp)
        except CLIError as exc:
            warn(f"Server-side revoke failed ({exc}); removing local credential anyway.")
    delete_credential(profile)
    success(plain(f"Profile '{profile}' logged out."))


@app.command()
def unlock(profile: str = typer.Option("default", "--profile")) -> None:
    """Act as yourself in this shell, not with the agent token.

    Asks for your password (and TOTP). The commands you type in this shell
    then act as you until the server ends the session, 12 hours from now, or
    until ``mycelium auth lock``. A program started from this shell, an
    agent, a hook, another pane, keeps acting with the agent token."""
    if terminal.shell() is None:
        fail(
            "unlock needs a terminal: there is none here.",
            hint="Type it in the shell you will work in.",
        )
        raise typer.Exit(1)
    cfg = load_config()
    prof = cfg.profiles.get(profile, Profile())
    cred = load_credential(profile)
    if cred is None:
        fail(f"profile '{profile}' is not logged in.", hint="Run: mycelium auth login")
        raise typer.Exit(1)
    email = cred.email or typer.prompt("Email", err=True)
    password = typer.prompt(f"Password for {email}", hide_input=True, err=True)
    body = login_session(prof.base_url, email=email, password=password, terminal=True)
    ends_at = _parse_dt(body.get("ends_at"))
    if ends_at is None:
        raise CLIError("The server did not bound the session; refusing to keep it.")
    terminal.save(
        profile,
        terminal.Unlocked(
            token=str(body["token"]),
            refresh_token=str(body["refresh_token"]),
            deadline=ends_at.isoformat(),
            base_url=prof.base_url,
            workspace_id=cred.workspace_id,
            email=email,
        ),
    )
    success(plain(f"This shell acts as {email} until {ends_at.astimezone():%H:%M}."))


@app.command()
def lock(profile: str = typer.Option("default", "--profile")) -> None:
    """End this shell's session: its commands act with the agent token again."""
    found = terminal.current(profile)
    if found is None:
        info("This shell is not unlocked.")
        return
    path, u = found
    try:
        with jwt_client(u.base_url, u.token) as c:
            raise_for_response(c.post("/auth/logout", json={"refresh_token": u.refresh_token}))
    except CLIError as exc:
        warn(f"The server did not confirm the end ({exc}); forgetting the session anyway.")
    terminal.remove(path)
    success("This shell acts with the agent token again.")


@app.command()
def whoami(
    profile: str = typer.Option("default", "--profile"),
    project: str | None = typer.Option(
        None, "--project", help="Print a session's start context on this project (name or id)."
    ),
    role: str = typer.Option(
        "implement", "--role", help="With --project: implement or verify.", show_default=True
    ),
) -> None:
    """Print the identity behind the saved PAT (round-trips ``/auth/me`` is
    not applicable to agent tokens; we report the locally cached identity).
    With --project, what a session on it is told at its start instead.
    """
    if project is not None:
        with client() as c:
            start = get_json(
                c.get("/sessions/start-context", params={"project": project, "role": role})
            )
        if json_mode():
            emit_json(start)
        else:
            typer.echo(start["text"])
        return
    cred = load_credential(profile)
    if cred is None:
        fail(f"No credential stored for profile '{profile}'.", hint="Run: mycelium auth login")
        raise typer.Exit(1)
    if json_mode():
        emit_json(
            {
                "profile": profile,
                "email": cred.email,
                "user_id": cred.user_id,
                "workspace_id": cred.workspace_id,
                "token_id": cred.token_id,
                "expires_at": cred.expires_at,
            }
        )
        return
    out().print(
        f"[bold]{cred.email or '<unknown>'}[/bold] "
        f"(workspace [cyan]{cred.workspace_id or '<unset>'}[/cyan])"
    )


@app.command()
def status(profile: str = typer.Option("default", "--profile")) -> None:
    """Show whether the API answers and accepts this machine's credential.

    `mycelium doctor` checks the rest: hooks, relay, versions."""
    cfg = load_config()
    cred = load_credential(profile)
    prof = cfg.profiles.get(profile, Profile())
    if cred is None:
        fail(f"profile '{profile}' is not logged in.", hint="Run: mycelium auth login")
        raise typer.Exit(1)
    base_url: str | None = None
    buildinfo: dict[str, Any] = {}
    reachable = False
    #: None while the server has not said: it did not answer, or it errs.
    accepted: bool | None = None
    error: CLIError | None = None
    try:
        base_url = address(prof.base_url)
        with anon_client(prof.base_url) as c:
            buildinfo = read_object(c, "/buildinfo")
        reachable = True
        # /buildinfo is public, so it says nothing of the credential.
        with authed_client(prof.base_url, cred) as c:
            read_object(c, "/agent/self")
        accepted = True
    except CLIError as exc:
        error = exc
        if reachable and refuses_credential(exc):
            accepted = False
    unlocked = terminal.current(profile)
    ends_at = unlocked[1].ends_at if unlocked else None
    payload = {
        "profile": profile,
        "base_url": base_url,
        "workspace_id": prof.workspace_id,
        "workspace_name": prof.workspace_name,
        "email": cred.email,
        "acting_as": "person" if ends_at else "agent",
        "person_until": ends_at,
        "reachable": reachable,
        "credential_accepted": accepted,
        "credential_error": str(error) if error and reachable else None,
        "server": buildinfo if reachable else {"error": str(error)},
    }
    if json_mode():
        emit_json(payload)
        if error is not None:
            raise typer.Exit(1)
        return
    acting = (
        f"you, in this shell, until {ends_at.astimezone():%H:%M}"
        if ends_at
        else "the agent token (mycelium auth unlock to act as you here)"
    )
    info(
        Text.assemble(
            "profile: ",
            plain(profile, "bold"),
            plain(
                f"\nbase_url: {base_url or 'not an address'}\n"
                f"workspace: {prof.workspace_name} ({prof.workspace_id})\n"
                f"email: {cred.email}\n"
                f"acting as: {acting}\n"
            ),
            "reachable: ",
            ("yes", "green") if reachable else ("no", "red"),
        )
    )
    if error is None:
        return
    if accepted is False:
        fail(f"the credential is not accepted: {error}", hint="Run: mycelium auth login")
    elif reachable:
        fail(f"the credential could not be checked: {error}", hint=error.hint)
    else:
        fail(str(error), hint=error.hint)
    raise typer.Exit(1)


def _pick_workspace(workspaces: list[dict[str, Any]], hint: str | None) -> dict[str, Any]:
    if hint:
        for w in workspaces:
            if str(w.get("id")) == hint or str(w.get("name")) == hint:
                return w
        raise CLIError(
            f"No workspace matches '{hint}'. "
            f"Available: {', '.join(str(w.get('name')) for w in workspaces)}"
        )
    if len(workspaces) == 1:
        return workspaces[0]
    # Multiple workspaces and no hint: ask, never auto-pick (would
    # silently bind the PAT to the wrong tenant on a multi-org account).
    typer.echo("Multiple workspaces found:")
    for i, w in enumerate(workspaces):
        typer.echo(f"  [{i}] {w.get('name')}  ({w.get('id')})  role={w.get('role')}")
    idx = int(typer.prompt("Pick one by index", default="0"))
    return workspaces[idx]


def _get_json(resp: Any) -> Any:
    raise_for_response(resp)
    return resp.json()


def _parse_dt(v: Any) -> dt.datetime | None:
    if isinstance(v, str) and v:
        try:
            return dt.datetime.fromisoformat(v.replace("Z", "+00:00"))
        except ValueError:
            return None
    return None
