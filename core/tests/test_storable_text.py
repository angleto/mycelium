"""The rule on which strings a column holds (``mycelium_core.storable_text``,
task e4d25d5d), on values that reach it only from Python and on what it says
when a value has both faults."""

from __future__ import annotations

import pytest

from mycelium_core.storable_text import TextFault, read_json, text_fault

_ZERO, _HALF = "a\x00", "a\ud800"


@pytest.mark.parametrize("text", [_ZERO, _HALF], ids=["a zero", "half a pair"])
@pytest.mark.parametrize(
    "hold",
    [
        lambda t: t,
        lambda t: {"k": [1, None, t]},
        lambda t: {t: 1},
        lambda t: ("b", (t,)),
        lambda t: {t},
        lambda t: frozenset({t}),
        lambda t: {"k": ({"j": frozenset({t})},)},
    ],
    ids=["itself", "a list", "a key", "a tuple", "a set", "a frozenset", "mixed"],
)
def test_a_string_is_found_in_whatever_holds_it(hold: object, text: str) -> None:
    assert callable(hold)
    assert text_fault(hold("b")) is None
    assert text_fault(hold(text)) is (TextFault.nul if text == _ZERO else TextFault.surrogate)


@pytest.mark.parametrize("value", [[_ZERO, _HALF], [_HALF, _ZERO], _ZERO + _HALF])
def test_half_a_pair_is_said_before_a_zero(value: object) -> None:
    """The MCP server lets a zero through to the tool and nothing else."""
    assert text_fault(value) is TextFault.surrogate


@pytest.mark.parametrize(
    "raw", [b"", b"{", b"\xff\xfe\xfd", b"1" * 5_000, b"[" * 20_000 + b"]" * 20_000]
)
def test_what_is_no_json_is_one_error(raw: bytes) -> None:
    with pytest.raises(ValueError):
        read_json(raw)
