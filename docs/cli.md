# CLI, Neovim and browser integration

Three adapter surfaces ship alongside the SPA, all **thin clients over
the REST API** (no business logic):

| Surface | Source | Install |
| --- | --- | --- |
| `mycelium` CLI | [`cli/`](../cli/README.md) | `brew install angleto/mycelium/mycelium-cli` |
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
  `flow … --json` via `vim.system()`. One source of truth for auth,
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

## Packaging

CLI and plugin share **the monorepo's release tag**. When you cut
Mycelium `v2.0.6`, two mirror workflows fire on the tag push:

- [`mirror-homebrew-mycelium`](../.github/workflows/mirror-homebrew-mycelium.yml)
  renders [`packaging/homebrew-mycelium/Formula/mycelium-cli.rb`](../packaging/homebrew-mycelium/Formula/mycelium-cli.rb)
  for the tag: it builds the sdists of the CLI and of the package it
  depends on, [`agent-harness-adapters`](../agent-harness-adapters/README.md),
  publishes them as assets of the tap's release for that tag, resolves the
  template's placeholders from those files, and pushes the result into
  `github.com/angleto/homebrew-mycelium`. Users `brew install
  angleto/mycelium/mycelium-cli` and pick up the new version, downloading
  the sdists from the tap and nothing from this repository.
- [`mirror-mycelium-nvim`](../.github/workflows/mirror-mycelium-nvim.yml)
  copies [`nvim/mycelium-nvim/`](../nvim/mycelium-nvim/) into
  `github.com/angleto/mycelium-nvim` and re-tags it `v2.0.6` too, so
  lazy.nvim can pin a version.

The CLI version is single-sourced in `cli/pyproject.toml` (read at
runtime via `importlib.metadata`), so a tag bump is the only edit
required for a release. `Formula/mycelium-cli.rb` installs the CLI in an
isolated `libexec` venv (keeps system Python tidy and pins deps
without colliding with other formulae).

## Bootstrapping and managing host hooks (`agent_setup`)

Call the server's `agent_setup(host)` tool (or `GET /methods/agent-setup?host=<host>`)
for one of the closed set of supported hosts (`claude_code`, `codex`,
`gemini_cli`, `agy`). It returns the server build identity (matching
`/api/buildinfo`), the public kit archive URL and SHA-256 for a tagged release,
manual review notices (`codex`, `agy`), the trusted kit bootstrap boundary, and
these idempotent commands:

- `mycelium session install-hooks --host <host> --apply` — updates kit-owned
  hook entries in place, deduplicates repeated entries, writes atomically
  preserving symlinks, and never touches global instruction files
  (`CLAUDE.md`, `AGENTS.md`, `GEMINI.md`).
- `mycelium session uninstall-hooks --host <host> --apply` — removes all and
  only kit-owned hook entries (dry-run without `--apply`).
- `mycelium doctor` — verifies installed hook state against the same shared
  `mycelium_cli.plugin_state` model.
