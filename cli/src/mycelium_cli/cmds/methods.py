"""``mycelium methods`` commands: ask for tags, inspect status, sync, compare."""

from __future__ import annotations

from typing import Annotated

import typer

from mycelium_cli import methods_ledger, methods_store
from mycelium_cli.config import load_config
from mycelium_cli.ui import emit_json, json_mode, out

app = typer.Typer(
    help="Manage the local approved methods cache, delivery status, and tag requests.",
    no_args_is_help=True,
)


def _split_names(values: list[str] | None) -> list[str]:
    names: list[str] = []
    for value in values or []:
        for part in value.split(","):
            item = part.strip()
            if item and item not in names:
                names.append(item)
    return names


@app.command("ask")
def ask(
    registers: Annotated[
        list[str] | None,
        typer.Option("--registers", help="Comma-separated register names to load."),
    ] = None,
    facets: Annotated[
        list[str] | None,
        typer.Option("--facets", help="Comma-separated facet names to load."),
    ] = None,
    stacks: Annotated[
        list[str] | None,
        typer.Option("--stacks", help="Comma-separated stack names to load."),
    ] = None,
) -> None:
    """Request methods for named registers, facets, or stacks (detected by the hook)."""
    payload = {
        "registers": _split_names(registers),
        "facets": _split_names(facets),
        "stacks": _split_names(stacks),
    }
    if json_mode():
        emit_json(payload)
        return
    parts = [f"{k}={','.join(v)}" for k, v in payload.items() if v]
    out().print("Requested: " + (" ".join(parts) if parts else "nothing"))


@app.command("status")
def status() -> None:
    """Show cached methods release status, credential expiry, and health faults."""
    active = methods_store.read_active()
    cred = methods_store.read_credential()
    health = methods_store.read_health()
    expiry_warning = methods_store.credential_expiry_warning(cred)
    unverified_msg = methods_store.unverified_notice(active)
    data = {
        "active": active.as_dict(),
        "allows_prose": active.allows_prose,
        "allows_scripts": active.allows_scripts,
        "offline_policy": methods_store.OFFLINE_POLICY,
        "credential_configured": cred is not None,
        "credential_expiry_warning": expiry_warning,
        "unverified_notice": unverified_msg,
        "health": health,
    }
    if json_mode():
        emit_json(data)
        return
    out().print(f"Status: {active.status}  Release: {active.release_sha256 or 'none'}")
    if active.version:
        out().print(f"Version: {active.version}")
    out().print(f"Prose delivery: {'allowed' if active.allows_prose else 'off'}")
    out().print("Release scripts: disabled (pure-data releases)")
    if expiry_warning:
        out().print(f"Warning: {expiry_warning}")
    if unverified_msg:
        out().print(f"Warning: {unverified_msg}")
    faults = health.get("faults") or {}
    for kind, info in sorted(faults.items()):
        detail = info.get("detail") if isinstance(info, dict) else str(info)
        out().print(f"Fault [{kind}]: {detail}")


@app.command("sync")
def sync() -> None:
    """Check the hub for the active approved methods release and update cache."""
    result = methods_store.sync_from_hub()
    data = {
        "outcome": result.outcome.value,
        "release_sha256": result.release_sha256,
        "detail": result.detail,
    }
    if json_mode():
        emit_json(data)
        return
    suffix = f" ({result.detail})" if result.detail else ""
    out().print(f"{result.outcome.value}: {result.release_sha256 or 'none'}{suffix}")


@app.command("compare")
def compare(
    sha_a: Annotated[str, typer.Argument(help="First release manifest SHA-256.")],
    sha_b: Annotated[str, typer.Argument(help="Second release manifest SHA-256.")],
) -> None:
    """Compare sent/delivered counts and unique units of two releases from ledgers."""
    data = methods_ledger.compare_releases(sha_a, sha_b)
    if json_mode():
        emit_json(data)
        return
    for label, row in (("A", data["release_a"]), ("B", data["release_b"])):
        out().print(
            f"{label} {row['sha256'][:12]}: sent={row['sent_count']} "
            f"delivered={row['delivered_count']} unconfirmed={row['unconfirmed_count']} "
            f"units={row['unique_units']}"
        )


