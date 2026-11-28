# homebrew-mycelium (angleto/mycelium)

Homebrew tap for the Mycelium personal-productivity tools. The canonical
contents live in this directory; the actual tap repository at
`github.com/angleto/homebrew-mycelium` is a public mirror, refreshed by the
[`mirror-homebrew-mycelium`](../../.github/workflows/mirror-homebrew-mycelium.yml)
GitHub Actions workflow on every release tag of the monorepo (`2.5.1`).

## Usage

```sh
brew tap angleto/mycelium
brew install mycelium-cli
```

Or in one line:

```sh
brew install angleto/mycelium/mycelium-cli
```

## What's here

| Formula | Source | Notes |
| --- | --- | --- |
| `Formula/mycelium-cli.rb` | `cli/` (monorepo) | **Template**. Installs the `mycelium` binary in an isolated Python venv under `libexec`. Requires `rust` as a build-only dep (for `pydantic-core`). |
| `bin/render-formula` | — | Resolves the template against a concrete release tag (downloads the tarball, fills in `__TAG__` + `__SHA256__`). |

## Versioning

`mycelium-cli` is versioned by the monorepo's release tag: the CLI built from
tag `2.5.1` reports `mycelium-cli 2.5.1`. Nothing keeps the number by hand.

- `cli/pyproject.toml` declares the version dynamic; hatch-vcs reads it from
  `git describe` in a clone, or from `.git_archival.txt` in a release tarball
  (git fills it in when it writes the archive: `.gitattributes`, export-subst).
- `cli/src/mycelium_cli/__init__.py` reads it at runtime with
  `importlib.metadata.version("mycelium-cli")`.

## Cutting a release

Tag the release commit (`git tag -a 2.5.1`) and push the branch and the tag.

That tag push triggers, in parallel:

- `ci.yml` (ruff + mypy + tests),
- `build-images.yml` (Docker images → GHCR),
- [`mirror-homebrew-mycelium`](../../.github/workflows/mirror-homebrew-mycelium.yml)
  (renders the formula for the tag and pushes it into
  `angleto/homebrew-mycelium`),
- [`mirror-mycelium-nvim`](../../.github/workflows/mirror-mycelium-nvim.yml)
  (mirrors `nvim/mycelium-nvim/` into `angleto/mycelium-nvim` and tags it
  with the same tag).

Users `brew install angleto/mycelium/mycelium-cli` and get the new version.
No manual mirror step.

## Local smoke (before tagging)

```sh
cd packaging/homebrew-mycelium

# Resolve the template against an existing tag (any release tag works).
bin/render-formula 2.5.1 > /tmp/mycelium-cli.rb

# brew now requires a tap to be a git repo; ad-hoc init is fine.
mkdir /tmp/smoke-tap && cd /tmp/smoke-tap
git init -q -b main
mkdir Formula && cp /tmp/mycelium-cli.rb Formula/
git add -A && git -c user.email=. -c user.name=. commit -q -m smoke

HOMEBREW_NO_AUTO_UPDATE=1 HOMEBREW_NO_INSTALL_CLEANUP=1 \
  brew tap --force angleto/mycelium "file://$PWD"
HOMEBREW_NO_AUTO_UPDATE=1 HOMEBREW_NO_INSTALL_CLEANUP=1 \
  brew install --build-from-source angleto/mycelium/mycelium-cli
mycelium --version && mycelium auth status
brew test angleto/mycelium/mycelium-cli
brew uninstall mycelium-cli && brew untap angleto/mycelium
```

## Refreshing Python resources

The `resource "..." do ... end` blocks pin every transitive Python
dep. They need a refresh only when `cli/pyproject.toml` changes its
direct runtime deps. `homebrew-pypi-poet` cannot resolve `mycelium-cli`
from PyPI (we don't publish there), so install the CLI locally first.
Recent `setuptools` (>=81) dropped `pkg_resources`, so pin it:

```sh
uv venv /tmp/poet-env --python 3.12
VIRTUAL_ENV=/tmp/poet-env uv pip install \
  homebrew-pypi-poet 'setuptools<81' /path/to/mycelium/cli
/tmp/poet-env/bin/poet --resources typer \
  --also rich --also httpx --also platformdirs \
  --also tomli-w --also pydantic > /tmp/mycelium-cli-resources.rb
```

Paste the contents into `Formula/mycelium-cli.rb`, replacing the existing
`resource "..."` blocks. Re-run the local smoke above to verify the
new closure builds.

## Why not `homebrew-core`?

The formula is opinionated (AGPL, narrow audience, fast-moving) so
homebrew-core would reject it on size + popularity grounds anyway.
A personal tap keeps install one-line for users without the friction.
