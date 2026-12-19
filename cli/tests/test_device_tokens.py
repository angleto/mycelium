"""The file the CLI keeps its device tokens in (docs/adr/0127): a token comes
back for the server and address it was given for, and a file that is not ours
to read never stops a login.

Observed on 8fa24afb: ``[]`` in the file raised AttributeError on both calls.
"""

from __future__ import annotations

import json
import stat
from pathlib import Path

import pytest

from mycelium_cli import device_tokens

_URL = "https://hub.example"


@pytest.fixture(autouse=True)
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("MYCELIUM_STATE_DIR", str(tmp_path / "state"))
    return tmp_path / "state" / "device-tokens.json"


def test_a_token_comes_back_for_its_server_and_address_alone() -> None:
    device_tokens.put(_URL, "a@example.test", "one")
    device_tokens.put(_URL, "b@example.test", "two")
    device_tokens.put("https://other.example", "a@example.test", "three")
    assert device_tokens.get(_URL + "/", " A@Example.test ") == "one"
    assert device_tokens.get(_URL, "b@example.test") == "two"
    assert device_tokens.get("https://other.example", "a@example.test") == "three"
    assert device_tokens.get(_URL, "c@example.test") is None


def test_the_file_is_the_users_alone(store: Path) -> None:
    device_tokens.put(_URL, "a@example.test", "one")
    assert stat.S_IMODE(store.stat().st_mode) == 0o600


@pytest.mark.parametrize("content", ["[]", "null", '"text"', "7", "{", "", "\xff"])
def test_a_file_that_holds_no_tokens_is_none_and_is_replaced(store: Path, content: str) -> None:
    store.parent.mkdir(parents=True)
    store.write_bytes(content.encode("latin-1"))
    assert device_tokens.get(_URL, "a@example.test") is None
    device_tokens.put(_URL, "a@example.test", "one")
    assert device_tokens.get(_URL, "a@example.test") == "one"


def test_an_entry_that_is_not_a_token_is_dropped(store: Path) -> None:
    store.parent.mkdir(parents=True)
    store.write_text(json.dumps({f"{_URL} a@example.test": 7, f"{_URL} b@example.test": "two"}))
    assert device_tokens.get(_URL, "a@example.test") is None
    assert device_tokens.get(_URL, "b@example.test") == "two"
