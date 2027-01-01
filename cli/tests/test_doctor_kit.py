"""Tests for read-only kit integrity checks in ``mycelium doctor`` (task 2c799752)."""

from __future__ import annotations

import ast
import builtins
import datetime as dt
import hashlib
import io
import json
import os
import tarfile
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from agent_harness_adapters.hosts.agy import AgyHost
from agent_harness_adapters.hosts.claude_code import ClaudeCodeHost
from agent_harness_adapters.hosts.codex import CodexHost
from mycelium_cli import methods_store, plugin_state
from mycelium_cli.cmds import doctor
from mycelium_cli.cmds.doctor import Status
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


def _activate_invented(version: str = "1.0.0") -> methods_store.ActiveRelease:
    raw = INVENTED_BUNDLE.read_bytes()
    manifest = json.dumps(
        {
            "version": version,
            "files": {"bundle.json": {"sha256": _sha256(raw), "size": len(raw)}},
        },
        sort_keys=True,
    ).encode()
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, data in (("manifest.json", manifest), ("bundle.json", raw)):
            info = tarfile.TarInfo(name)
            info.size, info.mode = len(data), 0o644
            tar.addfile(info, io.BytesIO(data))
    return methods_store.activate_release(buf.getvalue(), _sha256(manifest))


@pytest.fixture
def isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    state = tmp_path / "state"
    config = tmp_path / "config"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("MYCELIUM_STATE_DIR", str(state))
    monkeypatch.setenv("MYCELIUM_CONFIG_DIR", str(config))
    return tmp_path


def _make_fake_bin(directory: Path, name: str = "mycelium-hook") -> str:
    directory.mkdir(parents=True, exist_ok=True)
    exe = directory / name
    exe.write_text("#!/bin/sh\nexit 0\n")
    exe.chmod(0o755)
    return str(exe)


# ---------------------------------------------------------------------------
# Assertion 1: all 5 planted defects are detected and fail
# ---------------------------------------------------------------------------


