"""``mycelium invoice`` — draft, line, transmit (SdICoop) and inspect invoices.

Mirrors the MCP ``create_invoice`` / ``add_invoice_line`` / ``transmit_invoice``
tools over the same REST surface (``/invoices*``). ``transmit`` is the
SdICoop send: it allocates the progressive number, builds + XSD-validates the
FatturaPA XML and POSTs it through the accredited channel, returning the
``IdentificativoSdI`` SdI assigns. The destinatario / PEC come from the client
profile, so a transmitted invoice needs a client with one of those set.
"""

from __future__ import annotations

from typing import Any

import typer

from mycelium_cli.cmds._common import client, get_json, resolve_id, short_id
from mycelium_cli.http import CLIError
from mycelium_cli.ui import emit_json, emit_table, info, json_mode, out

app = typer.Typer(no_args_is_help=True, help="Invoices: draft, transmit (SdICoop), inspect.")

# Invoices are read and written by the workspace owner only (docs/adr/0100),
# and the CLI acts as a member unless it asks for more. It asks for owner;
# the server clamps the request to the caller's membership, so a member
# still gets the refusal with its code, never somebody else's invoices.
_OWNER = "owner"


def _resolve_client_tag(c: object, name_or_id: str) -> str:
    """Accept a client name or a (short) UUID, return its tag id.

    Archived clients are fetched on purpose and then REFUSED by name: a
    new invoice must not be addressed to a client the workspace archived,
    but "no client matches 'Acme'" would be a lie about a client that is
    sitting right there. Same rule as the archived-note resolver -- it
    resolves and says so instead of passing for absent.
    """
    rows = get_json(c.get("/clients", params={"include_archived": "true"}))  # type: ignore[attr-defined]
    match = next(
        (
            r
            for r in rows
            if str(r.get("id") or r.get("tag_id", "")).startswith(name_or_id)
            or str(r.get("name", "")).lower() == name_or_id.lower()
        ),
        None,
    )
    if match is None:
        raise CLIError(f"no client matches '{name_or_id}'.")
    if match.get("status") == "archived":
        raise CLIError(f"client '{match.get('name')}' is archived; un-archive it to invoice it.")
    return str(match.get("id") or match.get("tag_id"))


def _show_invoice(inv: dict[str, Any]) -> None:
    if json_mode():
        emit_json(inv)
        return
    num = f"{inv.get('series')}-{inv.get('number')}" if inv.get("number") else "(draft)"
    out().print(f"[bold]{num}[/bold]  ({short_id(inv.get('id'))})  {inv.get('state')}")
    for k in (
        "document_type",
        "total",
        "currency",
        "identificativo_sdi",
        "sdi_status",
        "conservation_status",
        "payment_status",
        "purpose",
    ):
        v = inv.get(k)
        if v not in (None, ""):
            out().print(f"  {k}: {v}")


@app.command("list")
def invoice_list() -> None:
    """List invoices (draft + emitted)."""
    with client(role=_OWNER) as c:
        rows = get_json(c.get("/invoices"))
    if json_mode():
        emit_json(rows)
        return
    if not rows:
        info("[dim]no invoices.[/dim]")
        return
    emit_table(
        None,
        ["id", "number", "state", "total", "sdi", "id_sdi"],
        [
            (
                short_id(r.get("id")),
                f"{r.get('series')}-{r.get('number')}" if r.get("number") else "draft",
                r.get("state"),
                r.get("total"),
                r.get("sdi_status"),
                r.get("identificativo_sdi") or "",
            )
            for r in rows
        ],
    )


@app.command()
def show(invoice_id: str = typer.Argument(..., help="Invoice id (full or short prefix).")) -> None:
    """Show one invoice (state, totals, IdentificativoSdI, sdi_status)."""
    with client(role=_OWNER) as c:
        iid = resolve_id(c, invoice_id, endpoint="/invoices", kind="invoice")
        _show_invoice(get_json(c.get(f"/invoices/{iid}")))


@app.command()
def create(
    client_ref: str = typer.Option(..., "--client", "-c", help="Client name or UUID."),
    series: str | None = typer.Option(None, "--series", help="Override the per-client sezionale."),
    purpose: str | None = typer.Option(None, "--purpose", help="Document purpose."),
) -> None:
    """Create a draft invoice for a client."""
    with client(role=_OWNER) as c:
        tag = _resolve_client_tag(c, client_ref)
        body: dict[str, object] = {"client_tag_id": tag}
        if series:
            body["series"] = series
        if purpose:
            body["purpose"] = purpose
        _show_invoice(get_json(c.post("/invoices", json=body)))


