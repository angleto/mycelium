# CLI, Neovim and browser integration

Three adapter surfaces ship alongside the SPA, all **thin clients over
the REST API** (no business logic):

| Surface | Source | Install |
| --- | --- | --- |
| `mycelium` CLI | [`cli/`](../cli/README.md) | macOS: `brew install angleto/mycelium/mycelium-cli`<br>Linux: `uv tool install` or `venv` + `pip` (see [Installing and upgrading](#installing-and-upgrading)) |
| `mycelium-nvim` plugin | [`nvim/mycelium-nvim/`](../nvim/mycelium-nvim/README.md) | `lazy.nvim` block, see plugin README |
| Browser extension | [`extension/`](extension.md) | Settings → Browser extension, in the app |

## Why a CLI

- Stay in tmux + Neovim for capture-heavy workflows; the SPA stays for
  dense screens (invoicing, calendar grid).
- Scriptable: `mycelium task list --json | jq …`, tmux keybinds, shell
  functions, cron capture, etc.
- Same auth model as the MCP / SPA: agent tokens (PAT), bound per
  workspace, revocable from `/agent-tokens`.

## Design constraints (carried over)

- **No new HTTP routes, no new auth flow.** The CLI mints an agent
  token via `POST /agent-tokens` after a normal email/password login,
  then uses it like any other client.
- **No client-side i18n catalog.** The CLI follows
  [mycelium-english-i18n-rule](../README.md#i18n): user-facing strings live
  in English; server errors surface their MessageCode + message
  verbatim. The Neovim plugin renders strings from the CLI's `--json`
  output, so they inherit the same policy.
- **The plugin does not embed an HTTP client.** It shells out to
  `mycelium … --json` via `vim.system()`. One source of truth for auth,
  one binary to update.

## Auth flow

```
mycelium auth login -u https://mycelium.xeno.garden
   │
   ▼  POST /auth/login   (+ /auth/login-mfa if 401 auth.mfa_required)
   ◇  JWT in memory
   │  GET  /auth/me      (identity)
   │  GET  /workspaces   (pick workspace)
   ▼  POST /agent-tokens  (X-Workspace-Role: owner, scope=cli, ttl_days=365)
   ◇  PAT (mycelium_at_…) saved to ~/.config/mycelium/credentials.toml (0600)
```

Subsequent commands use `Authorization: Bearer mycelium_at_…` +
`X-Workspace-Id: <bound workspace>`. Logout revokes the PAT
server-side (`DELETE /agent-tokens/{id}`) and deletes the local file.

## Installing and upgrading

The exact CLI install and upgrade commands matching the running server
release are returned dynamically by the `agent_setup(host)` MCP tool (and
`GET /methods/agent-setup?host=<host>`) under `cli_install`, built from the
same live release tag as `/api/buildinfo`.

### macOS (Homebrew)

```sh
# Install
brew install angleto/mycelium/mycelium-cli

# Upgrade
brew update && brew upgrade angleto/mycelium/mycelium-cli
```

### Linux (`uv` or `venv` + `pip`)

Fetch the matching release archive URLs (`kit_artifact.adapters_url` and
`kit_artifact.url`) from `agent_setup(host)` (or use the ready-made commands
in `cli_install.linux_uv_install` / `cli_install.linux_pip_install`):

```sh
# Recommended: uv tool (install or upgrade)
uv tool install --upgrade --python 3.12 \
  --with <adapters_url> \
  <url>

# Alternative: dedicated venv + pip
python3 -m venv ~/.local/share/mycelium-cli && \
  ~/.local/share/mycelium-cli/bin/pip install --upgrade <adapters_url> <url>
```

### After installing or upgrading

Refresh host hooks idempotently and verify CLI/server parity:

```sh
mycelium session install-hooks --host <host> --apply
mycelium doctor
```

### Connecting this machine to your approved methods release

Once a methods release is active on the server, connect the machine with a
read-only credential (approved in Settings → Methods):

```sh
mycelium methods connect
mycelium methods sync
mycelium methods status
```

To remove the local credential later (and revoke server-side in Settings → Methods):

```sh
mycelium methods disconnect
```

## Packaging

CLI and plugin share **the monorepo's release tag**. When a release tag is
pushed (for example `2.8.1`), two mirror workflows fire:

- [`mirror-homebrew-mycelium`](../.github/workflows/mirror-homebrew-mycelium.yml)
  renders [`packaging/homebrew-mycelium/Formula/mycelium-cli.rb`](../packaging/homebrew-mycelium/Formula/mycelium-cli.rb)
  for the tag: it builds the sdists of the CLI and of the package it
  depends on, [`agent-harness-adapters`](../agent-harness-adapters/README.md),
  publishes them as assets of the tap's release for that tag, resolves the
  template's placeholders from those files, and pushes the result into
  `github.com/angleto/homebrew-mycelium`. macOS users install and upgrade via
  Homebrew; Linux users install those same published sdists via `uv tool` or
  `venv` + `pip`.
- [`mirror-mycelium-nvim`](../.github/workflows/mirror-mycelium-nvim.yml)
  copies [`nvim/mycelium-nvim/`](../nvim/mycelium-nvim/) into
  `github.com/angleto/mycelium-nvim` and re-tags it with the same release
  tag, so lazy.nvim can pin a version.

The CLI version is single-sourced in `cli/pyproject.toml` (read at
runtime via `importlib.metadata`), so a tag bump is the only edit
required for a release. `Formula/mycelium-cli.rb` installs the CLI in an
isolated `libexec` venv (keeps system Python tidy and pins deps
without colliding with other formulae).

## Bootstrapping and managing host hooks (`agent_setup`)

Call the server's `agent_setup(host)` tool (or `GET /methods/agent-setup?host=<host>`)
for one of the closed set of supported hosts (`claude_code`, `codex`,
`gemini_cli`, `agy`). It returns the server build identity (matching
`/api/buildinfo`), the public kit archive URLs and SHA-256s for a tagged
release, dynamic per-OS CLI install/upgrade commands (`cli_install`),
manual review notices (`codex`, `agy`), the trusted kit bootstrap boundary,
and these idempotent commands:

- `mycelium session install-hooks --host <host> --apply` — updates kit-owned
  hook entries in place, deduplicates repeated entries, writes atomically
  preserving symlinks, and never touches global instruction files
  (`CLAUDE.md`, `AGENTS.md`, `GEMINI.md`).
- `mycelium session uninstall-hooks --host <host> --apply` — removes all and
  only kit-owned hook entries (dry-run without `--apply`).
- `mycelium doctor` — verifies installed hook state against the same shared
  `mycelium_cli.plugin_state` model.
