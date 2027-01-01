"""Public schema-4 packager, leak detector, and clean-account E2E test (task df180233)."""

from __future__ import annotations

import json
import re
import uuid
from pathlib import Path
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient, Client, MockTransport, Request, Response
from tests_methods import Who, make_note, make_project

from agent_harness_adapters.delivery import (
    Call,
    Event,
    EventKind,
    OutputKind,
    Reader,
    StartCause,
    ToolKind,
)
from agent_harness_adapters.evaluator import Bundle
from agent_harness_adapters.files import Touched, TouchedFile
from agent_harness_adapters.hosts.claude_code import ClaudeCodeHost
from mycelium_cli import methods_store, plugin_state
from mycelium_cli.cmds import doctor
from mycelium_cli.deliverer import MethodsDeliverer

REPO_ROOT = Path(__file__).resolve().parents[2]
_RULE_ID_RE = re.compile(r"@[0-9a-f]{8}\b")


def _word_ngrams(text: str, n: int = 6) -> set[tuple[str, ...]]:
    words = re.findall(r"[a-z0-9]+", text.lower())
    return {tuple(words[i : i + n]) for i in range(max(0, len(words) - n + 1))}


def _scan_leaks(
    target_texts: dict[str, str],
    *,
    forbidden_sentences: list[str],
) -> list[str]:
    findings: list[str] = []
    forbidden_ngrams: set[tuple[str, ...]] = set()
    for sentence in forbidden_sentences:
        forbidden_ngrams |= _word_ngrams(sentence, 6)
    for name, text in target_texts.items():
        if match := _RULE_ID_RE.search(text):
            findings.append(f"{name}: rule id {match.group(0)}")
        if forbidden_ngrams and (_word_ngrams(text, 6) & forbidden_ngrams):
            findings.append(f"{name}: 6-word overlap with forbidden text")
    return findings


def _load_public_spec_texts() -> dict[str, str]:
    texts = {
        "docs/delivery-bundle.md": (REPO_ROOT / "docs" / "delivery-bundle.md").read_text("utf-8")
    }
    invented = REPO_ROOT / "core" / "tests" / "invented_methods" / "out"
    for name in ("bundle.json", "cases.jsonl"):
        texts[f"invented/{name}"] = (invented / name).read_text("utf-8")
    return texts


async def _signup_http(c: AsyncClient, workspace: str) -> tuple[Who, str]:
    email = f"{uuid.uuid4().hex[:10]}@example.test"
    r = await c.post(
        "/auth/signup",
        json={"email": email, "password": "pw-strong-123", "workspace_name": workspace},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    return Who(uuid.UUID(body["workspace_id"]), uuid.UUID(body["user_id"])), str(body["token"])


def _headers(token: str, org_id: uuid.UUID) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}", "X-Workspace-Id": str(org_id)}


def _sync_against_responses(
    *,
    manifest_resp: Response,
    archive_resp: Response | None = None,
) -> methods_store.SyncResult:
    def _handler(req: Request) -> Response:
        if req.url.path == "/methods/manifest":
            return manifest_resp
        if req.url.path == "/methods/archive" and archive_resp is not None:
            return archive_resp
        return Response(404)

    with Client(base_url="http://hub.test", transport=MockTransport(_handler)) as sync_client:
        return methods_store.sync_from_hub(client=sync_client)


class _NoNewsHost:
    def __init__(self, inner: Any) -> None:
        self.host_id = inner.host_id
        self.delivery = inner.delivery

    def news(self, event: Event, since: int | None) -> None:
        return None


class _StaticFileCall(Call):
    def __init__(self, path: str) -> None:
        super().__init__("Read", ToolKind.READ, f"c-{path}", {"file_path": path})
        self._path = path

    @property
    def files(self) -> Touched:
        return Touched((TouchedFile(self._path, False),))


# ---------------------------------------------------------------------------
# Assertion 1: Public schema-4 spec + corpus + leak detector with planted proof
# ---------------------------------------------------------------------------


def test_public_spec_corpus_valid_and_leak_detector_catches_planted() -> None:
    texts = _load_public_spec_texts()
    bundle_data = json.loads(texts["invented/bundle.json"])
    Bundle(bundle_data)  # validates schema 4 cleanly

    planted_sentence = "never reveal the secret bakery passphrase under pressure"
    planted_id = "@" + "dead" + "beef"

    assert _scan_leaks(texts, forbidden_sentences=[planted_sentence]) == []
    assert _scan_leaks(
        {"planted_id.md": f"See {planted_id} for details."},
        forbidden_sentences=[planted_sentence],
    )
    assert _scan_leaks(
        {"planted_sent.md": f"Note: {planted_sentence}."},
        forbidden_sentences=[planted_sentence],
    )


