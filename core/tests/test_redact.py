"""The redaction the server applies to whatever writes a session's last
exchange (docs/adr/0079, amendment of 2026-12-08). The cases of what it
recognises are pinned on the CLI's generated copy
(``cli/tests/test_session_turn.py``, ``cli/tests/test_redact_attacks.py``);
this pins the property the server's second pass relies on."""

from __future__ import annotations

import pytest

from mycelium_core import redact

#: Fixtures built from pieces, so no line of this file holds one whole.
_TEXTS = [
    "deploy with GITHUB_TOKEN=ghp_" + "a" * 36,
    'cfg = {"api_key": "' + "s3cr3t" + '-value"}',
    "curl -H 'Authorization: Bearer " + "abcdefghijklmnopqrstuvwxyz'",
    "psql postgres://app:" + "hunter2hunter2" + "@db:5432/x",
    "-----BEGIN OPENSSH PRIVATE KEY-----\nb3Blbn\n-----END OPENSSH PRIVATE KEY-----",
    "db:\n  password: " + "hunter2" + "hunter2\n",
    "Authorization: Basic " + "dXNlcjpo" + "dW50ZXIy",
    "nothing to hide here",
]


@pytest.mark.parametrize("text", _TEXTS)
def test_redacting_twice_is_redacting_once(text: str) -> None:
    """The hook redacts on the machine and the server again: the second
    pass must not change what the first produced."""
    once = redact.redact(text)
    assert redact.redact(once) == once
