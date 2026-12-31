"""Public schema-4 packager, leak detector, and clean Marco E2E test (task df180233)."""

from __future__ import annotations

import json
import re
import uuid
from pathlib import Path
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient, Client, MockTransport, Request, Response
from tests_methods import Who, lock_of, make_note, make_project
from typer.testing import CliRunner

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
from mycelium_cli import methods_pack, methods_store, plugin_state
from mycelium_cli.cmds import doctor
from mycelium_cli.deliverer import MethodsDeliverer
from mycelium_cli.main import app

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
# Assertion 2: Generic packager rejects invalid inputs cleanly
# ---------------------------------------------------------------------------


def test_generic_packager_rejects_bad_inputs(tmp_path: Path) -> None:
    lock = json.dumps({"format": 2, "project": "Studio", "files": {}}).encode()
    commit = "a" * 40

    # Invalid event name.
    bad_ev = tmp_path / "bad_ev"
    bad_ev.mkdir()
    (bad_ev / "r1.md").write_text(
        "---\nid: R-1\nname: Bad\nregister: studio\non: [not_an_event]\n---\nBody text here.\n"
    )
    with pytest.raises(methods_pack.PackError, match="unknown event"):
        methods_pack.pack_directory(bad_ev, lock_bytes=lock, version="1.0.0", commit=commit)

    # Malformed frontmatter.
    bad_fm = tmp_path / "bad_fm"
    bad_fm.mkdir()
    (bad_fm / "r1.md").write_text("no frontmatter at all\n")
    with pytest.raises(methods_pack.PackError, match="frontmatter"):
        methods_pack.pack_directory(bad_fm, lock_bytes=lock, version="1.0.0", commit=commit)

    # Symlink refused.
    bad_sym = tmp_path / "bad_sym"
    bad_sym.mkdir()
    target = tmp_path / "outside.md"
    target.write_text("---\nid: R-1\nname: Sym\nregister: studio\non: [started]\n---\nBody.\n")
    (bad_sym / "r1.md").symlink_to(target)
    with pytest.raises(methods_pack.PackError, match="symlink"):
        methods_pack.pack_directory(bad_sym, lock_bytes=lock, version="1.0.0", commit=commit)

    # Reserved bootstrap path refused.
    bad_res = tmp_path / "bad_res"
    (bad_res / "mycelium_cli").mkdir(parents=True)
    (bad_res / "mycelium_cli" / "x.md").write_text(
        "---\nid: R-1\nname: Res\nregister: studio\non: [started]\n---\nBody.\n"
    )
    with pytest.raises(methods_pack.PackError, match="reserved"):
        methods_pack.pack_directory(bad_res, lock_bytes=lock, version="1.0.0", commit=commit)

    # CLI pack command succeeds on valid rule.
    good = tmp_path / "good"
    good.mkdir()
    (good / "sql.md").write_text(
        "---\nid: sql-index-fk\nname: Index FKs\nregister: studio\nfacet: sql\n"
        "on: [calls_settled]\nglob: ['**/*.sql']\n---\n"
        "Add an explicit index for every new foreign key column.\n"
    )
    lock_file = tmp_path / "lock.json"
    lock_file.write_bytes(lock)
    out_tar = tmp_path / "release.tar.gz"
    res = CliRunner().invoke(
        app,
        [
            "--json",
            "methods",
            "pack",
            str(good),
            "--lock",
            str(lock_file),
            "--version",
            "1.0.0",
            "--commit",
            commit,
            "--out",
            str(out_tar),
        ],
    )
    assert res.exit_code == 0, res.output
    assert out_tar.is_file()
    info = json.loads(res.output)
    assert info["units"] == 1


# ---------------------------------------------------------------------------
# Assertion 3: Clean-account Marco E2E (zero handbook checkout/hooks/cache)
# ---------------------------------------------------------------------------