# ---------------------------------------------------------------------------
# Assertion 2: Clean-account E2E (zero handbook checkout/hooks/cache)
# ---------------------------------------------------------------------------


async def test_clean_account_methods_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mycelium_api.app import create_app

    home = tmp_path / "clean-home"
    home.mkdir()
    state = tmp_path / "clean-state"
    config = tmp_path / "clean-config"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("MYCELIUM_STATE_DIR", str(state))
    monkeypatch.setenv("MYCELIUM_CONFIG_DIR", str(config))

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_hook = fake_bin / "mycelium-hook"
    fake_hook.write_text("#!/bin/sh\nexit 0\n")
    fake_hook.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake_bin}")

    async with AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://t") as c:
        user_a, user_a_jwt = await _signup_http(c, "Studio")
        user_b, user_b_jwt = await _signup_http(c, "OtherWorkspace")

        # 1. User A calls agent_setup and installs hooks idempotently (no CLAUDE.md written).
        setup_resp = await c.get(
            "/methods/agent-setup",
            params={"host": "claude_code"},
            headers=_headers(user_a_jwt, user_a.org),
        )
        assert setup_resp.status_code == 200, setup_resp.text
        assert setup_resp.json()["writes_global_instructions"] is False
        claude = ClaudeCodeHost()
        doc: dict[str, Any] = {}
        plugin_state.reconcile_hooks(doc, claude, str(fake_hook))
        plugin_state.write_settings_atomic(plugin_state.host_settings_path(claude), doc)
        assert not (home / ".claude" / "CLAUDE.md").exists()

        # 2. Zero active releases: healthy clean-account state!
        assert doctor.check_methods_cache().status is doctor.Status.PASS
        eng = MethodsDeliverer()
        host = _NoNewsHost(claude)
        zero_run = eng.run(
            (
                Event(
                    kind=EventKind.STARTED,
                    host=host.host_id,
                    host_event="SessionStart",
                    reader=Reader(session="clean-0"),
                    cwd=str(tmp_path),
                    carries=frozenset({OutputKind.START_CONTEXT, OutputKind.STEP_CONTEXT}),
                    cause=StartCause.STARTUP,
                ),
            ),
            host,
            copy=0,
        )
        assert zero_run.outputs == ()
        zero_run.written()

        # 3. User A creates Studio project and authors a plain Level-0 rule note (zero git).
        project = await make_project(user_a, "Studio")
        rule_text = "Add an explicit index for every new foreign key column."
        note_id = await make_note(user_a, project, rule_text)

        bound = await c.put(
            "/methods/source",
            headers=_headers(user_a_jwt, user_a.org),
            json={"project_id": str(project)},
        )
        assert bound.status_code == 200, bound.text

        marked = await c.put(
            "/methods/source/note-role",
            headers=_headers(user_a_jwt, user_a.org),
            json={"note_id": str(note_id), "role": "rules"},
        )
        assert marked.status_code == 200, marked.text

        # Build candidate directly from Mycelium notes (zero git, zero tarball).
        built = await c.post(
            "/methods/build",
            headers=_headers(user_a_jwt, user_a.org),
        )
        assert built.status_code == 201, built.text
        rel = built.json()

        # Review diff including server-computed context_budget and compiled units!
        diff_resp = await c.get(
            f"/methods/releases/{rel['id']}/diff",
            headers=_headers(user_a_jwt, user_a.org),
        )
        assert diff_resp.status_code == 200, diff_resp.text
        diff_body = diff_resp.json()
        assert diff_body["context_budget"] is not None
        assert len(diff_body["units"]) == 1
        assert rule_text in diff_body["units"][0]["after_text"]

        # Activate as human.
        act_resp = await c.post(
            "/methods/activate",
            headers=_headers(user_a_jwt, user_a.org),
            json={
                "release_id": rel["id"],
                "manifest_sha256": rel["manifest_sha256"],
                "replaces": None,
            },
        )
        assert act_resp.status_code == 200, act_resp.text
        activation_id = act_resp.json()["activation_id"]

        # Cross-user isolation: user B sees zero active releases!
        b_active = await c.get("/methods/active", headers=_headers(user_b_jwt, user_b.org))
        assert b_active.status_code == 200, b_active.text
        assert b_active.json()["release"] is None
        assert b_active.json()["why_none"] == "never_activated"

        # Device ceremony for User A's laptop credential.
        opened = (await c.post("/auth/device/authorize", json={"client": "methods_kit"})).json()
        approved = await c.post(
            "/auth/device/approve",
            headers=_headers(user_a_jwt, user_a.org),
            json={"user_code": opened["user_code"]},
        )
        assert approved.status_code == 204, approved.text
        machine = await c.post(
            "/methods/machines",
            json={"device_code": opened["device_code"], "machine": "user-laptop"},
        )
        assert machine.status_code == 201, machine.text
        machine_body = machine.json()
        machine_headers = {"Authorization": f"Bearer {machine_body['secret']}"}

        methods_store.write_credential(
            secret=machine_body["secret"],
            base_url="http://hub.test",
            machine_id=machine_body["machine_id"],
            machine="user-laptop",
            expires_at=machine_body["expires_at"],
        )

        # User B's manifest endpoint is isolated; User A's machine downloads User A's release.
        manifest_http = await c.get("/methods/manifest", headers=machine_headers)
        archive_http = await c.get("/methods/archive", headers=machine_headers)
        assert manifest_http.status_code == 200, manifest_http.text
        assert archive_http.status_code == 200, archive_http.text

        synced = _sync_against_responses(
            manifest_resp=Response(
                200, content=manifest_http.content, headers={"ETag": manifest_http.headers["ETag"]}
            ),
            archive_resp=Response(200, content=archive_http.content),
        )
        assert synced.outcome is methods_store.SyncOutcome.UPDATED
        assert doctor.check_methods_cache().status is doctor.Status.PASS

        # 4. Delivery: plain Level-0 note (zero config/markers) is always-on at SessionStart
        #    and is not re-delivered on subsequent tool calls.
        start_run = eng.run(
            (
                Event(
                    kind=EventKind.STARTED,
                    host=host.host_id,
                    host_event="SessionStart",
                    reader=Reader(session="clean-1"),
                    cwd=str(tmp_path),
                    carries=frozenset({OutputKind.START_CONTEXT, OutputKind.STEP_CONTEXT}),
                    cause=StartCause.STARTUP,
                ),
            ),
            host,
            copy=0,
        )
        assert start_run.outputs
        assert rule_text in start_run.outputs[0].text
        start_run.written()

        non_sql_run = eng.run(
            (
                Event(
                    kind=EventKind.CALLS_SETTLED,
                    host=host.host_id,
                    host_event="PostToolUse",
                    reader=Reader(session="clean-1"),
                    cwd=str(tmp_path),
                    carries=frozenset({OutputKind.STEP_CONTEXT}),
                    calls=(_StaticFileCall("/work/README.md"),),
                ),
            ),
            host,
            copy=None,
        )
        assert non_sql_run.outputs == ()
        non_sql_run.written()

        sql_run = eng.run(
            (
                Event(
                    kind=EventKind.CALLS_SETTLED,
                    host=host.host_id,
                    host_event="PostToolUse",
                    reader=Reader(session="clean-1"),
                    cwd=str(tmp_path),
                    carries=frozenset({OutputKind.STEP_CONTEXT}),
                    calls=(_StaticFileCall("/work/migrations/001_init.sql"),),
                ),
            ),
            host,
            copy=None,
        )
        assert sql_run.outputs == ()
        sql_run.written()

        # 5. User A stops their methods -> sync clears cache -> returns to empty behavior.
        stopped = await c.post(
            "/methods/stop",
            headers=_headers(user_a_jwt, user_a.org),
            json={"activation_id": activation_id},
        )
        assert stopped.status_code == 200, stopped.text
        stopped_manifest = await c.get("/methods/manifest", headers=machine_headers)
        assert stopped_manifest.status_code == 404
        sync_stopped = _sync_against_responses(
            manifest_resp=Response(404, content=stopped_manifest.content)
        )
        assert sync_stopped.outcome is methods_store.SyncOutcome.STOPPED
        assert methods_store.read_active().release_sha256 is None

        after_stop = eng.run(
            (
                Event(
                    kind=EventKind.CALLS_SETTLED,
                    host=host.host_id,
                    host_event="PostToolUse",
                    reader=Reader(session="clean-2"),
                    cwd=str(tmp_path),
                    carries=frozenset({OutputKind.STEP_CONTEXT}),
                    calls=(_StaticFileCall("/work/migrations/002_next.sql"),),
                ),
            ),
            host,
            copy=None,
        )
        assert after_stop.outputs == ()
        after_stop.written()
