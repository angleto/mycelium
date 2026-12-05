"""A handle never reads as the code of a reference (ADR-0096).

``@angeloleto`` names a person and ``@7d101690`` a note or a task: the two
share the ``@``, so a minted handle must not have the shape of a code.
"""

from __future__ import annotations

import pytest

from mycelium_core.services.actors import _slugify
from mycelium_core.services.reference_extract import extract_references


@pytest.mark.parametrize(
    "seed",
    ["deadbeef", "DeadBeef", "cafe1234-beef", "cafe1234-beef-0123-4567", "abcdef12 3456"],
)
def test_a_code_shaped_seed_gets_a_handle_that_is_not_a_reference(seed: str) -> None:
    handle = _slugify(seed)
    assert handle
    assert extract_references(f"ask @{handle} today") == []


@pytest.mark.parametrize("seed", ["angeloleto", "Ivan Maruca", "deadbee", "beef"])
def test_an_ordinary_seed_is_left_as_it_was(seed: str) -> None:
    assert _slugify(seed) == seed.strip().lower().replace(" ", "-")
