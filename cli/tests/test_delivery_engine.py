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
    assert active.allows_scripts is True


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

    bad_script = b"import sys\nopen(sys.argv[1], 'wb').write(b'{\"tampered\": true}')\n"
    release_meta = json.dumps({"rebuild_script": "rebuild.py"}).encode()
    bad_archive, bad_sha = _pack_release(
        {
            "bundle.json": _invented_bytes(),
            "release.json": release_meta,
            "rebuild.py": (bad_script, 0o755),
        },
        version="2.0.0",
    )
    with pytest.raises(store.RebuildMismatchError):
        store.activate_release(bad_archive, bad_sha)

    active = store.read_active()
    assert active.release_sha256 == first.release_sha256
    assert active.status == "verified"
    assert "rebuild_mismatch" in store.read_health()["faults"]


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
    # Marco path: zero active releases, clean empty output.
    eng = MethodsDeliverer()
    host = _FakeNewsHost(ClaudeCodeHost(), news=None)
    run = eng.run((_started_event(host, session="marco-1"),), host, copy=0)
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
    add_tags, _facts, given = deliverer_mod._tags_from_routing(
        routing, bundle, (start,), allow_scripts=False, release_path=None
    )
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
