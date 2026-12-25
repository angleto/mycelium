"""An image is built only if the processes that run from it can start from it.

The worker runs from the backend's image (`python -m mycelium_worker.main`), and
until 2026-12-25 it had an image of its own whose build imported
`mycelium_worker`. That package holds a docstring: neither that check nor the
backend's, which imported `mycelium_api`, would have seen a module of the service
that does not import. Both also ran in the builder stage, and the final stage is
an allowlist: what it does not copy is missing from the image that ships, and a
check above it passes all the same (`/app/docs` was lost that way).

So the check imports the modules the processes start with, in the final stage,
after its last copy. This reads the Dockerfiles and the pipeline; what the import
finds is the build's to say. The check itself was run on 2026-12-25 against what
the final stage copies: see the comment beside it in docker/backend.Dockerfile.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _final_stage(name: str) -> list[str]:
    """The instructions of the last stage, comments out and continuations joined."""
    text = (ROOT / "docker" / f"{name}.Dockerfile").read_text(encoding="utf-8")
    lines = [line for line in text.splitlines() if not line.lstrip().startswith("#")]
    instructions = [line for line in "\n".join(lines).replace("\\\n", " ").splitlines() if line]
    last_from = max(i for i, line in enumerate(instructions) if line.startswith("FROM "))
    return instructions[last_from:]


def _imported_after_the_last_copy(name: str) -> set[str]:
    stage = _final_stage(name)
    last_copy = max(i for i, line in enumerate(stage) if line.startswith(("COPY ", "ADD ")))
    found: set[str] = set()
    for line in stage[last_copy + 1 :]:
        check = re.fullmatch(r'RUN +(?:[A-Z_]+=\S+ +)*python -c "([^"]*)"', line.strip())
        for node in ast.walk(ast.parse(check[1])) if check else ():
            if isinstance(node, ast.Import):
                found |= {alias.name for alias in node.names}
    return found


@pytest.mark.parametrize(
    ("image", "started"),
    [
        ("backend", {"mycelium_api.main", "mycelium_worker.main"}),
        ("sdi-inbound", {"mycelium_sdi_inbound.main"}),
    ],
)
def test_the_build_imports_what_each_process_starts_with(image: str, started: set[str]) -> None:
    """Seen failing on the Dockerfiles before this test: neither final stage imported anything."""
    assert started <= _imported_after_the_last_copy(image)


def test_the_pipeline_builds_every_dockerfile_and_nothing_else() -> None:
    """Seen failing with docker/worker.Dockerfile gone and `worker` still in the loop."""
    workflow = (ROOT / ".github/workflows/build-images.yml").read_text(encoding="utf-8")
    loop = re.search(r"^ *for c in ([a-z -]+); do$", workflow, re.MULTILINE)
    assert loop, "the loop over the images is not where this test reads it"
    images = {path.name.removesuffix(".Dockerfile") for path in ROOT.glob("docker/*.Dockerfile")}
    assert set(loop[1].split()) == images