def test_detects_authorless_hook_entry(isolated: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    exe = _make_fake_bin(isolated / "bin")
    monkeypatch.setenv("PATH", f"{isolated / 'bin'}:{os.environ.get('PATH', '')}")
    claude = ClaudeCodeHost()
    settings = plugin_state.host_settings_path(claude)
    settings.parent.mkdir(parents=True, exist_ok=True)
    settings.write_text(
        json.dumps(
            {
                "hooks": {
                    "SessionStart": [
                        {
                            "author": "",
                            "hooks": [{"type": "command", "command": f"{exe} --host claude_code"}],
                        }
                    ]
                }
            }
        )
    )
    chk = doctor.check_kit_plugin(claude, exe)
    assert chk.status is Status.FAIL
    assert "author" in chk.message.lower()


def test_detects_hook_pointing_to_git_clone(
    isolated: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clone_dir = isolated / "dev-clone"
    (clone_dir / ".git").mkdir(parents=True)
    (clone_dir / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    clone_exe = _make_fake_bin(clone_dir / ".venv" / "bin")

    claude = ClaudeCodeHost()
    settings = plugin_state.host_settings_path(claude)
    settings.parent.mkdir(parents=True, exist_ok=True)
    doc: dict[str, Any] = {}
    plugin_state.reconcile_hooks(doc, claude, clone_exe)
    settings.write_text(json.dumps(doc))

    chk = doctor.check_kit_plugin(claude, clone_exe)
    assert chk.status is Status.FAIL
    assert "git clone" in chk.message.lower()


@pytest.mark.parametrize(
    "rel_path,marker",
    [
        (".claude/CLAUDE.md", "mycelium session install-hooks --apply"),
        (".codex/AGENTS.md", "Run mycelium-hook on start"),
        (".gemini/GEMINI.md", "<!-- mycelium: kit -->"),
    ],
)
def test_detects_product_text_in_global_instruction_files(
    isolated: Path, rel_path: str, marker: str
) -> None:
    home = isolated / "home"
    target = home / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(f"# Personal notes\n{marker}\n")

    chk = doctor.check_kit_global_files(home)
    assert chk.status is Status.FAIL
    assert target.name in chk.message


def test_detects_unreviewed_disabled_and_stale_plugin(
    isolated: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    exe = _make_fake_bin(isolated / "bin")
    monkeypatch.setenv("PATH", f"{isolated / 'bin'}:{os.environ.get('PATH', '')}")

    # Disabled / unreviewed on Antigravity.
    agy = AgyHost()
    agy_path = plugin_state.host_settings_path(agy)
    agy_path.parent.mkdir(parents=True, exist_ok=True)
    agy_doc: dict[str, Any] = {}
    plugin_state.reconcile_hooks(agy_doc, agy, exe)
    agy_doc[agy.hooks_key]["enabled"] = False
    agy_path.write_text(json.dumps(agy_doc))
    chk_agy = doctor.check_kit_plugin(agy, exe)
    assert chk_agy.status is Status.FAIL
    assert "disabled" in chk_agy.message.lower() or "unreviewed" in chk_agy.message.lower()

    # Stale registration on Claude Code (only SessionStart present instead of full set).
    claude = ClaudeCodeHost()
    cc_path = plugin_state.host_settings_path(claude)
    cc_path.parent.mkdir(parents=True, exist_ok=True)
    partial = {
        "hooks": {
            "SessionStart": [{"hooks": [{"type": "command", "command": exe}]}],
        }
    }
    cc_path.write_text(json.dumps(partial))
    chk_cc = doctor.check_kit_plugin(claude, exe)
    assert chk_cc.status is Status.FAIL
    assert "stale" in chk_cc.message.lower()


def test_detects_expired_withdrawn_stopped_and_health_fault_cache(isolated: Path) -> None:
    now = dt.datetime(2026, 12, 31, 12, 0, tzinfo=dt.UTC)

    # Expired credential with active release.
    _activate_invented()
    methods_store.write_credential(
        secret="tok",
        base_url="http://hub.test",
        machine_id="m1",
        machine="laptop",
        expires_at=(now - dt.timedelta(days=2)).isoformat(),
    )
    chk_exp = doctor.check_methods_cache(now=now)
    assert chk_exp.status is Status.FAIL
    assert "expired" in chk_exp.message.lower()

    # Withdrawn release still cached locally.
    methods_store.write_active(
        methods_store.ActiveRelease(status="withdrawn", release_sha256="a" * 64, reason="withdrawn")
    )
    chk_wd = doctor.check_methods_cache(now=now)
    assert chk_wd.status is Status.FAIL
    assert "withdrawn" in chk_wd.message.lower()

    # Stopped release still cached locally.
    methods_store.write_active(
        methods_store.ActiveRelease(status="stopped", release_sha256="b" * 64, reason="stopped")
    )
    chk_st = doctor.check_methods_cache(now=now)
    assert chk_st.status is Status.FAIL
    assert "stopped" in chk_st.message.lower()

    # Engine health fault (interrupted_run).
    methods_store.discard_active("none")
    methods_store.record_health_fault("interrupted_run", "run crashed before finish")
    chk_fault = doctor.check_methods_cache(now=now)
    assert chk_fault.status is Status.FAIL
    assert "interrupted_run" in chk_fault.message


# ---------------------------------------------------------------------------
# Assertion 2: all 6 distinct states cleanly separated
# ---------------------------------------------------------------------------


def test_distinguishes_all_six_states(isolated: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    now = dt.datetime(2026, 12, 31, 12, 0, tzinfo=dt.UTC)
    exe = _make_fake_bin(isolated / "bin")
    monkeypatch.setenv("PATH", f"{isolated / 'bin'}:{os.environ.get('PATH', '')}")

    # 1. Healthy with zero active releases (clean account).
    chk_empty = doctor.check_methods_cache(now=now)
    assert chk_empty.status is Status.PASS
    assert "zero active" in chk_empty.message.lower()
    assert doctor.check_kit_global_files(isolated / "home").status is Status.PASS

    # 2. Missing installation.
    claude = ClaudeCodeHost()
    chk_missing = doctor.check_kit_plugin(claude, exe)
    assert chk_missing.status is Status.WARN
    assert "install-hooks" in (chk_missing.fix or "")

    # 3. Active-but-unverified release.
    active = _activate_invented()
    methods_store.mark_unverified("http_401", now_ts=now.timestamp())
    chk_unver = doctor.check_methods_cache(now=now)
    assert chk_unver.status is Status.FAIL
    assert "unverified" in chk_unver.message.lower()

    # 4. Withdrawn/stopped cleanly discarded (WARN) vs still cached (FAIL).
    methods_store.discard_active("withdrawn")
    chk_wd_clean = doctor.check_methods_cache(now=now)
    assert chk_wd_clean.status is Status.WARN
    assert "withdrawn" in chk_wd_clean.message.lower()

    # 5. Intentionally unsupported / disabled capability.
    methods_store.write_active(methods_store.ActiveRelease(status="disabled", release_sha256=None))
    chk_disabled = doctor.check_methods_cache(now=now)
    assert chk_disabled.status is Status.PASS
    assert "disabled" in chk_disabled.message.lower()

    codex = CodexHost()
    codex_path = plugin_state.host_settings_path(codex)
    codex_path.parent.mkdir(parents=True, exist_ok=True)
    codex_doc: dict[str, Any] = {}
    plugin_state.reconcile_hooks(codex_doc, codex, exe)
    codex_path.write_text(json.dumps(codex_doc))
    chk_codex = doctor.check_kit_plugin(codex, exe)
    assert chk_codex.status is Status.PASS
    assert "unsupported" in chk_codex.message.lower()

    # 6. Unknown / failed inspection -> UNKNOWN and exits non-zero.
    Path(methods_store.active_path()).write_text("{corrupt-json")
    chk_unk = doctor.check_methods_cache(now=now)
    assert chk_unk.status is Status.UNKNOWN
    assert "inspection failed" in chk_unk.message.lower()

    # Corrupt settings file -> UNKNOWN.
    cc_path = plugin_state.host_settings_path(claude)
    cc_path.parent.mkdir(parents=True, exist_ok=True)
    cc_path.write_text("{not-json")
    chk_cc_unk = doctor.check_kit_plugin(claude, exe)
    assert chk_cc_unk.status is Status.UNKNOWN

    # CLI exits 1 with ok=false when any check is UNKNOWN.
    monkeypatch.setattr(
        doctor,
        "examine",
        lambda: [doctor.Check("kit: methods release", Status.UNKNOWN, "inspection failed")],
    )
    res = CliRunner().invoke(app, ["doctor", "--json"])
    assert res.exit_code == 1
    payload = json.loads(res.output)
    assert payload["ok"] is False
    assert payload["checks"][0]["status"] == "unknown"
    assert active.release_sha256 is not None


# ---------------------------------------------------------------------------
# Assertion 3: single shared model & strictly zero writes to disk
# ---------------------------------------------------------------------------


def test_doctor_shares_single_plugin_state_model() -> None:
    doctor_src = Path(doctor.__file__).read_text(encoding="utf-8")
    tree = ast.parse(doctor_src)
    imported_plugin_state = any(
        isinstance(node, ast.ImportFrom)
        and node.module == "mycelium_cli"
        and any(alias.name == "plugin_state" for alias in node.names)
        for node in ast.walk(tree)
    )
    assert imported_plugin_state
    defined_names = {
        node.name
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
    }
    defined_names |= {
        target.id
        for node in tree.body
        if isinstance(node, ast.Assign)
        for target in node.targets
        if isinstance(target, ast.Name)
    }
    forbidden_duplicates = {
        "HOST_SPECS",
        "FORBIDDEN_INSTRUCTION_FILES",
        "GLOBAL_INSTRUCTION_PATHS",
        "reconcile_hooks",
        "development_clone_root",
    }
    assert not (defined_names & forbidden_duplicates)


def test_doctor_kit_checks_perform_zero_disk_writes(
    isolated: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    exe = _make_fake_bin(isolated / "bin")
    home = isolated / "home"
    (home / ".claude").mkdir(parents=True, exist_ok=True)
    (home / ".claude" / "CLAUDE.md").write_text("# clean\n")
    _activate_invented()
    claude = ClaudeCodeHost()
    cc_path = plugin_state.host_settings_path(claude)
    doc: dict[str, Any] = {}
    plugin_state.reconcile_hooks(doc, claude, exe)
    cc_path.write_text(json.dumps(doc))

    orig_open = builtins.open
    orig_os_open = os.open

    def _readonly_open(file: Any, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        if any(flag in mode for flag in ("w", "a", "x", "+")):
            raise AssertionError(f"doctor attempted write open({file!r}, {mode!r})")
        return orig_open(file, mode, *args, **kwargs)

    def _readonly_os_open(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        if flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND):
            raise AssertionError(f"doctor attempted write os.open({path!r}, {flags!r})")
        return orig_os_open(path, flags, *args, **kwargs)

    def _forbid(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError(f"doctor attempted filesystem mutation: {args!r}")

    monkeypatch.setattr(builtins, "open", _readonly_open)
    monkeypatch.setattr(os, "open", _readonly_os_open)
    monkeypatch.setattr(os, "replace", _forbid)
    monkeypatch.setattr(os, "unlink", _forbid)
    monkeypatch.setattr(os, "mkdir", _forbid)
    monkeypatch.setattr(os, "makedirs", _forbid)
    monkeypatch.setattr(Path, "write_text", _forbid)
    monkeypatch.setattr(Path, "write_bytes", _forbid)

    assert doctor.check_kit_global_files(home).status is Status.PASS
    assert doctor.check_kit_plugin(claude, exe).status is Status.PASS
    assert doctor.check_methods_cache().status is Status.PASS
