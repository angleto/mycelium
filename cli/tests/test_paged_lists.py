"""The CLI against a paged list and the server's prefix lookup (offline).

``GET /notes`` answers one page, ``{"items": [...], "next_cursor": ...}``. The
CLI indexed the answer as an array: ``note list`` crashed with a KeyError on
production on 2026-12-05, a short note id raised "unexpected listing payload",
and note completion offered nothing. Each test below was seen failing against
that code.
"""

from __future__ import annotations

import contextlib
import json
from typing import Any

import httpx
from typer.testing import CliRunner

from mycelium_cli import completion
from mycelium_cli.cmds import notes as notes_cmd
from mycelium_cli.cmds._common import list_rows, resolve_id
from mycelium_cli.http import CLIError
from mycelium_cli.main import app

runner = CliRunner()


def _note(i: int) -> dict[str, Any]:
    return {"id": f"{i:08x}-0000-4000-8000-000000000000", "kind": "text", "title": f"N{i}"}


def _pages(total: int, calls: list[dict[str, str]]):
    """A notes list served in pages, newest first, honouring ``limit``."""

    def handler(request: httpx.Request) -> httpx.Response:
        q = dict(request.url.params)
        calls.append({"path": request.url.path, **q})
        if request.url.path.startswith("/lookup/"):
            prefix = request.url.path.rsplit("/", 1)[1]
            kind = q.get("kinds", "task,note")
            matches = [
                {"kind": "note", "id": n["id"]}
                for n in (_note(i) for i in range(total))
                if n["id"].startswith(prefix) and "note" in kind
            ]
            return httpx.Response(200, json={"prefix": prefix, "matches": matches[:2]})
        start = int(q.get("cursor", "0"))
        size = int(q.get("limit", "50"))
        items = [_note(i) for i in range(start, min(start + size, total))]
        nxt = str(start + size) if start + size < total else None
        return httpx.Response(200, json={"items": items, "next_cursor": nxt, "truncated": False})

    return handler


def _client(handler):  # type: ignore[no-untyped-def]
    return httpx.Client(transport=httpx.MockTransport(handler), base_url="http://test")


def test_list_rows_follows_the_cursor_up_to_the_limit() -> None:
    calls: list[dict[str, str]] = []
    with _client(_pages(450, calls)) as c:
        rows = list_rows(c, "/notes", limit=300)
    assert [r["title"] for r in rows] == [f"N{i}" for i in range(300)]
    # Two pages: 200, then the 100 still wanted, from the cursor of the first.
    assert [(x.get("limit"), x.get("cursor")) for x in calls] == [("200", None), ("100", "200")]


def test_list_rows_reads_a_plain_array_as_it_is() -> None:
    with _client(lambda r: httpx.Response(200, json=[{"id": "a"}, {"id": "b"}])) as c:
        assert list_rows(c, "/tags") == [{"id": "a"}, {"id": "b"}]


def test_note_list_prints_the_pages_it_was_asked_for(monkeypatch) -> None:
    calls: list[dict[str, str]] = []

    @contextlib.contextmanager
    def _cm(*_a: Any, **_k: Any):
        with _client(_pages(60, calls)) as c:
            yield c

    monkeypatch.setattr(notes_cmd, "client", _cm)
    res = runner.invoke(app, ["--json", "note", "list", "-n", "55"])
    assert res.exit_code == 0, res.output
    assert len(json.loads(res.output)) == 55


def test_a_note_prefix_is_resolved_by_the_servers_lookup() -> None:
    # The note is far past the first page: a scan of one page never saw it.
    calls: list[dict[str, str]] = []
    with _client(_pages(400, calls)) as c:
        target = _note(0x17D)["id"]
        assert resolve_id(c, target[:8], endpoint="/notes", kind="note") == target
    assert calls[-1]["path"] == f"/lookup/{target[:8]}"
    assert calls[-1]["kinds"] == "note" and calls[-1]["include_archived"] == "true"


def test_an_ambiguous_or_unknown_prefix_is_an_error() -> None:
    with _client(_pages(40, [])) as c:
        try:
            resolve_id(c, "0000", endpoint="/notes", kind="note")
        except CLIError as e:
            assert "ambiguous" in str(e)
        else:
            raise AssertionError("an ambiguous prefix resolved")
        try:
            resolve_id(c, "ffffffff", endpoint="/notes", kind="note")
        except CLIError as e:
            assert "no note matches" in str(e)
        else:
            raise AssertionError("an unknown prefix resolved")


def test_note_completion_reads_the_page(monkeypatch) -> None:
    @contextlib.contextmanager
    def _authed(*_a: Any, **_k: Any):
        with _client(_pages(3, [])) as c:
            yield c

    monkeypatch.setattr(completion, "authed_client", _authed)
    profile = type("Profile", (), {"base_url": "http://test"})()
    ids = completion._fetch_ids(profile, None, "/notes")  # type: ignore[arg-type]
    assert ids == [_note(i)["id"] for i in range(3)]
