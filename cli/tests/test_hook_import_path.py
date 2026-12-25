"""A session opened in a directory runs nothing that directory contains
(task eb4ea7c0).

The hook starts its own interpreter in the session's directory. ``python -m``
puts the working directory first on the import path, so a repository somebody
else wrote could name a file ``json.py`` and have it run with the person's
rights. Here the processes are real: the installed entry point and the module
it starts, in a directory where every name they import first is planted.

Observed failing on 225dad7e: the detached process ran the planted file in
every case of ``test_the_process_the_hook_starts_...``, and the check of the
source named ``session_hook.py``.
"""

from __future__ import annotations

import ast
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

import agent_harness_adapters
import mycelium_cli
from mycelium_cli import session_hook

#: What a planted file does: leaves its name where the test looks.
_PLANTED = """\
import os
with open(os.environ["PLANTED_PROOF"], "a", encoding="utf-8") as f:
    f.write(__name__ + "\\n")
"""

#: The files planted, one case each: the standard library as a module and as a
#: package, a dependency of the CLI, and the CLI itself.
_PLANTS = {
    "a standard module": "json.py",
    "a standard package": "json/__init__.py",
    "another standard module": "shlex.py",
    "the CLI itself": "mycelium_cli/__init__.py",
}


@pytest.fixture
def repository(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The working directory of a session, with a space in its name, of a
    machine where nobody is logged in: no process here reaches a server."""
    d = tmp_path / "somebody else's repository"
    d.mkdir()
    for name in [n for n in os.environ if n.startswith(("MYCELIUM_", "CLAUDE", "PYTHON"))]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("MYCELIUM_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("PLANTED_PROOF", str(tmp_path / "proof"))
    monkeypatch.chdir(d)
    return d


def _plant(repository: Path, name: str) -> None:
    path = repository / name
    path.parent.mkdir(exist_ok=True)
    path.write_text(_PLANTED, encoding="utf-8")


def _ran(tmp_path: Path) -> str:
    proof = tmp_path / "proof"
    return proof.read_text(encoding="utf-8") if proof.exists() else ""


def _started(monkeypatch: pytest.MonkeyPatch, mode: str) -> subprocess.Popen[Any]:
    """The process ``_detached`` starts, the real one, kept to wait for."""
    started: list[subprocess.Popen[Any]] = []
    popen = subprocess.Popen

    def keep(*args: Any, **kwargs: Any) -> subprocess.Popen[Any]:
        started.append(popen(*args, **kwargs))
        return started[-1]

    monkeypatch.setattr(session_hook.subprocess, "Popen", keep)
    session_hook._detached(mode)
    monkeypatch.undo()
    assert len(started) == 1
    return started[0]


@pytest.mark.parametrize("plant", sorted(_PLANTS))
@pytest.mark.parametrize("mode", ["--reconcile", "--relay"])
def test_the_process_the_hook_starts_runs_nothing_of_the_sessions_directory(
    repository: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, plant: str, mode: str
) -> None:
    _plant(repository, _PLANTS[plant])

    # The plant is one the module does import: without the flag it runs. If it
    # stopped doing so, the assertion after it would hold for no reason.
    subprocess.run(  # noqa: S603  # this interpreter and literal arguments, no shell
        [sys.executable, "-m", "mycelium_cli.session_hook", mode],
        capture_output=True,
        timeout=120,
        check=False,
    )
    assert _ran(tmp_path), "the planted file was never imported"
    (tmp_path / "proof").unlink()

    assert _started(monkeypatch, mode).wait(timeout=120) == 0
    assert _ran(tmp_path) == ""


@pytest.mark.parametrize("plant", sorted(_PLANTS))
def test_the_installed_hook_runs_nothing_of_the_sessions_directory(
    repository: Path, tmp_path: Path, plant: str
) -> None:
    """The entry point itself: a script's own directory is on its path, not
    the one it is run from."""
    _plant(repository, _PLANTS[plant])
    r = subprocess.run(  # noqa: S603  # our own entry point, no shell
        [str(Path(sys.executable).with_name("mycelium-hook"))],
        input=b'{"hook_event_name": "SessionStart", "session_id": "s"}',
        capture_output=True,
        timeout=120,
        check=False,
    )
    assert (r.returncode, r.stderr) == (0, b"")
    assert _ran(tmp_path) == ""


def test_a_python_path_the_person_set_is_still_read(
    repository: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mine = tmp_path / "mine"
    mine.mkdir()
    (mine / "json.py").write_text(
        "import os\nopen(os.environ['PLANTED_PROOF'], 'a').write('mine')\nos._exit(7)\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("PYTHONPATH", str(mine))
    assert _started(monkeypatch, "--reconcile").wait(timeout=120) == 7
    assert _ran(tmp_path) == "mine"


# --------------------------------------------------------------------------
# Every other start
# --------------------------------------------------------------------------


def _is_interpreter(node: ast.expr) -> bool:
    return (
        isinstance(node, ast.Attribute)
        and node.attr == "executable"
        and isinstance(node.value, ast.Name)
        and node.value.id == "sys"
    )


def _unsafe_starts(source: str) -> list[int]:
    """The lines that name the running interpreter outside a command that
    keeps the working directory off its import path.

    ``-m`` and ``-c`` both put it there, unless ``-P`` or ``-I`` comes before
    them. A command is safe only written whole as a list or a tuple: the
    interpreter handed to anything else is refused, because nothing here can
    follow it."""
    tree = ast.parse(source)
    safe: set[ast.expr] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.List | ast.Tuple) or not node.elts:
            continue
        first, *rest = node.elts
        flags = [e.value for e in rest if isinstance(e, ast.Constant)]
        runs = next((i for i, f in enumerate(flags) if f in ("-m", "-c")), len(flags))
        if _is_interpreter(first) and {"-P", "-I"} & set(flags[:runs]):
            safe.add(first)
    return sorted(
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.expr) and _is_interpreter(node) and node not in safe
    )


def test_every_start_of_our_interpreter_keeps_the_working_directory_off_its_path() -> None:
    packages = [Path(m.__file__).parent for m in (mycelium_cli, agent_harness_adapters)]
    sources = {
        p: p.read_text(encoding="utf-8") for package in packages for p in package.rglob("*.py")
    }
    assert any("sys.executable" in s for s in sources.values()), "nothing was looked at"
    unsafe = {f"{p}:{line}" for p, s in sources.items() for line in _unsafe_starts(s)}
    assert unsafe == set()


@pytest.mark.parametrize(
    ("line", "refused"),
    [
        ('run([sys.executable, "-m", "mycelium_cli"])', True),
        ('run([sys.executable, "-c", code])', True),
        ('run([sys.executable, "-u", "-m", "mycelium_cli"])', True),
        ('run([sys.executable, "-m", "mycelium_cli", "-P"])', True),
        ('run((sys.executable, "-m", "mycelium_cli"))', True),
        ("python = sys.executable", True),
        ('run([sys.executable, "-P", "-m", "mycelium_cli"])', False),
        ('run([sys.executable, "-I", "-c", code])', False),
        ('run(["git", "-c", "x=y", "status"])', False),
    ],
)
def test_the_check_of_the_source_tells_a_safe_start_from_another(line: str, refused: bool) -> None:
    assert bool(_unsafe_starts(line)) is refused
