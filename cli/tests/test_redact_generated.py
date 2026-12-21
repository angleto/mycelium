"""The CLI's redaction is the core's, written once.

``cli/src/mycelium_cli/redact.py`` is generated from
``core/src/mycelium_core/redact.py`` by ``scripts/gen_cli_redact.py``: the
hook redacts on the machine with the rules the server applies to whatever
writes a session's last exchange (docs/adr/0079, amendment of 2026-12-08).
This test is what keeps the copy a copy.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_the_cli_redaction_is_the_one_generated_from_the_core() -> None:
    spec = importlib.util.spec_from_file_location(
        "gen_cli_redact", ROOT / "scripts" / "gen_cli_redact.py"
    )
    assert spec is not None and spec.loader is not None
    gen = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gen)
    committed = (ROOT / "cli" / "src" / "mycelium_cli" / "redact.py").read_text(encoding="utf-8")
    assert committed == gen.render(), "stale: run python scripts/gen_cli_redact.py"
