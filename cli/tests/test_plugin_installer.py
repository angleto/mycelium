"""Idempotent kit plugin installer, clean uninstaller, atomic writes, and
shared host/plugin state (task 1daac1b9)."""

from __future__ import annotations

import ast
import copy
import json
import os
import stat
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from agent_harness_adapters import discovery
from mycelium_cli import plugin_state
from mycelium_cli.cmds import doctor
from mycelium_cli.cmds import session as session_cmd
from mycelium_cli.main import app

runner = CliRunner()
HOSTS = ("claude_code", "codex", "gemini_cli", "agy")


def _executable(path: Path, body: str = "exit 0") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


@pytest.fixture
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    bin_dir = tmp_path / "bin"
    _executable(bin_dir / "mycelium-hook")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("MYCELIUM_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("MYCELIUM_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("PATH", str(bin_dir))
    monkeypatch.setenv("COLUMNS", "200")
    return tmp_path


def _count_owned(doc: dict[str, Any], host: str, executable: str) -> int:
    adapter = discovery.get_host(host)
    hooks = plugin_state.read_hooks(doc, adapter, executable)
    return sum(len(entries) for entries in hooks.values())


# ---------------------------------------------------------------------------
# Assertion 1: idempotent install and in-place upgrade with zero duplicates
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("host", HOSTS)
def test_install_twice_and_upgrade_update_in_place_without_duplicates(
    host: str, isolated_env: Path
) -> None:
    path = isolated_env / f"{host}.json"
    adapter = discovery.get_host(host)
    exe = plugin_state.hook_command()

    first = runner.invoke(
        app, ["session", "install-hooks", "--host", host, "--settings", str(path), "--apply"]
    )
    assert first.exit_code == 0, first.output
    doc1 = json.loads(path.read_text(encoding="utf-8"))
    count1 = _count_owned(doc1, host, exe)
    assert count1 > 0

    second = runner.invoke(
        app, ["session", "install-hooks", "--host", host, "--settings", str(path), "--apply"]
    )
    assert second.exit_code == 0, second.output
    assert "nothing changed" in second.output.lower()
    doc2 = json.loads(path.read_text(encoding="utf-8"))
    assert doc2 == doc1
    assert _count_owned(doc2, host, exe) == count1

    # Simulate an older append-based install: duplicate an owned entry and stale its timeout.
    section = doc2[adapter.hooks_key]
    event = next(k for k, v in section.items() if isinstance(v, list) and v)
    sample = copy.deepcopy(section[event][0])
    for owned in plugin_state.our_hooks(sample):
        owned["timeout"] = 999
    section[event].append(sample)
    for owned in plugin_state.our_hooks(section[event][0]):
        owned["timeout"] = 777
    path.write_text(json.dumps(doc2, indent=2) + "\n", encoding="utf-8")
    assert _count_owned(doc2, host, exe) > count1

    upgraded = runner.invoke(
        app, ["session", "install-hooks", "--host", host, "--settings", str(path), "--apply"]
    )
    assert upgraded.exit_code == 0, upgraded.output
    doc3 = json.loads(path.read_text(encoding="utf-8"))
    assert _count_owned(doc3, host, exe) == count1
    assert doc3 == doc1


# ---------------------------------------------------------------------------
# Assertion 2: clean uninstall preserves unrelated user config and wrappers
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("host", HOSTS)
def test_uninstall_removes_only_owned_entries_and_preserves_rest(
    host: str, isolated_env: Path
) -> None:
    path = isolated_env / f"{host}.json"
    adapter = discovery.get_host(host)
    exe = plugin_state.hook_command()
    user_hook = (
        {"type": "command", "command": "echo user-hook"}
        if host == "agy"
        else {"matcher": "Bash", "hooks": [{"type": "command", "command": "echo user-hook"}]}
    )
    custom_wrapper = (
        {"type": "command", "command": "env FOO=1 mycelium-hook --host agy"}
        if host == "agy"
        else {
            "matcher": "*",
            "hooks": [{"type": "command", "command": f"env FOO=1 {exe} --host {host}"}],
        }
    )
    base: dict[str, Any] = {
        "userSetting": {"keep": True, "nested": [1, 2, 3]},
        adapter.hooks_key: {
            "SessionStart": [copy.deepcopy(user_hook)],
            "UserCustomEvent": [copy.deepcopy(custom_wrapper)],
        },
    }
    path.write_text(json.dumps(base, indent=2) + "\n", encoding="utf-8")

    inst = runner.invoke(
        app, ["session", "install-hooks", "--host", host, "--settings", str(path), "--apply"]
    )
    assert inst.exit_code == 0, inst.output

    # Dry-run leaves the file untouched.
    before_dry = path.read_text(encoding="utf-8")
    dry = runner.invoke(
        app, ["session", "uninstall-hooks", "--host", host, "--settings", str(path)]
    )
    assert dry.exit_code == 0, dry.output
    assert "would remove" in dry.output.lower()
    assert path.read_text(encoding="utf-8") == before_dry

    # Apply removes all and only kit-owned entries.
    rem = runner.invoke(
        app, ["session", "uninstall-hooks", "--host", host, "--settings", str(path), "--apply"]
    )
    assert rem.exit_code == 0, rem.output
    after = json.loads(path.read_text(encoding="utf-8"))
    assert after == base
    assert "left as they are" in rem.output.lower()

    # Running uninstall again is a safe no-op.
    again = runner.invoke(
        app, ["session", "uninstall-hooks", "--host", host, "--settings", str(path), "--apply"]
    )
    assert again.exit_code == 0, again.output
    assert "nothing changed" in again.output.lower()


def test_uninstall_removes_empty_hooks_object(isolated_env: Path) -> None:
    path = isolated_env / "claude.json"
    path.write_text('{"theme": "dark"}\n', encoding="utf-8")
    r1 = runner.invoke(app, ["session", "install-hooks", "--settings", str(path), "--apply"])
    assert r1.exit_code == 0, r1.output
    r2 = runner.invoke(app, ["session", "uninstall-hooks", "--settings", str(path), "--apply"])
    assert r2.exit_code == 0, r2.output
    assert json.loads(path.read_text(encoding="utf-8")) == {"theme": "dark"}


# ---------------------------------------------------------------------------
# Assertion 3: mid-install crash leaves config intact and symlink-safe
# ---------------------------------------------------------------------------


def test_mid_install_failure_leaves_original_config_intact_and_recovers(
    isolated_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = isolated_env / "settings.json"
    original = '{"keep": "original"}\n'
    path.write_text(original, encoding="utf-8")
    stale = isolated_env / f"{plugin_state.TEMP_PREFIX}stale.tmp"
    stale.write_text("partial garbage", encoding="utf-8")

    real_replace = os.replace

    def boom(_src: Any, _dst: Any) -> None:
        raise OSError("simulated crash before replace")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError, match="simulated crash"):
        plugin_state.write_settings_atomic(path, {"keep": "new"})

    assert path.read_text(encoding="utf-8") == original
    assert not list(isolated_env.glob(f"{plugin_state.TEMP_PREFIX}*.tmp"))

    # Recovery install succeeds cleanly.
    monkeypatch.setattr(os, "replace", real_replace)
    rec = runner.invoke(app, ["session", "install-hooks", "--settings", str(path), "--apply"])
    assert rec.exit_code == 0, rec.output
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["keep"] == "original"
    assert "SessionStart" in data["hooks"]


def test_symlinked_settings_preserves_symlink(isolated_env: Path) -> None:
    target = isolated_env / "real_settings.json"
    target.write_text('{"keep": 1}\n', encoding="utf-8")
    link = isolated_env / "settings.json"
    link.symlink_to(target)

    r = runner.invoke(app, ["session", "install-hooks", "--settings", str(link), "--apply"])
    assert r.exit_code == 0, r.output
    assert link.is_symlink()
    assert link.resolve() == target.resolve()
    data = json.loads(target.read_text(encoding="utf-8"))
    assert data["keep"] == 1
    assert "SessionStart" in data["hooks"]


# ---------------------------------------------------------------------------
# Assertion 4: no global instruction files, no dev clones, review surfacing
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["CLAUDE.md", "AGENTS.md", "GEMINI.md"])
def test_refuses_global_instruction_files(name: str, isolated_env: Path) -> None:
    target = isolated_env / name
    r = runner.invoke(app, ["session", "install-hooks", "--settings", str(target), "--apply"])
    assert r.exit_code != 0
    combined = f"{r.output} {r.exception or ''}".lower()
    assert "instruction file" in combined
    assert not target.exists()


