"""Touched-file analysis in ``agent_harness_adapters.files`` (task 538a8baa)."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

from agent_harness_adapters import files
from agent_harness_adapters.delivery import EventKind, Outcome
from agent_harness_adapters.hosts.agy import AgyHost
from agent_harness_adapters.hosts.claude_code import ClaudeCodeHost


def _git(repo: Path, *args: str) -> None:
    git = shutil.which("git")
    assert git is not None
    subprocess.run([git, *args], cwd=repo, check=True, capture_output=True)  # noqa: S603 - test helper, argv list


def _init_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "t@example.test")
    _git(repo, "config", "user.name", "Test")
    (repo / "src").mkdir()
    (repo / "src" / "app.py").write_text("print('hi')\n", encoding="utf-8")
    (repo / "README.md").write_text("# Demo\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")
    return repo


def test_file_tools_and_apply_patch() -> None:
    read = files.named("src/app.py", "/w", written=False)
    assert read.files == (files.TouchedFile("/w/src/app.py", False),)
    assert read.basis is files.Basis.ARGUMENTS
    assert read.unread == ()

    patch = "*** Update File: src/app.py\n*** Add File: docs/a.md\n"
    patched = files.of_patch(patch, "/w", written=True)
    assert patched.files == (
        files.TouchedFile("/w/src/app.py", True),
        files.TouchedFile("/w/docs/a.md", True),
    )
    assert files.named("", "/w", written=False).unread
    assert files.of_patch("no headers", "/w", written=True).unread


def test_shell_reads_writes_and_non_readers(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    app = str((repo / "src" / "app.py").resolve())

    read = files.of_command("cat src/app.py", str(repo), None)
    assert files.TouchedFile(app, False) in read.files
    assert read.basis is files.Basis.COMMAND

    failed = files.of_command("cat src/app.py; exit 3", str(repo), None)
    assert files.TouchedFile(app, False) in failed.files

    after_cd = files.of_command("cd src && cat app.py", str(repo), None)
    assert files.TouchedFile(app, False) in after_cd.files

    redir = files.of_command("cat src/app.py > README.md", str(repo), None)
    assert files.TouchedFile(app, False) in redir.files
    assert files.TouchedFile(str((repo / "README.md").resolve()), True) in redir.files

    heredoc = files.of_command("cat <<'EOF'\nsrc/app.py\nEOF", str(repo), None)
    assert heredoc.files == ()

    echo = files.of_command("echo src/app.py", str(repo), None)
    assert echo.files == ()

    listing = files.of_command("ls src", str(repo), None)
    assert listing.files == ()


def test_shell_tree_diff_detects_indirect_writes(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    before = files.tree(str(repo))
    assert before is not None

    generated = repo / "generated.txt"
    generated.write_text("created\n", encoding="utf-8")

    touched = files.of_command("python3 make_it.py", str(repo), before)
    assert touched.basis is files.Basis.TREE
    assert files.TouchedFile(str(generated.resolve()), True) in touched.files


def test_shell_invalid_inputs_report_unread(tmp_path: Path) -> None:
    empty = files.of_command("", str(tmp_path), None)
    assert empty.files == () and empty.unread

    missing = files.of_command("cat a.py", str(tmp_path / "nope"), None)
    assert missing.files == () and missing.unread
    assert files.tree(str(tmp_path / "nope")) is None


def test_shell_subdirectory_cwd_uses_repo_root(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    sub = repo / "docs"
    sub.mkdir()
    app = str((repo / "src" / "app.py").resolve())

    read_rel = files.of_command("cat ../src/app.py", str(sub), None)
    assert files.TouchedFile(app, False) in read_rel.files

    read_bare = files.of_command("cat app.py", str(sub), None)
    assert files.TouchedFile(app, False) in read_bare.files

    before = files.tree(str(sub))
    assert before is not None
    generated = repo / "generated.txt"
    generated.write_text("from subdir\n", encoding="utf-8")

    touched = files.of_command("python3 emit.py", str(sub), before)
    assert touched.basis is files.Basis.TREE
    assert files.TouchedFile(str(generated.resolve()), True) in touched.files


def test_adapters_remember_tree_and_report_settled_files(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    sub = repo / "docs"
    sub.mkdir()
    app = str((repo / "src" / "app.py").resolve())
    keep = files.Kept(str(tmp_path / "kept"))

    claude = ClaudeCodeHost()
    (asked,) = claude.events(
        {
            "hook_event_name": "PreToolUse",
            "session_id": "s1",
            "cwd": str(sub),
            "tool_name": "Bash",
            "tool_use_id": "call-1",
            "tool_input": {"command": "cat ../src/app.py"},
        },
        keep=keep,
    )
    assert asked.kind is EventKind.CALL_ASKED
    asked.calls[0].remember()

    indirect = repo / "written_by_claude.txt"
    indirect.write_text("changed\n", encoding="utf-8")

    (settled,) = claude.events(
        {
            "hook_event_name": "PostToolBatch",
            "session_id": "s1",
            "cwd": str(sub),
            "tool_calls": [
                {
                    "tool_name": "Bash",
                    "tool_use_id": "call-1",
                    "tool_input": {"command": "cat ../src/app.py"},
                }
            ],
        },
        keep=keep,
    )
    assert settled.kind is EventKind.CALLS_SETTLED
    assert settled.calls[0].outcome is Outcome.UNKNOWN
    claude_files = settled.calls[0].files
    assert claude_files.basis is files.Basis.TREE
    assert files.TouchedFile(app, False) in claude_files.files
    assert files.TouchedFile(str(indirect.resolve()), True) in claude_files.files

    agy = AgyHost()
    (agy_asked,) = agy.events(
        {
            "hookEventName": "PreToolUse",
            "conversationId": "c1",
            "workspacePaths": [str(sub)],
            "toolCall": {
                "id": "agy-1",
                "name": "run_command",
                "args": {"CommandLine": "cat ../src/app.py; exit 2"},
            },
        },
        keep=keep,
    )
    assert agy_asked.kind is EventKind.CALL_ASKED
    agy_asked.calls[0].remember()

    agy_indirect = repo / "written_by_agy.txt"
    agy_indirect.write_text("changed\n", encoding="utf-8")

    (agy_settled,) = agy.events(
        {
            "hookEventName": "PostToolUse",
            "conversationId": "c1",
            "workspacePaths": [str(sub)],
            "toolCall": {
                "id": "agy-1",
                "name": "run_command",
                "args": {"CommandLine": "cat ../src/app.py; exit 2"},
            },
            "error": "exit status 2",
        },
        keep=keep,
    )
    assert agy_settled.kind is EventKind.CALLS_SETTLED
    assert agy_settled.calls[0].outcome is Outcome.UNKNOWN
    agy_files = agy_settled.calls[0].files
    assert agy_files.basis is files.Basis.TREE
    assert files.TouchedFile(app, False) in agy_files.files
    assert files.TouchedFile(str(agy_indirect.resolve()), True) in agy_files.files