@app.command("why")
def why(
    unit_id: Annotated[str, typer.Argument(help="Rule or binding ID (e.g. my-rule).")],
) -> None:
    """Print the full rationale slice for a rule from the cached active release."""
    import hashlib
    import os

    active, bundle_data, _routing = methods_store.load_active_bundle()
    if bundle_data is None or not active.release_sha256:
        typer.echo("error: no active methods release cached locally", err=True)
        raise typer.Exit(1)
    unit = None
    for group in bundle_data.get("groups") or []:
        for cand in group.get("units") or []:
            if cand.get("id") == unit_id:
                unit = cand
                break
        if unit is not None:
            break
    if unit is None:
        typer.echo(f"error: rule {unit_id!r} not found in active release", err=True)
        raise typer.Exit(1)
    meta = unit.get("why")
    if not isinstance(meta, dict):
        out().print("Rationale slice is not available in this release.")
        return
    rel_file = str(meta.get("file") or "")
    start = int(meta.get("start") or 0)
    end = int(meta.get("end") or 0)
    expected_sha = str(meta.get("sha256") or "")
    root = os.path.realpath(methods_store.release_dir(active.release_sha256))
    target = os.path.realpath(os.path.join(root, rel_file))
    if not target.startswith(root + os.sep) or not os.path.isfile(target):
        typer.echo(f"error: rationale source file missing: {rel_file}", err=True)
        raise typer.Exit(1)
    with open(target, "rb") as fh:
        raw = fh.read()
    chunk = raw[start:end]
    if hashlib.sha256(chunk).hexdigest() != expected_sha:
        typer.echo("error: rationale slice digest mismatch", err=True)
        raise typer.Exit(1)
    text = chunk.decode("utf-8", errors="replace")
    if json_mode():
        emit_json({"id": unit_id, "file": rel_file, "text": text})
        return
    out().print(text)


@app.command("rules")
def rules(
    registers: Annotated[
        list[str] | None,
        typer.Option("--registers", "--register", help="Comma-separated register names."),
    ] = None,
    facets: Annotated[
        list[str] | None,
        typer.Option("--facets", "--facet", help="Comma-separated facet names."),
    ] = None,
    stacks: Annotated[
        list[str] | None,
        typer.Option("--stacks", "--stack", help="Comma-separated stack names."),
    ] = None,
) -> None:
    """Evaluate the cached active release offline and print matching rules."""
    from agent_harness_adapters.evaluator import Bundle, BundleError, Record, Refused, step

    active, bundle_data, _routing = methods_store.load_active_bundle()
    if bundle_data is None or not active.release_sha256:
        typer.echo("error: no active methods release cached locally", err=True)
        raise typer.Exit(1)
    try:
        bundle = Bundle(bundle_data)
    except BundleError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(1) from exc
    add_tags: set[str] = set()
    reg_names = _split_names(registers)
    if not reg_names:
        reg_names = [str(t["name"]) for t in bundle.tags.values() if t["kind"] == "register"]
    for kind, names in (
        ("register", reg_names),
        ("facet", _split_names(facets)),
        ("stack", _split_names(stacks)),
    ):
        for name in names:
            tid = bundle.tag(kind, name)
            if tid is None:
                typer.echo(f"error: unknown {kind} {name!r}", err=True)
                raise typer.Exit(1)
            add_tags.add(tid)
    try:
        said = step(bundle, Record(), event="asked", add=add_tags)
    except Refused as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(1) from exc
    text = "\n\n".join(s.text for s in said if s.text)
    if json_mode():
        emit_json({"tags": sorted(add_tags), "text": text})
        return
    out().print(text)


def _web_origin(base_url: str) -> str:
    stripped = base_url.rstrip("/")
    if stripped.endswith("/api"):
        return stripped[:-4]
    return stripped