def test_refuses_development_clone_executable_and_skips_it_on_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clone = tmp_path / "mycelium-dev"
    (clone / ".git").mkdir(parents=True)
    (clone / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    dev_hook = _executable(clone / ".venv" / "bin" / "mycelium-hook")
    monkeypatch.setenv("PATH", str(dev_hook.parent))
    assert plugin_state.development_clone_root(str(dev_hook)) == clone.resolve()
    assert plugin_state.hook_command() == "mycelium-hook"

    target = tmp_path / "settings.json"
    monkeypatch.setattr(session_cmd, "hook_command", lambda: str(dev_hook))
    r = runner.invoke(app, ["session", "install-hooks", "--settings", str(target), "--apply"])
    assert r.exit_code != 0
    combined = f"{r.output} {r.exception or ''}".lower()
    assert "git checkout" in combined
    assert not target.exists()


def test_agy_and_codex_surface_pending_review_and_disabled_state(isolated_env: Path) -> None:
    for host in ("agy", "codex"):
        path = isolated_env / f"{host}.json"
        r = runner.invoke(
            app, ["session", "install-hooks", "--host", host, "--settings", str(path), "--apply"]
        )
        assert r.exit_code == 0, r.output
        assert "review" in r.output.lower()

    agy = discovery.get_host("agy")
    agy_path = plugin_state.host_settings_path(agy)
    agy_path.parent.mkdir(parents=True, exist_ok=True)
    inst = runner.invoke(app, ["session", "install-hooks", "--host", "agy", "--apply"])
    assert inst.exit_code == 0, inst.output
    doc = json.loads(agy_path.read_text(encoding="utf-8"))
    doc[agy.hooks_key]["enabled"] = False
    agy_path.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
    assert plugin_state.is_disabled_or_unreviewed(agy, doc) is not None
    chk = doctor.check_hooks(agy, plugin_state.hook_command())
    assert chk.status is doctor.Status.WARN
    assert "unreviewed" in chk.message.lower() or "enabled: false" in chk.message.lower()


# ---------------------------------------------------------------------------
# Assertion 5: single shared module imported by both installer and doctor
# ---------------------------------------------------------------------------


def test_plugin_state_is_single_shared_definition() -> None:
    cli_src = Path(plugin_state.__file__).parent
    for rel in ("cmds/session.py", "cmds/doctor.py"):
        tree = ast.parse((cli_src / rel).read_text(encoding="utf-8"))
        imported = {
            alias.name
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom) and node.module == "mycelium_cli"
            for alias in node.names
        }
        assert "plugin_state" in imported, rel

    owners = [
        str(p.relative_to(cli_src))
        for p in sorted(cli_src.rglob("*.py"))
        if "def reconcile_hooks(" in p.read_text(encoding="utf-8")
        or "def uninstall_hooks(" in p.read_text(encoding="utf-8")
        or "HOST_SPECS:" in p.read_text(encoding="utf-8")
    ]
    assert owners == ["plugin_state.py"]
