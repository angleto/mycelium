"""No surface reads economic data around the owner's rule (docs/adr/0100).

The rule lives in the services (``services.economics``), and the services
keep a few unchecked loaders for their own composition: the timer operations
return the entry they just wrote, the payment connector reads the invoice it
emitted, the metering path reads the balance. A router or an MCP tool calling
one of those would answer without the check, and nothing else would notice:
the call type-checks and returns real data. So this scans every router and
the MCP server for them, by name.

What it does not catch: a surface that queries the tables itself. That is
already outside the architecture (an adapter holds no business logic), and is
for review to see.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SURFACES = [
    *sorted((ROOT / "api/src/mycelium_api/routers").glob("*.py")),
    ROOT / "api/src/mycelium_api/op_routes.py",
    *sorted((ROOT / "mcp/src/mycelium_mcp").glob("*.py")),
    *sorted((ROOT / "cli/src/mycelium_cli").rglob("*.py")),
]

# Every loader the economic services keep without the reader's check.
UNCHECKED = (
    # services/invoice.py
    "load_invoice",
    "load_lines",
    "build_xml_preview",
    "_issuer_profiles",
    "_issuer_profile",
    "_default_issuer_profile",
    "_issuer_logo",
    "_line",
    "_line_altri_dati",
    "_invoice_altri_dati",
    # services/billing.py
    "_balance",
    # services/time_tracking.py
    "_load_entry",
    "_select_entries",
    "_report_entries",
)
_CALL = re.compile(r"\.(" + "|".join(UNCHECKED) + r")\(")


def _offenders(paths: list[Path]) -> list[str]:
    out = []
    for path in paths:
        for n, line in enumerate(path.read_text().splitlines(), start=1):
            if _CALL.search(line):
                out.append(f"{path}:{n}: {line.strip()}")
    return out


def test_the_scan_finds_a_call_it_is_looking_for(tmp_path: Path) -> None:
    """An empty result means something only if the scan can see a hit."""
    probe = tmp_path / "probe.py"
    probe.write_text("inv = await svc.load_invoice(s, org_id=o, invoice_id=i)\n")
    assert len(_offenders([probe])) == 1
    assert all(p.exists() for p in SURFACES)


def test_no_surface_calls_an_unchecked_economic_loader() -> None:
    assert _offenders(SURFACES) == []


def test_every_unchecked_loader_still_exists() -> None:
    """A loader renamed away would leave this list guarding nothing."""
    services = ROOT / "core/src/mycelium_core/services"
    source = "\n".join(
        (services / f).read_text() for f in ("invoice.py", "billing.py", "time_tracking.py")
    )
    missing = [n for n in UNCHECKED if not re.search(rf"^async def {n}\(", source, re.M)]
    assert missing == []