@app.command("connect")
def connect(
    base_url: Annotated[
        str | None,
        typer.Option(
            "--base-url",
            "-u",
            help="Mycelium API base URL (defaults to active profile).",
        ),
    ] = None,
    machine: Annotated[
        str | None,
        typer.Option(
            "--machine",
            "-m",
            help="Machine name shown in Settings -> Methods (defaults to hostname).",
        ),
    ] = None,
    no_browser: Annotated[
        bool,
        typer.Option(
            "--no-browser",
            help="Print the approval URL instead of opening a browser.",
        ),
    ] = False,
    timeout: Annotated[
        int,
        typer.Option(
            "--timeout",
            min=10,
            max=1800,
            help="Maximum seconds to wait for approval.",
        ),
    ] = 600,
) -> None:
    """Connect this machine to your approved methods release via device auth."""
    import socket
    import time
    import webbrowser

    import httpx

    cfg = load_config()
    active_profile = cfg.profiles.get(cfg.current_profile)
    resolved_base = (
        base_url
        or (active_profile.base_url if active_profile else None)
        or "https://mycelium.xeno.garden/api"
    ).rstrip("/")
    resolved_machine = (machine or socket.gethostname() or "machine").strip()

    with httpx.Client(base_url=resolved_base, timeout=15.0) as client:
        auth_resp = client.post("/auth/device/authorize", json={"client": "methods_kit"})
        if auth_resp.status_code != 200:
            typer.echo(
                f"error: failed to start device authorization (HTTP {auth_resp.status_code})",
                err=True,
            )
            raise typer.Exit(1)
        opened = auth_resp.json()
        device_code = str(opened["device_code"])
        user_code = str(opened["user_code"])
        verification_path = str(opened.get("verification_path") or "/settings/methods")
        interval = max(1, int(opened.get("interval") or 2))
        verify_url = f"{_web_origin(resolved_base)}{verification_path}?code={user_code}"

        if not json_mode():
            out().print(f"Open: {verify_url}")
            out().print(f"Code: {user_code}")
            out().print(f"Waiting up to {timeout}s for approval as '{resolved_machine}'...")
        if not no_browser and not json_mode():
            try:
                webbrowser.open(verify_url)
            except Exception as exc:
                typer.echo(f"note: could not open browser ({exc})", err=True)

        deadline = time.monotonic() + timeout
        while True:
            poll = client.post(
                "/methods/machines",
                json={"device_code": device_code, "machine": resolved_machine},
            )
            if poll.status_code == 201:
                data = poll.json()
                methods_store.write_credential(
                    secret=str(data["secret"]),
                    base_url=resolved_base,
                    machine_id=str(data["machine_id"]),
                    machine=resolved_machine,
                    expires_at=str(data["expires_at"]),
                )
                synced = methods_store.sync_from_hub()
                payload = {
                    "machine": resolved_machine,
                    "machine_id": str(data["machine_id"]),
                    "expires_at": str(data["expires_at"]),
                    "base_url": resolved_base,
                    "sync": {
                        "outcome": synced.outcome.value,
                        "release_sha256": synced.release_sha256,
                        "detail": synced.detail,
                    },
                }
                if json_mode():
                    emit_json(payload)
                else:
                    out().print(
                        f"Connected '{resolved_machine}' ({data['machine_id']}), "
                        f"expires {data['expires_at']}."
                    )
                    suffix = f" ({synced.detail})" if synced.detail else ""
                    out().print(
                        f"Sync: {synced.outcome.value}: {synced.release_sha256 or 'none'}{suffix}"
                    )
                return

            code = ""
            detail = ""
            try:
                err_body = poll.json()
                if isinstance(err_body, dict):
                    code = str(err_body.get("code") or "")
                    detail = str(err_body.get("detail") or "")
            except ValueError:
                pass

            if poll.status_code == 400 and code == "auth.device_pending":
                if time.monotonic() >= deadline:
                    typer.echo("error: timed out waiting for approval", err=True)
                    raise typer.Exit(1)
                time.sleep(interval)
                continue

            msg = detail or code or f"HTTP {poll.status_code}"
            typer.echo(f"error: {msg}", err=True)
            raise typer.Exit(1)


@app.command("disconnect")
def disconnect() -> None:
    """Remove this machine's local methods credential and clear cached state."""
    import os

    cred_path = methods_store.credential_path()
    removed = False
    if os.path.isfile(cred_path):
        os.unlink(cred_path)
        removed = True
    methods_store.discard_active("none")
    payload = {"removed_credential": removed, "credential_path": cred_path}
    if json_mode():
        emit_json(payload)
        return
    if removed:
        out().print(f"Removed {cred_path} and cleared cached methods release.")
    else:
        out().print("No local methods credential found; cleared cached methods release.")
    out().print("To revoke it server-side, open Settings -> Methods in Mycelium.")
