"""The redaction the server applies to whatever writes a session's last
exchange (docs/adr/0079, amendment of 2026-12-08). The cases of what it
recognises are pinned on the CLI's generated copy
(``cli/tests/test_session_turn.py``, ``cli/tests/test_redact_attacks.py``);
this pins the property the server's second pass relies on."""

from __future__ import annotations

import re
import time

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


#: The worst cases for each shape of rule, built to make a backtracking
#: expression retry a run from every position inside it: one long word, a
#: run of secret names, names each followed by a separator and no value, the
#: characters of a URL scheme, of a token's body and of a key block's header,
#: a run of whitespace after a scheme word. Each is repeated to
#: :data:`_BENCH_CHARS`.
_WORST = {
    "one-word": "x",
    "secret-names": "token_",
    "name-colon": "token:",
    "name-space-equals": "token =",
    "name-equals": "PASSWORD=",
    "quoted-names": '"token":',
    "scheme-chars": "a.",
    "url-starts": "a://b:",
    "token-starts": "eyJ-",
    "key-header": "-----BEGIN A ",
    "bearer-space": "bearer ",
    "basic-auth": "authorization: ",
    "name-value-no-digit": "token: abcdefgh,",
    "hyphen-key-names": "x-api-key-",
    "netrc-logins": "machine h login a ",
    "netrc-no-password": "machine h login a passwor ",
    "netrc-quote-open": 'machine h password "',
    "hyphen-run": "a-",
    "machine-run": "machine ",
    "netrc-quote-starts": '"default password a',
    "netrc-quoted-entries": '"default password a"',
}

#: The longest answer the row keeps; the server redacts before it clips, so
#: an answer this long is the least a request can make it read.
_BENCH_CHARS = 16_000


#: One pass over the text by an expression that reads each character once:
#: the yardstick each rule is measured against, so the bound below holds on a
#: fast machine and on a loaded one alike.
_ONE_PASS = re.compile(r"(?<![A-Za-z])zq")

#: How many one-pass reads a rule may cost on its worst text. Measured on
#: 2026-12-11: at most 9 for every rule and every case above. A rule
#: that retries a run from each of its positions costs hundreds at this
#: length (the token rule with its group made non-atomic: about 250).
_RULE_BUDGET = 100


def _best_of_five(pattern: re.Pattern[str], replacement: str, text: str) -> float:
    best = float("inf")
    for _ in range(5):
        start = time.process_time()
        pattern.sub(replacement, text)
        best = min(best, time.process_time() - start)
    return best


@pytest.mark.parametrize("unit", list(_WORST.values()), ids=list(_WORST))
def test_every_rule_reads_the_worst_text_the_row_keeps_in_one_pass(unit: str) -> None:
    """Each rule on its worst text of :data:`_BENCH_CHARS` characters, in
    CPU time against one pass of :data:`_ONE_PASS` over the same text.
    Measured on 2026-12-11 on an 8-core machine at load 15 to 26: the whole
    redaction took 25 to 90 ms per case, and twice that at 32 000
    characters. The rules before (verification of 2026-12-11) took 13 s on
    1 000 characters of ``token_``, growing with the cube of the length.
    The whole redaction is also held to the verification's bound, a second."""
    text = (unit * (_BENCH_CHARS // len(unit) + 1))[:_BENCH_CHARS]
    one_pass = max(_best_of_five(_ONE_PASS, "", text), 1e-4)
    for i, (pattern, replacement) in enumerate(redact._PATTERNS):
        cost = _best_of_five(pattern, replacement, text) / one_pass
        assert cost < _RULE_BUDGET, f"rule {i}: {cost:.0f} passes on {unit!r}"
    start = time.process_time()
    redact.redact(text)
    assert time.process_time() - start < 1.0
