"""Adversarial timing of every redaction rule, third round, written by a
verifier who did not write the rules (docs/adr/0079; the server runs the
redaction inside the request on up to 16 000 characters).

Each family below is a short unit repeated, aimed at one rule's runs: the
name run, the value run, the lookaheads, the scheme check, the JWT's lazy
scan, the URL's two runs, the PEM block without an end, and Unicode
characters that case-insensitive classes fold into ASCII (the Kelvin sign
K). Two measures per family: an absolute bound at 16 000 characters, and
the growth from 16 000 to 256 000 characters, which a linear rule keeps
near 16 and a quadratic one near 256.
"""

from __future__ import annotations

import time

import pytest

from mycelium_core.redact import _PATTERNS, redact

FAMILIES = {
    "name_run": "token_",
    "plain": "x",
    "jwt_lazy": "a-eyJ",
    "jwt_dotted": "eyJaaaaaaaa.",
    "jwt_dash": "eyJ-",
    "url": "x://a:b",
    "yaml_at": "@token:",
    "yaml_spaces": "token = ",
    "yaml_tab": "token\t=\t",
    "yaml_value_eq": "password:1a=",
    "yaml_quote": "password:'a1a1a1a1",
    "yaml_dot": "token.",
    "yaml_at_value": "token: 1a@",
    "shell": "TOKEN=",
    "shell_inside": "a=password",
    "json": '"token": "',
    "basic": "authorization: basic ",
    "pem": "-----BEGIN PRIVATE KEY ",
    "bearer": "bearer ",
    "prefix": "sk-",
    "kelvin": "\u212a",
    "kelvin_name": "token\u212a=",
}


def _text(unit: str, n: int) -> str:
    return (unit * (n // len(unit) + 1))[:n]


def _best_of(text: str, runs: int = 3) -> float:
    best = float("inf")
    for _ in range(runs):
        t = time.perf_counter()
        redact(text)
        best = min(best, time.perf_counter() - t)
    return best


@pytest.mark.parametrize("unit", list(FAMILIES.values()), ids=list(FAMILIES))
def test_every_rule_is_fast_and_linear_on_a_pathological_text(unit: str) -> None:
    small = _best_of(_text(unit, 16_000))
    assert small < 1.0, f"{small:.2f}s at 16 000 characters"
    large = _best_of(_text(unit, 256_000))
    # Floor the small time so a sub-millisecond run does not make noise a ratio.
    ratio = large / max(small, 0.005)
    shown = f"{small * 1000:.1f} -> {large * 1000:.1f} ms"
    assert ratio < 48, f"x{ratio:.1f} from 16k to 256k ({shown})"


def test_each_rule_alone_stays_under_a_bound_on_the_worst_family() -> None:
    worst = 0.0
    for unit in FAMILIES.values():
        text = _text(unit, 16_000)
        for pattern, replacement in _PATTERNS:
            t = time.perf_counter()
            pattern.sub(replacement, text)
            worst = max(worst, time.perf_counter() - t)
    assert worst < 0.5, f"{worst:.2f}s for one rule at 16 000 characters"