@app.command()
def line(
    invoice_id: str = typer.Argument(..., help="Invoice id (full or short prefix)."),
    description: str = typer.Argument(..., help="Line description."),
    price: float = typer.Option(..., "--price", "-p", help="Unit price."),
    qty: float = typer.Option(1.0, "--qty", "-q", help="Quantity."),
    vat: float | None = typer.Option(
        None, "--vat", help="VAT rate %% (default: resolved from issuer regime)."
    ),
    vat_nature: str | None = typer.Option(
        None, "--vat_nature", help="FatturaPA Natura (e.g. N2.2)."
    ),
    expected_version: int | None = typer.Option(
        None,
        "--expected-version",
        help="The invoice version you reviewed; omit to read the current one first.",
    ),
) -> None:
    """Add a line to a draft invoice. A stale --expected-version is a 409
    (somebody changed the invoice: re-read it and retry)."""
    with client(role=_OWNER) as c:
        iid = resolve_id(c, invoice_id, endpoint="/invoices", kind="invoice")
        if expected_version is None:
            expected_version = int(get_json(c.get(f"/invoices/{iid}"))["version"])
        body: dict[str, object] = {
            "expected_version": expected_version,
            "description": description,
            "unit_price": price,
            "quantity": qty,
        }
        if vat is not None:
            body["vat_rate"] = vat
        if vat_nature:
            body["vat_nature"] = vat_nature
        row = get_json(c.post(f"/invoices/{iid}/lines", json=body))
    if json_mode():
        emit_json(row)
        return
    out().print(
        f"[green]added[/green] line {row.get('line_no')}: {row.get('description')} "
        f"x{row.get('quantity')} @ {row.get('unit_price')}"
    )


@app.command()
def transmit(
    invoice_id: str = typer.Argument(..., help="Invoice id (full or short prefix)."),
    progressivo: str | None = typer.Option(
        None, "--progressivo", help="Override the file ProgressivoInvio (advanced)."
    ),
    expected_version: int | None = typer.Option(
        None,
        "--expected-version",
        help="The invoice version you reviewed; omit to read the current one first.",
    ),
) -> None:
    """Transmit a draft through the SdICoop channel; prints the IdentificativoSdI.
    A stale --expected-version is a 409 and nothing is sent (somebody changed
    the draft: review it again)."""
    with client(role=_OWNER) as c:
        iid = resolve_id(c, invoice_id, endpoint="/invoices", kind="invoice")
        if expected_version is None:
            expected_version = int(get_json(c.get(f"/invoices/{iid}"))["version"])
        body: dict[str, object] = {"expected_version": expected_version}
        if progressivo:
            body["progressivo"] = progressivo
        inv = get_json(c.post(f"/invoices/{iid}/transmit", json=body))
    if not json_mode():
        out().print(
            f"[green]transmitted[/green] {inv.get('series')}-{inv.get('number')} -> "
            f"IdentificativoSdI [bold]{inv.get('identificativo_sdi')}[/bold]"
        )
    _show_invoice(inv)


@app.command()
def xml(invoice_id: str = typer.Argument(..., help="Invoice id (full or short prefix).")) -> None:
    """Print the FatturaPA XML (transmitted = frozen, draft = live preview)."""
    with client(role=_OWNER) as c:
        iid = resolve_id(c, invoice_id, endpoint="/invoices", kind="invoice")
        row = get_json(c.get(f"/invoices/{iid}/xml"))
    if json_mode():
        emit_json(row)
        return
    out().print(row.get("xml", ""))


@app.command("purge-test")
def purge_test() -> None:
    """Delete the SdI accreditation test invoices (series "TEST"). Owner only.
    One-off cleanup so the accreditation noise leaves the invoice list."""
    with client(role=_OWNER) as c:
        row = get_json(c.post("/invoices/purge-test", json={}))
    deleted = row.get("deleted", 0)
    if json_mode():
        emit_json(row)
        return
    out().print(f"[green]deleted[/green] {deleted} test invoice(s).")
