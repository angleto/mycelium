"""Every package this repository ships is inside the strict type gate, and the pipeline
runs the same gate a developer runs (task 82796f12).

The list of packages was written by hand twice, in ``make type`` and in the quality job, and
the CLI was in neither: ``mypy -p mycelium_cli`` had two errors nobody saw, in the package
whose hooks run in every agent session. Now the list exists once, in the Makefile, the job
runs ``make type``, and this test compares the list with the workspace members.

Seen failing on 983e654b: ``mycelium_cli`` missing from the recipe, and no ``make type`` in the
quality job.
"""

from __future__ import annotations

import re
import shlex
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _shipped_packages() -> set[str]:
    """The import packages of the workspace members, read where uv reads them."""
    members = tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"]["uv"]["workspace"][
        "members"
    ]
    return {
        found.parent.name
        for member in members
        for found in (ROOT / member / "src").glob("*/__init__.py")
    }


def _recipe(target: str) -> list[str]:
    """The command lines of one Makefile target."""
    match = re.search(rf"^{target}:.*\n((?:\t.*\n)+)", (ROOT / "Makefile").read_text(), re.M)
    assert match, f"no target {target!r} in the Makefile"
    return [line.strip() for line in match.group(1).splitlines()]


def _job(name: str) -> str:
    """The text of one job of the pipeline, up to the next job."""
    text = (ROOT / ".github" / "workflows" / "ci.yml").read_text()
    match = re.search(rf"^  {name}:\n((?:(?:    .*)?\n)+)", text, re.M)
    assert match, f"no job {name!r} in ci.yml"
    return match.group(1)


def test_the_strict_check_names_every_shipped_package() -> None:
    shipped = _shipped_packages()
    # The reading of the workspace is seen finding a package known to be there: an empty set
    # would make the comparison below say nothing.
    assert "mycelium_core" in shipped

    words = [shlex.split(line) for line in _recipe("type")]
    checked = {
        line[i + 1] for line in words if "mypy" in line for i, w in enumerate(line) if w == "-p"
    }
    assert checked == shipped


def test_the_quality_job_runs_the_same_gate() -> None:
    runs = re.findall(r"^\s*(?:- )?run: (.*)$", _job("quality"), re.M)
    assert "uv sync --all-packages" in runs, "the job's steps were not read"
    assert "make type" in runs
    # A second list beside the Makefile's is how the CLI stayed outside both.
    assert not [run for run in runs if "mypy" in run]
