"""Tests for the schema-4 delivery engine, store, ledger, and CLI (task f6e49cfa)."""

from __future__ import annotations

import datetime as dt
import hashlib
import io
import json
import os
import subprocess
import sys
import tarfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import httpx
import pytest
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
from agent_harness_adapters.hosts.agy import AgyHost
from agent_harness_adapters.hosts.claude_code import ClaudeCodeHost
from agent_harness_adapters.records import Arrived, News, Seen, digest
from mycelium_cli import deliverer as deliverer_mod
from mycelium_cli import methods_ledger as ledger_mod
from mycelium_cli import methods_store as store
from mycelium_cli.deliverer import MethodsDeliverer
from mycelium_cli.main import app

INVENTED_BUNDLE = (
    Path(__file__).resolve().parents[2]
    / "core"
    / "tests"
    / "invented_methods"
    / "out"
    / "bundle.json"
)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _pack_release(
    files: Mapping[str, bytes | tuple[bytes, int]],
    *,
    version: str = "1.0.0",
    manifest_first: bool = True,
    extra_members: list[tuple[tarfile.TarInfo, bytes]] | None = None,
) -> tuple[bytes, str]:
    entries: dict[str, dict[str, Any]] = {}
    payloads: list[tuple[str, bytes, int]] = []
    for path, spec in sorted(files.items()):
        raw, mode = spec if isinstance(spec, tuple) else (spec, 0o644)
        entries[path] = {"sha256": _sha256(raw), "size": len(raw)}
        payloads.append((path, raw, mode))
    manifest_bytes = json.dumps({"version": version, "files": entries}, sort_keys=True).encode()
    manifest_sha = _sha256(manifest_bytes)

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        if manifest_first:
            info = tarfile.TarInfo("manifest.json")
            info.size, info.mode = len(manifest_bytes), 0o644
            tar.addfile(info, io.BytesIO(manifest_bytes))
        for path, raw, mode in payloads:
            info = tarfile.TarInfo(path)
            info.size, info.mode = len(raw), mode
            tar.addfile(info, io.BytesIO(raw))
        if not manifest_first:
            info = tarfile.TarInfo("manifest.json")
            info.size, info.mode = len(manifest_bytes), 0o644
            tar.addfile(info, io.BytesIO(manifest_bytes))
        for info, raw in extra_members or []:
            tar.addfile(info, io.BytesIO(raw))
    return buf.getvalue(), manifest_sha


def _invented_bytes() -> bytes:
    return INVENTED_BUNDLE.read_bytes()


def _default_routing() -> dict[str, Any]:
    return {
        "default_tags": ["register:bakery"],
        "path_globs": {"**/*.oven": ["facet:oven"]},
    }


def _activate_invented(
    *,
    version: str = "1.0.0",
    routing: dict[str, Any] | None = None,
    extra: Mapping[str, bytes | tuple[bytes, int]] | None = None,
    rebuild_fn: Any = None,
) -> store.ActiveRelease:
    files: dict[str, bytes | tuple[bytes, int]] = {
        "bundle.json": _invented_bytes(),
        "routing.json": json.dumps(routing or _default_routing()).encode(),
    }
    if extra:
        files.update(extra)
    archive, sha = _pack_release(files, version=version)
    return store.activate_release(archive, sha, rebuild_fn=rebuild_fn)


@pytest.fixture
def isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    state = tmp_path / "state"
    config = tmp_path / "config"
    monkeypatch.setenv("MYCELIUM_STATE_DIR", str(state))
    monkeypatch.setenv("MYCELIUM_CONFIG_DIR", str(config))
    return tmp_path


class _FakeNewsHost:
    """Thin wrapper over a real adapter that lets tests inject ``host.news()``."""

    def __init__(self, inner: Any, news: News | None = None) -> None:
        self._inner = inner
        self.host_id = inner.host_id
        self.delivery = inner.delivery
        self._news = news

    def news(self, event: Event, since: int | None) -> News | None:
        return self._news


def _started_event(
    host: Any,
    session: str = "s1",
    *,
    agent: str | None = None,
    cause: StartCause = StartCause.STARTUP,
    cwd: str = "/work",
) -> Event:
    return Event(
        kind=EventKind.STARTED,
        host=host.host_id,
        host_event="SessionStart",
        reader=Reader(session=session, agent=agent),
        cwd=cwd,
        carries=frozenset({OutputKind.START_CONTEXT, OutputKind.STEP_CONTEXT}),
        cause=cause,
    )


