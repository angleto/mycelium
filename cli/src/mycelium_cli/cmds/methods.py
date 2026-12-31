"""``mycelium methods`` commands: ask for tags, inspect status, sync, compare."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer

from mycelium_cli import methods_ledger, methods_pack, methods_store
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
    out().print(f"Release scripts: {'allowed' if active.allows_scripts else 'off'}")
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


@app.command("pack")
def pack(
    source_dir: Annotated[Path, typer.Argument(help="Directory of generic *.md method notes.")],
    lock: Annotated[Path, typer.Option("--lock", help="Path to lock JSON file.")],
    version: Annotated[str, typer.Option("--version", help="Declared release version.")],
    commit: Annotated[str, typer.Option("--commit", help="40-char hex commit SHA.")],
    output: Annotated[Path, typer.Option("--out", help="Destination .tar.gz archive path.")],
) -> None:
    """Compile generic method notes into a schema-4 release archive for upload."""
    try:
        res = methods_pack.pack_directory(
            source_dir,
            lock_bytes=lock.read_bytes(),
            version=version,
            commit=commit,
        )
    except (OSError, methods_pack.PackError) as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(1) from exc
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_bytes(res.archive_bytes)
    payload = {
        "out": str(output),
        "units": res.unit_count,
        "bundle_sha256": res.bundle_sha256,
        "release_sha256": res.release_sha256,
        "bytes": len(res.archive_bytes),
    }
    if json_mode():
        emit_json(payload)
        return
    out().print(
        f"Packed {res.unit_count} unit(s) into {output} "
        f"(bundle {res.bundle_sha256[:12]}, {len(res.archive_bytes)} bytes)"
    )