async def test_marco_clean_account_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mycelium_api.app import create_app

    home = tmp_path / "marco-home"
    home.mkdir()
    state = tmp_path / "marco-state"
    config = tmp_path / "marco-config"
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
        marco, marco_jwt = await _signup_http(c, "Studio")
        user_b, user_b_jwt = await _signup_http(c, "OtherWorkspace")

        # 1. Marco calls agent_setup and installs hooks idempotently (no CLAUDE.md written).
        setup_resp = await c.get(
            "/methods/agent-setup",
            params={"host": "claude_code"},
            headers=_headers(marco_jwt, marco.org),
        )
        assert setup_resp.status_code == 200, setup_resp.text
        assert setup_resp.json()["writes_global_instructions"] is False
        claude = ClaudeCodeHost()
        doc: dict[str, Any] = {}
        plugin_state.reconcile_hooks(doc, claude, str(fake_hook))
        plugin_state.write_settings_atomic(plugin_state.host_settings_path(claude), doc)
        assert not (home / ".claude" / "CLAUDE.md").exists()

        # 2. Zero active releases: healthy Marco state!
        assert doctor.check_methods_cache().status is doctor.Status.PASS
        eng = MethodsDeliverer()
        host = _NoNewsHost(claude)
        zero_run = eng.run(
            (
                Event(
                    kind=EventKind.STARTED,
                    host=host.host_id,
                    host_event="SessionStart",
                    reader=Reader(session="marco-0"),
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

        # 3. Marco creates Studio project and authors a conditional SQL rule note.
        project = await make_project(marco, "Studio")
        rule_text = "Add an explicit index for every new foreign key column."
        note_id = await make_note(marco, project, rule_text)
        lock = await lock_of(marco, {"notes/sql-rule.txt": note_id}, "Studio")
        lock_bytes = json.dumps(lock).encode("utf-8")

        # Export notes via REST.
        exported = await c.post(
            "/methods/export",
            params={"project_id": str(project)},
            headers={**_headers(marco_jwt, marco.org), "Content-Type": "application/json"},
            content=lock_bytes,
        )
        assert exported.status_code == 200, exported.text

        # Pack generic schema-4 release archive with conditional SQL facet.
        rules_dir = tmp_path / "marco-rules"
        rules_dir.mkdir()
        (rules_dir / "sql.md").write_text(
            "---\n"
            "id: sql-index-fk\n"
            "name: Indexed foreign keys\n"
            "register: studio\n"
            "facet: sql\n"
            "on: [calls_settled]\n"
            "glob: ['**/*.sql']\n"
            "---\n"
            f"{rule_text}\n"
        )
        packed = methods_pack.pack_directory(
            rules_dir,
            lock_bytes=lock_bytes,
            version="1.0.0",
            commit="b" * 40,
        )

        # Upload release via POST /methods/releases.
        built = await c.post(
            "/methods/releases",
            params={"project_id": str(project)},
            headers=_headers(marco_jwt, marco.org),
            files={"archive": ("marco.tar.gz", packed.archive_bytes, "application/gzip")},
        )
        assert built.status_code == 201, built.text
        rel = built.json()

        # Review diff including server-computed context_budget!
        diff_resp = await c.get(
            f"/methods/releases/{rel['id']}/diff",
            headers=_headers(marco_jwt, marco.org),
        )
        assert diff_resp.status_code == 200, diff_resp.text
        assert diff_resp.json()["context_budget"] is not None

        # Activate as human.
        act_resp = await c.post(
            "/methods/activate",
            headers=_headers(marco_jwt, marco.org),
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

        # Device ceremony for Marco's laptop credential.
        opened = (await c.post("/auth/device/authorize", json={"client": "methods_kit"})).json()
        approved = await c.post(
            "/auth/device/approve",
            headers=_headers(marco_jwt, marco.org),
            json={"user_code": opened["user_code"]},
        )
        assert approved.status_code == 204, approved.text
        machine = await c.post(
            "/methods/machines",
            json={"device_code": opened["device_code"], "machine": "marco-laptop"},
        )
        assert machine.status_code == 201, machine.text
        machine_body = machine.json()
        machine_headers = {"Authorization": f"Bearer {machine_body['secret']}"}

        methods_store.write_credential(
            secret=machine_body["secret"],
            base_url="http://hub.test",
            machine_id=machine_body["machine_id"],
            machine="marco-laptop",
            expires_at=machine_body["expires_at"],
        )

        # User B's manifest endpoint is isolated; Marco's machine downloads Marco's release.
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

        # 4. Delivery on matching .sql call vs non-matching README.md call!
        start_run = eng.run(
            (
                Event(
                    kind=EventKind.STARTED,
                    host=host.host_id,
                    host_event="SessionStart",
                    reader=Reader(session="marco-1"),
                    cwd=str(tmp_path),
                    carries=frozenset({OutputKind.START_CONTEXT, OutputKind.STEP_CONTEXT}),
                    cause=StartCause.STARTUP,
                ),
            ),
            host,
            copy=0,
        )
        assert start_run.outputs == ()
        start_run.written()

        non_sql_run = eng.run(
            (
                Event(
                    kind=EventKind.CALLS_SETTLED,
                    host=host.host_id,
                    host_event="PostToolUse",
                    reader=Reader(session="marco-1"),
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
                    reader=Reader(session="marco-1"),
                    cwd=str(tmp_path),
                    carries=frozenset({OutputKind.STEP_CONTEXT}),
                    calls=(_StaticFileCall("/work/migrations/001_init.sql"),),
                ),
            ),
            host,
            copy=None,
        )
        assert sql_run.outputs
        assert rule_text in sql_run.outputs[0].text
        assert "sql-index-fk" in sql_run.outputs[0].text
        sql_run.written()

        # 5. Marco stops his methods -> sync deletes local cache -> returns to base empty behavior.
        stopped = await c.post(
            "/methods/stop",
            headers=_headers(marco_jwt, marco.org),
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
                    reader=Reader(session="marco-2"),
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