def test_offline_delivers_last_approved_release_without_network(
    isolated: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _activate_invented()
    store.write_credential(
        secret="m_secret",
        base_url="http://127.0.0.1:9",
        machine_id="mid-1",
        machine="laptop",
        expires_at=(dt.datetime.now(dt.UTC) + dt.timedelta(days=60)).isoformat(),
    )

    orig_client = httpx.Client

    def _boom(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("delivery run must never touch the network")

    monkeypatch.setattr(httpx, "Client", _boom)

    eng = MethodsDeliverer()
    host = _FakeNewsHost(ClaudeCodeHost(), news=None)
    run = eng.run((_started_event(host),), host, copy=0)
    assert run.outputs
    assert any("bakery" in o.text.lower() or o.text.strip() for o in run.outputs)
    run.written()

    monkeypatch.setattr(httpx, "Client", orig_client)

    # Hub unreachable on sync preserves the verified offline cache (prose + scripts allowed).
    def _offline_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("network cut", request=request)

    with httpx.Client(
        base_url="http://hub.test", transport=httpx.MockTransport(_offline_handler)
    ) as client:
        res = store.sync_from_hub(client=client)
    assert res.outcome is store.SyncOutcome.NETWORK_ERROR
    active = store.read_active()
    assert active.status == "verified"
    assert active.allows_prose is True
    assert active.allows_scripts is False


def test_once_per_reader_compaction_clear_and_resume(isolated: Path) -> None:
    _activate_invented()
    eng = MethodsDeliverer()
    host = _FakeNewsHost(ClaudeCodeHost(), news=None)

    root_start = _started_event(host, session="s1", agent=None, cause=StartCause.STARTUP)
    sub_start = _started_event(host, session="s1", agent="sub-a", cause=StartCause.STARTUP)

    r1 = eng.run((root_start,), host, copy=0)
    assert r1.outputs
    r1.written()
    root_text = r1.outputs[0].text

    # Repeating the same reader does not re-deliver (already held).
    r1_dup = eng.run(
        (_started_event(host, session="s1", agent=None, cause=StartCause.RESUME),),
        host,
        copy=0,
    )
    assert not r1_dup.outputs
    r1_dup.written()

    # Subagent gets its own independent delivery.
    s1 = eng.run((sub_start,), host, copy=0)
    assert s1.outputs
    s1.written()

    # Subagent compaction re-owes ONLY sub-a, never the root session.
    s_compact = eng.run(
        (_started_event(host, session="s1", agent="sub-a", cause=StartCause.COMPACTION),),
        host,
        copy=0,
    )
    assert s_compact.outputs
    s_compact.written()

    r_after = eng.run(
        (_started_event(host, session="s1", agent=None, cause=StartCause.RESUME),),
        host,
        copy=0,
    )
    assert not r_after.outputs
    r_after.written()

    # Root clear re-owes the root reader.
    r_clear = eng.run(
        (_started_event(host, session="s1", agent=None, cause=StartCause.CLEAR),),
        host,
        copy=0,
    )
    assert r_clear.outputs
    assert r_clear.outputs[0].text == root_text
    r_clear.written()


def test_claude_code_and_agy_deliver_same_units(isolated: Path) -> None:
    _activate_invented()
    eng = MethodsDeliverer()

    cc = _FakeNewsHost(ClaudeCodeHost(), news=None)
    ag = _FakeNewsHost(AgyHost(), news=None)

    cc_run = eng.run((_started_event(cc, session="cc-1"),), cc, copy=0)
    ag_run = eng.run((_started_event(ag, session="ag-1"),), ag, copy=0)
    assert cc_run.outputs and ag_run.outputs
    assert cc_run.outputs[0].text == ag_run.outputs[0].text
    cc_run.written()
    ag_run.written()


def test_rebuild_mismatch_refuses_activation_and_keeps_previous(isolated: Path) -> None:
    first = _activate_invented(version="1.0.0")

    bad_archive, bad_sha = _pack_release({"bundle.json": _invented_bytes()}, version="2.0.0")
    with pytest.raises(store.RebuildMismatchError):
        store.activate_release(bad_archive, bad_sha, rebuild_fn=lambda _dir: b'{"tampered": true}')

    active = store.read_active()
    assert active.release_sha256 == first.release_sha256
    assert active.status == "verified"
    assert "rebuild_mismatch" in store.read_health()["faults"]

    # Release-supplied rebuild_script is never executed (pure-data releases).
    marker = isolated / "should_not_exist"
    evil_script = f"open({str(marker)!r}, 'w').write('ran')\n".encode()
    meta = json.dumps({"rebuild_script": "evil.py"}).encode()
    pure_arch, pure_sha = _pack_release(
        {"bundle.json": _invented_bytes(), "release.json": meta, "evil.py": (evil_script, 0o755)},
        version="2.0.1",
    )
    store.activate_release(pure_arch, pure_sha)
    assert not marker.exists()


def test_interrupted_run_recovery_unrecorded_calls_and_receipts(isolated: Path) -> None:
    _activate_invented()
    eng = MethodsDeliverer()
    host = _FakeNewsHost(ClaudeCodeHost(), news=None)
    reader = Reader(session="crash-1")

    # Start and intentionally do NOT call written() (simulating kill after Phase 1 intent).
    r1 = eng.run((_started_event(host, session="crash-1"),), host, copy=0)
    assert r1.outputs
    assert "BKR-01" in r1.outputs[0].text and "BKR-02" in r1.outputs[0].text

    # Next event has no Arrived receipt -> recovers, re-owes units, emits fault line.
    seen_call = Call("Read", ToolKind.READ, "call-42", {"file_path": "/w/a.oven"})
    news = News(read_to=12, facts=(Seen(seen_call),))
    host2 = _FakeNewsHost(ClaudeCodeHost(), news=news)
    r2 = eng.run(
        (_started_event(host2, session="crash-1", cause=StartCause.RESUME),), host2, copy=0
    )
    assert r2.outputs
    combined = "\n".join(o.text for o in r2.outputs)
    assert ledger_mod.FAULT_LINE in combined
    assert "BKR-01" in combined and "BKR-02" in combined
    assert "interrupted_run" in store.read_health()["faults"]
    r2.written()

    # Before receipt arrives, ledger stays sent (delivered_at is None).
    ledger_before = ledger_mod.load_ledger(reader)
    assert len(ledger_before["sent_log"]) == 1
    assert ledger_before["sent_log"][0]["delivered_at"] is None

    # Once host.news() reports Arrived(digest), ledger promotes to delivered.
    emitted_digest = digest(r2.outputs[0].text)
    news_arrived = News(
        read_to=25, facts=(Arrived(r2.outputs[0].kind, emitted_digest, len(r2.outputs[0].text)),)
    )
    host3 = _FakeNewsHost(ClaudeCodeHost(), news=news_arrived)
    r3 = eng.run(
        (_started_event(host3, session="crash-1", cause=StartCause.RESUME),), host3, copy=0
    )
    r3.written()

    ledger_after = ledger_mod.load_ledger(reader)
    assert ledger_after["sent_log"][0]["delivered_at"] is not None

    # Compare two releases using ledger records.
    active_sha = store.read_active().release_sha256 or ""
    diff = ledger_mod.compare_releases(active_sha, "0" * 64)
    assert diff["release_a"]["sent_count"] == 1
    assert diff["release_a"]["delivered_count"] == 1
    assert diff["release_b"]["sent_count"] == 0


def test_real_subprocess_sigkill_at_all_three_crash_boundaries(isolated: Path) -> None:
    _activate_invented()
    script = """
from agent_harness_adapters.delivery import Event, EventKind, OutputKind, Reader, StartCause
from agent_harness_adapters.hosts.claude_code import ClaudeCodeHost
from mycelium_cli.deliverer import DELIVERER

host = ClaudeCodeHost()
ev = Event(
    kind=EventKind.STARTED,
    host=host.host_id,
    host_event="SessionStart",
    reader=Reader(session="sigkill-s"),
    cwd="/work",
    carries=frozenset({OutputKind.START_CONTEXT, OutputKind.STEP_CONTEXT}),
    cause=StartCause.STARTUP,
)
run = DELIVERER.run((ev,), host, copy=0)
run.written()
"""
    reader = Reader(session="sigkill-s")
    for point in ("before_ledger", "after_intent", "mid_delivery"):
        env = dict(os.environ)
        env["MYCELIUM_METHODS_CRASH_POINT"] = point
        env["MYCELIUM_STATE_DIR"] = str(isolated / "state")
        env["MYCELIUM_CONFIG_DIR"] = str(isolated / "config")
        proc = subprocess.run(  # noqa: S603
            [sys.executable, "-c", script],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert proc.returncode < 0  # killed by SIGKILL
        ledger = ledger_mod.load_ledger(reader)
        if point == "before_ledger":
            assert ledger["active_run"] is None
            assert ledger["sent_log"] == []
        else:
            # Phase 1 wrote durable intent; recovery on next run re-owes cleanly.
            assert ledger["active_run"] is not None
            eng = MethodsDeliverer()
            host = _FakeNewsHost(ClaudeCodeHost(), news=None)
            rec = eng.run(
                (_started_event(host, session="sigkill-s", cause=StartCause.RESUME),), host, copy=0
            )
            assert rec.outputs
            assert ledger_mod.FAULT_LINE in rec.outputs[0].text
            rec.written()
            assert ledger_mod.load_ledger(reader)["active_run"] is None


def test_credential_expiry_401_malformed_no_release_and_withdrawal(isolated: Path) -> None:
    base_ts = dt.datetime(2026, 12, 31, 12, 0, tzinfo=dt.UTC)
    now_ts = base_ts.timestamp()

    def _cred(days: int) -> dict[str, Any]:
        return {"expires_at": (base_ts + dt.timedelta(days=days)).isoformat()}

    # 14-day boundary: 15d -> None, 14d -> warn, 1d -> warn, -1d -> warn.
    assert store.credential_expiry_warning(_cred(15), now_ts=now_ts) is None
    assert store.credential_expiry_warning(_cred(14), now_ts=now_ts) is not None
    assert store.credential_expiry_warning(_cred(1), now_ts=now_ts) is not None
    assert "expired" in (store.credential_expiry_warning(_cred(-1), now_ts=now_ts) or "").lower()

    active = _activate_invented()
    store.write_credential(
        secret="tok",
        base_url="http://hub.test",
        machine_id="m1",
        machine="laptop",
        expires_at=(base_ts + dt.timedelta(days=10)).isoformat(),
    )

    # 401 -> unverified_since preserved, prose allowed, scripts refused.
    def _unauth(req: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"code": "auth.invalid"})

    with httpx.Client(base_url="http://hub.test", transport=httpx.MockTransport(_unauth)) as c:
        res = store.sync_from_hub(client=c, now_ts=now_ts)
    assert res.outcome is store.SyncOutcome.UNAUTHORIZED
    st = store.read_active()
    assert st.status == "unverified"
    assert st.allows_prose is True
    assert st.allows_scripts is False
    notice = store.unverified_notice(st) or ""
    assert "unverified since" in notice.lower() and "mycelium auth login" in notice

    # Malformed response keeps previous cache intact.
    def _malformed(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"{not-json")

    with httpx.Client(base_url="http://hub.test", transport=httpx.MockTransport(_malformed)) as c:
        res = store.sync_from_hub(client=c, now_ts=now_ts)
    assert res.outcome is store.SyncOutcome.MALFORMED_RESPONSE
    assert store.read_active().release_sha256 == active.release_sha256

    # Explicit withdrawal discards cache completely (neither prose nor scripts allowed).
    def _withdrawn(req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            404, json={"code": "methods.none_active", "params": {"reason": "withdrawn"}}
        )

    with httpx.Client(base_url="http://hub.test", transport=httpx.MockTransport(_withdrawn)) as c:
        res = store.sync_from_hub(client=c, now_ts=now_ts)
    assert res.outcome is store.SyncOutcome.WITHDRAWN
    assert store.read_active().release_sha256 is None
    assert store.read_active().allows_prose is False
    assert store.read_active().allows_scripts is False
    assert not os.path.isdir(store.release_dir(active.release_sha256 or ""))

    # Explicit stop discards cache too.
    second = _activate_invented(version="1.1.0")

    def _stopped(req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            404, json={"code": "methods.none_active", "params": {"reason": "stopped"}}
        )

    with httpx.Client(base_url="http://hub.test", transport=httpx.MockTransport(_stopped)) as c:
        res = store.sync_from_hub(client=c, now_ts=now_ts)
    assert res.outcome is store.SyncOutcome.STOPPED
    assert store.read_active().allows_prose is False
    assert not os.path.isdir(store.release_dir(second.release_sha256 or ""))


def test_zero_active_release_and_schema_mismatch_fail_open(isolated: Path) -> None:
    # Clean-account path: zero active releases, clean empty output.
    eng = MethodsDeliverer()
    host = _FakeNewsHost(ClaudeCodeHost(), news=None)
    run = eng.run((_started_event(host, session="clean-1"),), host, copy=0)
    assert run.outputs == ()
    run.written()

    # Unsupported schema version (99) is refused cleanly and recorded in health.json.
    bad_bundle = json.dumps({"schema": 99}).encode()
    arch, sha = _pack_release({"bundle.json": bad_bundle})
    with pytest.raises(store.SchemaMismatchError):
        store.activate_release(arch, sha)
    assert "schema_mismatch" in store.read_health()["faults"]


@pytest.mark.parametrize(
    "bad_path",
    [
        ".claude/settings.json",
        ".codex/hooks.json",
        ".gemini/config/hooks.json",
        ".config/mycelium/credentials.toml",
        ".local/state/mycelium/state.json",
        "mycelium_cli/deliverer.py",
        "agent_harness_adapters/evaluator.py",
        "MYCELIUM_CLI/deliverer.py",
        "../escape.txt",
        "/etc/passwd",
    ],
)
def test_trusted_kit_boundary_refuses_reserved_and_escape_paths(
    isolated: Path, bad_path: str
) -> None:
    arch, sha = _pack_release({"bundle.json": _invented_bytes(), bad_path: b"x"})
    with pytest.raises(store.BootstrapBoundaryError):
        store.activate_release(arch, sha)
    assert store.read_active().release_sha256 is None


def test_trusted_kit_boundary_refuses_symlink_member(isolated: Path) -> None:
    link = tarfile.TarInfo("evil_link")
    link.type = tarfile.SYMTYPE
    link.linkname = "/etc/passwd"
    arch, sha = _pack_release({"bundle.json": _invented_bytes()}, extra_members=[(link, b"")])
    with pytest.raises(store.BootstrapBoundaryError):
        store.activate_release(arch, sha)


def test_methods_cli_status_and_ask(isolated: Path) -> None:
    _activate_invented(version="1.2.3")
    runner = CliRunner()
    res_status = runner.invoke(app, ["--json", "methods", "status"])
    assert res_status.exit_code == 0, res_status.output
    data = json.loads(res_status.output)
    assert data["active"]["status"] == "verified"
    assert data["active"]["version"] == "1.2.3"
    assert data["allows_prose"] is True

    res_ask = runner.invoke(
        app, ["--json", "methods", "ask", "--registers", "bakery", "--facets", "oven,dough"]
    )
    assert res_ask.exit_code == 0, res_ask.output
    assert json.loads(res_ask.output) == {
        "registers": ["bakery"],
        "facets": ["oven", "dough"],
        "stacks": [],
    }


def test_deliverer_exports_protocol_instance() -> None:
    assert isinstance(deliverer_mod.DELIVERER, MethodsDeliverer)


def test_unsatisfied_path_glob_tags_do_not_record_evaluator_refused(
    isolated: Path, tmp_path: Path
) -> None:
    # No default_tags and no marker in plain_dir: touching *.oven must not raise
    # evaluator_refused ("facet:oven needs one of register:bakery").
    _activate_invented(
        routing={
            "project_markers": {".bake": ["register:bakery"]},
            "path_globs": {"**/*.oven": ["facet:oven"]},
        }
    )
    plain_dir = tmp_path / "plain"
    plain_dir.mkdir()
    oven_file = plain_dir / "bread.oven"
    oven_file.write_text("hot")

    from agent_harness_adapters.files import Touched, TouchedFile

    eng = MethodsDeliverer()
    host = _FakeNewsHost(ClaudeCodeHost(), news=None)
    start = _started_event(host, session="no-marker", cwd=str(plain_dir))
    r_start = eng.run((start,), host, copy=0)
    r_start.written()

    call = Call(
        "Read",
        ToolKind.READ,
        "c-oven-1",
        {"file_path": str(oven_file)},
        find_files=lambda: Touched((TouchedFile(str(oven_file), written=False),)),
    )
    ev_call = Event(
        kind=EventKind.CALLS_SETTLED,
        host=host.host_id,
        host_event="PostToolUse",
        reader=Reader(session="no-marker"),
        cwd=str(plain_dir),
        carries=frozenset({OutputKind.STEP_CONTEXT}),
        calls=(call,),
    )
    r_call = eng.run((ev_call,), host, copy=0)
    assert not r_call.outputs
    r_call.written()
    assert "evaluator_refused" not in store.read_health()["faults"]


def test_project_marker_sets_given_how_and_enables_matching_facets(
    isolated: Path, tmp_path: Path
) -> None:
    bundle_dict = json.loads(_invented_bytes().decode("utf-8"))
    bundle_dict["given"]["how"] = "how the project is governed"
    from agent_harness_adapters.evaluator import Bundle
    from agent_harness_adapters.files import Touched, TouchedFile

    routing = {
        "project_markers": {".bake": ["register:bakery"]},
        "path_globs": {"**/*.oven": ["facet:oven"]},
    }
    marked_dir = tmp_path / "bakery-repo"
    marked_dir.mkdir()
    (marked_dir / ".bake").write_text("")
    oven_file = marked_dir / "loaf.oven"
    oven_file.write_text("warm")

    bundle = Bundle(bundle_dict)
    host = _FakeNewsHost(ClaudeCodeHost(), news=None)
    start = _started_event(host, session="marked-1", cwd=str(marked_dir))
    add_tags, _facts, given = deliverer_mod._tags_from_routing(routing, bundle, (start,))
    assert "register:bakery" in add_tags
    assert given["how"] == f".bake in {marked_dir}"

    # End-to-end: marker activates register:bakery so a subsequent *.oven touch delivers cleanly.
    arch, sha = _pack_release(
        {
            "bundle.json": json.dumps(bundle_dict).encode("utf-8"),
            "routing.json": json.dumps(routing).encode("utf-8"),
        },
        version="1.0.1",
    )
    store.activate_release(arch, sha)
    eng = MethodsDeliverer()
    r_start = eng.run((start,), host, copy=0)
    assert r_start.outputs
    r_start.written()

    call = Call(
        "Read",
        ToolKind.READ,
        "c-oven-2",
        {"file_path": str(oven_file)},
        find_files=lambda: Touched((TouchedFile(str(oven_file), written=False),)),
    )
    ev_call = Event(
        kind=EventKind.CALLS_SETTLED,
        host=host.host_id,
        host_event="PostToolUse",
        reader=Reader(session="marked-1"),
        cwd=str(marked_dir),
        carries=frozenset({OutputKind.STEP_CONTEXT}),
        calls=(call,),
    )
    r_call = eng.run((ev_call,), host, copy=0)
    assert r_call.outputs
    assert "BKR-03" in r_call.outputs[0].text
    r_call.written()
    assert "evaluator_refused" not in store.read_health()["faults"]


def test_edit_globs_require_written_flag(isolated: Path, tmp_path: Path) -> None:
    from agent_harness_adapters.files import Touched, TouchedFile

    _activate_invented(
        routing={
            "default_tags": ["register:bakery"],
            "edit_globs": {"**/*.oven": ["facet:oven"]},
        }
    )
    oven_file = tmp_path / "bun.oven"
    oven_file.write_text("warm")
    eng = MethodsDeliverer()
    host = _FakeNewsHost(ClaudeCodeHost(), news=None)
    r_start = eng.run((_started_event(host, session="edit-only", cwd=str(tmp_path)),), host, copy=0)
    r_start.written()

    # Read (written=False) does NOT trigger edit_globs.
    read_call = Call(
        "Read",
        ToolKind.READ,
        "c-r",
        {"file_path": str(oven_file)},
        find_files=lambda: Touched((TouchedFile(str(oven_file), written=False),)),
    )
    ev_r = Event(
        kind=EventKind.CALLS_SETTLED,
        host=host.host_id,
        host_event="PostToolUse",
        reader=Reader(session="edit-only"),
        cwd=str(tmp_path),
        carries=frozenset({OutputKind.STEP_CONTEXT}),
        calls=(read_call,),
    )
    r_read = eng.run((ev_r,), host, copy=0)
    assert not r_read.outputs
    r_read.written()

    # Write (written=True) DOES trigger edit_globs and delivers BKR-03.
    write_call = Call(
        "Write",
        ToolKind.WRITE,
        "c-w",
        {"file_path": str(oven_file)},
        find_files=lambda: Touched((TouchedFile(str(oven_file), written=True),)),
    )
    ev_w = Event(
        kind=EventKind.CALLS_SETTLED,
        host=host.host_id,
        host_event="PostToolUse",
        reader=Reader(session="edit-only"),
        cwd=str(tmp_path),
        carries=frozenset({OutputKind.STEP_CONTEXT}),
        calls=(write_call,),
    )
    r_write = eng.run((ev_w,), host, copy=0)
    assert r_write.outputs and "BKR-03" in r_write.outputs[0].text
    r_write.written()


def test_marker_register_line_prompt_phrases_brief_and_offline_cli(
    isolated: Path, tmp_path: Path
) -> None:
    from agent_harness_adapters.compiler import SourceNote, SourcePart, compile_source

    body_cfg = (
        "## software\n\n- **surface**: caller-facing\n\n"
        "marker: .seh register:software\n"
        "trigger: adversarial confront*, verify\n"
        "require_delegation_brief: true\n"
        "private_ids: true\n"
    )
    rid = "ZZ" + "-01"
    body_rules = (
        f"### {rid}: Check outputs\n\n"
        "**Rule.** MUST check outputs.\n\n"
        "**Decided by.** Full rationale text kept offline.\n"
    )
    notes = [
        SourceNote("cfg", "Config", "config", (SourcePart("c1", 1, body_cfg, "0" * 64),)),
        SourceNote("r1", "Rules", "rules", (SourcePart("r1", 1, body_rules, "0" * 64),)),
    ]
    compiled = compile_source(notes)
    files: dict[str, bytes] = {
        "bundle.json": json.dumps(compiled.bundle).encode("utf-8"),
        "routing.json": json.dumps(compiled.routing).encode("utf-8"),
        **compiled.source_files,
    }
    arch, sha = _pack_release(files, version="r1")
    store.activate_release(arch, sha)

    # Marker file with explicit `register:` line.
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / ".seh").write_text("register: software\n")

    eng = MethodsDeliverer()
    host = _FakeNewsHost(ClaudeCodeHost(), news=None)
    r_start = eng.run((_started_event(host, session="full-1", cwd=str(proj)),), host, copy=0)
    assert r_start.outputs and ".seh in" in r_start.outputs[0].text
    r_start.written()

    # Prompt phrase trigger fires once and deduplicates repeated AGY-style re-fires.
    ev_p = Event(
        kind=EventKind.PROMPTED,
        host=host.host_id,
        host_event="UserPromptSubmit",
        reader=Reader(session="full-1"),
        cwd=str(proj),
        carries=frozenset({OutputKind.STEP_CONTEXT}),
        said="Confronta le opzioni per favore",
    )
    rp1 = eng.run((ev_p,), host, copy=0)
    assert rp1.outputs and "evidence" in rp1.outputs[0].text.lower()
    rp1.written()
    rp2 = eng.run((ev_p,), host, copy=0)
    assert not rp2.outputs
    rp2.written()

    # Delegation brief check refuses missing line on CALL_ASKED.
    bad_del = Call("Agent", ToolKind.DELEGATE, "d-1", {"prompt": "Do this task please"})
    ev_d = Event(
        kind=EventKind.CALL_ASKED,
        host=host.host_id,
        host_event="PreToolUse",
        reader=Reader(session="full-1"),
        cwd=str(proj),
        carries=frozenset({OutputKind.REFUSE_CALL}),
        calls=(bad_del,),
    )
    rd = eng.run((ev_d,), host, copy=0)
    assert rd.outputs and rd.outputs[0].kind is OutputKind.REFUSE_CALL
    rd.written()

    # Offline CLI commands: `methods why` and `methods rules`.
    runner = CliRunner()
    res_why = runner.invoke(app, ["methods", "why", rid])
    assert res_why.exit_code == 0, res_why.output
    assert "Full rationale text kept offline." in res_why.output

    res_rules = runner.invoke(app, ["methods", "rules", "--register", "software"])
    assert res_rules.exit_code == 0, res_rules.output
    assert rid in res_rules.output


def _compile_large_release(
    *,
    num_rules: int,
    rule_size: int,
    facet_name: str = "auth",
    glob_pattern: str = "*.py",
    version: str = "1.0.0",
) -> tuple[bytes, str]:
    from agent_harness_adapters.compiler import SourceNote, SourcePart, compile_source

    body_lines = []
    for idx in range(1, num_rules + 1):
        rid = f"rule-{idx:02d}"
        unit_phrase = "follow this concrete invariant. "
        repeats = max(1, (rule_size // len(unit_phrase)) + 2)
        prose = f"Requirement {idx:02d}: " + (unit_phrase * repeats)
        prose = prose[:rule_size].strip()
        body_lines.append(
            f"### {rid}: Rule {idx:02d}\n\n**Rule.** {prose}\n\n**Binds.** {facet_name}\n"
        )
    notes = (
        SourceNote(
            note_id="c1",
            title="Facets",
            role="config",
            path_hint="facets.md",
            parts=(
                SourcePart(
                    id="cp1",
                    version=1,
                    body=f"## software\n\n- **{facet_name}**: sample facet\n",
                    sha256="a",
                ),
            ),
        ),
        SourceNote(
            note_id="c2",
            title="Paths",
            role="config",
            path_hint="paths.txt",
            parts=(
                SourcePart(
                    id="cp2",
                    version=1,
                    body=f"{glob_pattern} facet:{facet_name}\n",
                    sha256="b",
                ),
            ),
        ),
        SourceNote(
            note_id="c3",
            title="Options",
            role="config",
            parts=(
                SourcePart(
                    id="cp3",
                    version=1,
                    body="register: software\nmarker: .marker register:software\n",
                    sha256="c",
                ),
            ),
        ),
        SourceNote(
            note_id="r1",
            title="Rules",
            role="rules",
            parts=(
                SourcePart(
                    id="rp1",
                    version=1,
                    body="\n".join(body_lines),
                    sha256="d",
                ),
            ),
        ),
    )
    compiled = compile_source(notes)
    files: dict[str, bytes | tuple[bytes, int]] = {
        "bundle.json": json.dumps(compiled.bundle).encode("utf-8"),
        "routing.json": json.dumps(compiled.routing).encode("utf-8"),
        **compiled.source_files,
    }
    return _pack_release(files, version=version)


def test_notices_plus_full_step_context_never_exceeds_host_limit(
    isolated: Path, tmp_path: Path
) -> None:
    arch, sha = _compile_large_release(num_rules=20, rule_size=500)
    store.activate_release(arch, sha)
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / ".marker").write_text("register: software\n")
    py_file = proj / "app.py"
    py_file.write_text("x = 1\n")

    claude = ClaudeCodeHost()
    host = _FakeNewsHost(claude, news=None)
    eng = MethodsDeliverer()

    r_start = eng.run((_started_event(host, session="lim-notice", cwd=str(proj)),), host, copy=0)
    assert claude.answer(_started_event(host, session="lim-notice", cwd=str(proj)), r_start.outputs)
    r_start.written()

    reader = Reader(session="lim-notice")
    with ledger_mod.lock_reader(reader):
        led = ledger_mod.load_ledger(reader)
        led["fault_notice"] = "Previous engine run notice. " * 40
        ledger_mod.save_ledger(reader, led)

    from agent_harness_adapters.files import Touched, TouchedFile

    ev_call = Event(
        kind=EventKind.CALLS_SETTLED,
        host=host.host_id,
        host_event="PostToolBatch",
        reader=reader,
        cwd=str(proj),
        carries=frozenset({OutputKind.STEP_CONTEXT}),
        calls=(
            Call(
                "Read",
                ToolKind.READ,
                "c-1",
                {"file_path": str(py_file)},
                find_files=lambda: Touched((TouchedFile(str(py_file), written=False),)),
            ),
        ),
    )
    r_call = eng.run((ev_call,), host, copy=None)
    assert r_call.outputs
    assert "rule-01" in r_call.outputs[0].text
    assert len(r_call.outputs[0].text) <= 10_000
    assert claude.answer(ev_call, r_call.outputs) is not None
    r_call.written()


def test_multiple_events_do_not_merge_past_host_limit_and_preserve_owed_units(
    isolated: Path, tmp_path: Path
) -> None:
    from agent_harness_adapters.files import Touched, TouchedFile
    from agent_harness_adapters.records import Seen

    arch, sha = _compile_large_release(num_rules=35, rule_size=500)
    store.activate_release(arch, sha)
    proj = tmp_path / "proj-multi"
    proj.mkdir()
    (proj / ".marker").write_text("register: software\n")
    py_a = proj / "a.py"
    py_b = proj / "b.py"
    py_a.write_text("a = 1\n")
    py_b.write_text("b = 2\n")

    claude = ClaudeCodeHost()
    reader = Reader(session="lim-multi")
    base_host = _FakeNewsHost(claude, news=None)
    eng = MethodsDeliverer()

    r_start = eng.run(
        (_started_event(base_host, session="lim-multi", cwd=str(proj)),), base_host, copy=0
    )
    r_start.written()

    recovered = Call(
        "Read",
        ToolKind.READ,
        "rec-1",
        {"file_path": str(py_a)},
        find_files=lambda: Touched((TouchedFile(str(py_a), written=False),)),
    )
    news_host = _FakeNewsHost(claude, news=News(read_to=1, facts=(Seen(call=recovered),)))
    ev_call = Event(
        kind=EventKind.CALLS_SETTLED,
        host=news_host.host_id,
        host_event="PostToolBatch",
        reader=reader,
        cwd=str(proj),
        carries=frozenset({OutputKind.STEP_CONTEXT}),
        calls=(
            Call(
                "Read",
                ToolKind.READ,
                "cur-1",
                {"file_path": str(py_b)},
                find_files=lambda: Touched((TouchedFile(str(py_b), written=False),)),
            ),
        ),
    )
    r1 = eng.run((ev_call,), news_host, copy=None)
    assert r1.outputs
    assert len(r1.outputs[0].text) <= 10_000
    assert claude.answer(ev_call, r1.outputs) is not None
    r1.written()

    # Remaining units stay owed and arrive cleanly on the next step.
    r2 = eng.run((ev_call,), base_host, copy=None)
    assert r2.outputs
    assert len(r2.outputs[0].text) <= 10_000
    assert claude.answer(ev_call, r2.outputs) is not None
    assert "rule-35" in r2.outputs[0].text or "rule-20" in r2.outputs[0].text
    r2.written()


def test_multicopy_session_start_splits_across_copies_without_overflow(
    isolated: Path, tmp_path: Path
) -> None:
    from agent_harness_adapters.compiler import SourceNote, SourcePart, compile_source

    body_lines = []
    for idx in range(1, 31):
        rid = f"base-{idx:02d}"
        prose = f"Always-on invariant {idx:02d}: " + ("keep state strictly consistent. " * 14)
        body_lines.append(f"### {rid}: Base {idx:02d}\n\n**Rule.** {prose[:480]}\n")
    notes = (
        SourceNote(
            note_id="c1",
            title="Options",
            role="config",
            parts=(
                SourcePart(
                    id="cp1",
                    version=1,
                    body="register: software\nmarker: .marker register:software\n",
                    sha256="a",
                ),
            ),
        ),
        SourceNote(
            note_id="r1",
            title="Rules",
            role="rules",
            parts=(SourcePart(id="rp1", version=1, body="\n".join(body_lines), sha256="b"),),
        ),
    )
    compiled = compile_source(notes)
    arch, sha = _pack_release(
        {
            "bundle.json": json.dumps(compiled.bundle).encode("utf-8"),
            "routing.json": json.dumps(compiled.routing).encode("utf-8"),
            **compiled.source_files,
        },
        version="1.0.0",
    )
    store.activate_release(arch, sha)

    proj = tmp_path / "proj-mc"
    proj.mkdir()
    (proj / ".marker").write_text("register: software\n")

    claude = ClaudeCodeHost()
    host = _FakeNewsHost(claude, news=None)
    eng = MethodsDeliverer()
    ev_start = _started_event(host, session="mc-1", cwd=str(proj))

    r1 = eng.run((ev_start,), host, copy=1)
    assert r1.outputs
    assert len(r1.outputs[0].text) <= 10_000
    assert claude.answer(ev_start, r1.outputs) is not None
    r1.written()

    r2 = eng.run((ev_start,), host, copy=2)
    assert r2.outputs
    assert len(r2.outputs[0].text) <= 10_000
    assert claude.answer(ev_start, r2.outputs) is not None
    r2.written()

    assert "base-01" in r1.outputs[0].text
    assert "base-30" in r2.outputs[0].text
    assert "base-01" not in r2.outputs[0].text

    # After a non-start event, a new SessionStart copy=1 starts fresh cleanly.
    ev_prompt = Event(
        kind=EventKind.PROMPTED,
        host=host.host_id,
        host_event="UserPromptSubmit",
        reader=Reader(session="mc-1"),
        cwd=str(proj),
        carries=frozenset({OutputKind.STEP_CONTEXT}),
        said="continue",
    )
    rp = eng.run((ev_prompt,), host, copy=None)
    rp.written()
    with ledger_mod.lock_reader(Reader(session="mc-1")):
        assert ledger_mod.load_ledger(Reader(session="mc-1")).get("start_batch") is None


def test_single_oversized_unit_clamps_instead_of_raising_output_error(
    isolated: Path, tmp_path: Path
) -> None:
    arch, sha = _compile_large_release(num_rules=1, rule_size=12_000)
    store.activate_release(arch, sha)
    proj = tmp_path / "proj-big"
    proj.mkdir()
    (proj / ".marker").write_text("register: software\n")
    py_file = proj / "big.py"
    py_file.write_text("z = 0\n")

    claude = ClaudeCodeHost()
    host = _FakeNewsHost(claude, news=None)
    eng = MethodsDeliverer()

    r_start = eng.run((_started_event(host, session="big-1", cwd=str(proj)),), host, copy=0)
    r_start.written()

    from agent_harness_adapters.files import Touched, TouchedFile

    ev_call = Event(
        kind=EventKind.CALLS_SETTLED,
        host=host.host_id,
        host_event="PostToolBatch",
        reader=Reader(session="big-1"),
        cwd=str(proj),
        carries=frozenset({OutputKind.STEP_CONTEXT}),
        calls=(
            Call(
                "Read",
                ToolKind.READ,
                "b-1",
                {"file_path": str(py_file)},
                find_files=lambda: Touched((TouchedFile(str(py_file), written=False),)),
            ),
        ),
    )
    r_call = eng.run((ev_call,), host, copy=None)
    assert r_call.outputs
    assert len(r_call.outputs[0].text) <= 10_000
    assert "truncated to host limit" in r_call.outputs[0].text
    assert claude.answer(ev_call, r_call.outputs) is not None
    r_call.written()


def test_glob_matching_fast_path_handles_20000_paths_well_under_timeout() -> None:
    import time

    from agent_harness_adapters.evaluator import Bundle
    from agent_harness_adapters.files import Touched, TouchedFile
    from mycelium_cli import deliverer

    bundle = Bundle(json.loads(_invented_bytes()))
    tag_ids = [t for t in bundle.tags if t.startswith("facet:")]
    reg_id = next(t for t in bundle.tags if t.startswith("register:"))
    sample_tag = tag_ids[0]

    patterns = [
        "**/*.py",
        "**/*.pyi",
        "**/*.ts",
        "**/*.tsx",
        "**/*.js",
        "**/*.rs",
        "**/*.scala",
        "**/*.sql",
        "**/*.md",
        "**/*.rst",
        "**/Dockerfile",
        "**/Makefile",
        "**/pyproject.toml",
        "**/Cargo.toml",
        "**/docs/*",
        "**/tests/*",
        "**/migrations/*",
        "**/deploy/*",
        "**/k8s/*",
        "**/helm/*",
        "**/test_*.py",
        "**/*_test.py",
        "**/*.test.ts",
        "**/*.spec.ts",
        "**/*Spec.scala",
        "**/.github/workflows/*",
    ]
    # Expand to 70 distinct patterns across path_globs and edit_globs.
    path_globs = {f"**/*.ext{i}": [sample_tag] for i in range(44)}
    for pat in patterns:
        path_globs[pat] = [sample_tag]
    edit_globs = {
        "**/*.md": [sample_tag],
        "**/*.rst": [sample_tag],
        "**/docs/*": [sample_tag],
    }
    routing = {"path_globs": path_globs, "edit_globs": edit_globs}

    assert deliverer._match_glob("/repo/a/b/main.py", "**/*.py")
    assert not deliverer._match_glob("/repo/a/b/main.pyc", "**/*.py")
    assert deliverer._match_glob("/repo/Dockerfile", "**/Dockerfile")
    assert not deliverer._match_glob("/repo/Dockerfile.bak", "**/Dockerfile")
    assert deliverer._match_glob("/repo/docs/guide.md", "**/docs/*")
    assert deliverer._match_glob("docs/guide.md", "**/docs/*")
    assert not deliverer._match_glob("/repo/docs_extra/guide.md", "**/docs/*")
    assert deliverer._match_glob("/repo/sub/test_mod.py", "**/test_*.py")
    assert deliverer._match_glob("/repo/.github/workflows/ci.yml", "**/.github/workflows/*")

    big_paths = tuple(
        TouchedFile(f"/repo/pkg_{i % 25}/mod_{i % 40}/file_{i}.txt", written=False)
        for i in range(20_000)
    )
    call = Call(
        "Bash", ToolKind.SHELL, "sh-1", {"command": "find ."}, find_files=lambda: Touched(big_paths)
    )
    ev = Event(
        kind=EventKind.CALLS_SETTLED,
        host="claude_code",
        host_event="PostToolBatch",
        reader=Reader(session="perf-1"),
        cwd="/repo",
        carries=frozenset({OutputKind.STEP_CONTEXT}),
        calls=(call,),
    )
    t0 = time.monotonic()
    tags, _facts, _given = deliverer._tags_from_routing(
        routing, bundle, (ev,), carried=frozenset({reg_id})
    )
    elapsed = time.monotonic() - t0
    assert tags == set()
    assert elapsed < 1.0, f"expected < 1.0s for 20k paths x 70 globs, took {elapsed:.3f}s"


def test_call_files_skipped_when_no_eligible_unheld_glob_tags_remain(
    isolated: Path, tmp_path: Path
) -> None:
    from agent_harness_adapters.files import Touched, TouchedFile

    arch, sha = _compile_large_release(num_rules=1, rule_size=120, facet_name="auth")
    store.activate_release(arch, sha)

    plain_dir = tmp_path / "plain"
    plain_dir.mkdir()
    marked_dir = tmp_path / "marked"
    marked_dir.mkdir()
    (marked_dir / ".marker").write_text("register: software\n")
    py_file = marked_dir / "app.py"
    py_file.write_text("x = 1\n")

    claude = ClaudeCodeHost()
    host = _FakeNewsHost(claude, news=None)
    eng = MethodsDeliverer()

    # 1. Non-marked directory: no register carried -> find_files must never be invoked.
    calls_plain = 0

    def _plain_files() -> Touched:
        nonlocal calls_plain
        calls_plain += 1
        return Touched((TouchedFile(str(py_file), written=False),))

    r_start_p = eng.run((_started_event(host, session="lazy-p", cwd=str(plain_dir)),), host, copy=0)
    r_start_p.written()
    ev_p = Event(
        kind=EventKind.CALLS_SETTLED,
        host=host.host_id,
        host_event="PostToolBatch",
        reader=Reader(session="lazy-p"),
        cwd=str(plain_dir),
        carries=frozenset({OutputKind.STEP_CONTEXT}),
        calls=(Call("Bash", ToolKind.SHELL, "p-1", {"command": "ls"}, find_files=_plain_files),),
    )
    rp = eng.run((ev_p,), host, copy=None)
    rp.written()
    assert calls_plain == 0

    # 2. Marked directory: first touch invokes find_files; after facet is carried, second skips it.
    calls_marked = 0

    def _marked_files() -> Touched:
        nonlocal calls_marked
        calls_marked += 1
        return Touched((TouchedFile(str(py_file), written=False),))

    r_start_m = eng.run(
        (_started_event(host, session="lazy-m", cwd=str(marked_dir)),), host, copy=0
    )
    r_start_m.written()
    ev_m1 = Event(
        kind=EventKind.CALLS_SETTLED,
        host=host.host_id,
        host_event="PostToolBatch",
        reader=Reader(session="lazy-m"),
        cwd=str(marked_dir),
        carries=frozenset({OutputKind.STEP_CONTEXT}),
        calls=(
            Call(
                "Read", ToolKind.READ, "m-1", {"file_path": str(py_file)}, find_files=_marked_files
            ),
        ),
    )
    rm1 = eng.run((ev_m1,), host, copy=None)
    assert rm1.outputs
    rm1.written()
    assert calls_marked == 1

    ev_m2 = Event(
        kind=EventKind.CALLS_SETTLED,
        host=host.host_id,
        host_event="PostToolBatch",
        reader=Reader(session="lazy-m"),
        cwd=str(marked_dir),
        carries=frozenset({OutputKind.STEP_CONTEXT}),
        calls=(
            Call(
                "Read", ToolKind.READ, "m-2", {"file_path": str(py_file)}, find_files=_marked_files
            ),
        ),
    )
    rm2 = eng.run((ev_m2,), host, copy=None)
    rm2.written()
    assert calls_marked == 1
