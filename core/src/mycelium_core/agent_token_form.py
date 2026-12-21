"""What an agent token looks like, without the database.

The form lives apart from ``services.agent_tokens``, which reaches the
database, because the stdio MCP bridge (``mycelium_mcp.main``) recognises an
agent token too and must not import anything that does: it runs in the
process a model's client starts, with no database credential (docs/adr/0117).
"""

from __future__ import annotations

# Discriminator prefix. The verifier checks this BEFORE attempting JWT
# decode so we can branch on the credential kind without a try/except
# on cryptographic errors. Plain ASCII, never appears in a Mycelium JWT
# (those are ``<base64>.<base64>.<base64>``).
RAW_PREFIX: str = "mycelium_at_"


def is_agent_token(raw: str) -> bool:
    """True iff the bearer looks like an agent token (discriminator
    prefix). Cheap pre-check so the verifier branches without paying a
    failed JWT decode."""
    return raw.startswith(RAW_PREFIX)
