# Mycelium for Zapier (private integration)

A private Zapier Platform CLI integration that delivers notes and tasks to a
Mycelium inbound connector over OAuth (docs/adr/0091). One action,
**Deliver to Mycelium**, posts to `POST /api/v1/ingest`. The person connects
once by approving a consent page in Mycelium, where they choose the connector
the connection may deliver to. Nobody copies a key into a zap.

## How it authenticates

- OAuth v2 authorization code with PKCE (`enablePkce: true`) and automatic
  refresh (`autoRefresh: true`), scope `ingest:deliver`.
- The client is confidential. `CLIENT_ID` and `CLIENT_SECRET` live in the
  integration's Zapier environment, never in this repository, and are sent
  in the token request body (`client_secret_post`).
- Access tokens (`mycelium_cat_…`) last one hour. Refresh tokens
  (`mycelium_crt_…`) rotate: each refresh returns a new one, which this
  integration always stores. A refused refresh marks the connection expired,
  and the person reconnects.
- The connection test posts an empty delivery. Mycelium authenticates the
  token before validating the body, so `422` means the token is valid and
  nothing was written, and `401` means it is not. See the comment in
  `authentication.js` for the alternatives this rejects.

## One-time setup (Angelo)

1. `npm install`, then `npx zapier-platform-cli login` and
   `npx zapier-platform-cli register "Mycelium"` from this directory. Zapier
   prints the app id. The redirect URI it will use has the form
   `https://zapier.com/dashboard/auth/oauth/return/App<ID>CLIAPI/`
   (`npx zapier-platform-cli describe` shows it).
2. In Mycelium, Settings > Connections, create a **confidential** OAuth client
   named "Zapier" with exactly that redirect URI. The secret is shown once.
3. Put both values in Zapier's environment for the version you push, so they
   never enter the repository:

   ```sh
   npx zapier-platform-cli env:set 1.0.0 CLIENT_ID=mycelium_cc_… CLIENT_SECRET=…
   ```

4. `npx zapier-platform-cli push`.
5. In a zap, add **Mycelium > Deliver to Mycelium**, connect, and on Mycelium's
   consent page pick (or create) the connector.

## Tests

```sh
npm install
npm test
```

The tests run the integration through `zapier-platform-core`'s app tester
with `nock`. They do no network I/O. They also validate the whole definition
against `zapier-platform-schema` at the same version as core.

## The Plaud zap

Plaud **Transcript & Summary Ready** -> Mycelium **Deliver to Mycelium**:

| field | value |
|---|---|
| External reference | `plaud:` + Plaud `create_time` |
| Title | Plaud `title` |
| Text | Plaud `summary`, a separator, then Plaud `transcript` |
| Kind | note |
| Note kind | voice |
| Tags | one of `call`, `meeting`, `memo` when the zap knows it; empty otherwise |

The connector itself carries `inbox` in its tags for items that name no
project (docs/adr/0092), so every recording arrives in the inbox and leaves it
when a person removes the tag. Tags are applied when the note is created and
never on a later delivery, so a re-summary does not put `inbox` back. The tags
must already exist in Mycelium: an unknown name is refused, not created.

What was measured on 2026-12-04, and why the reference is `create_time`:

- The trigger delivers only `title`, `transcript`, `summary` and
  `create_time`. There is no recording id and no link.
- `create_time` is the recording's start time in local time, labelled `Z`
  (`09:31:22Z` for a recording that started at 08:31:22 UTC). It is a property
  of the recording, so a re-transcription or a re-summary (the trigger fires
  for both) carries the same value. Delivering again then updates the same
  note.
- Plaud's own file id (`f_…`) appears only inside `plaud://source?…fileId=f_…`
  citation links in the summary, and only when the summary has citations.
  It cannot be the reference, because a summary without citations would
  produce a different reference for the same recording.
- Charts in the summary arrive as `plaud://image?…` references, not images,
  and are not retrievable through Zapier.

## Pinned versions

| package | version | why this one |
|---|---|---|
| `zapier-platform-core` | 19.3.0 | Latest release (2026-10-30). Its schema has `enablePkce` (PKCE built in since platform 14.0.0). |
| `jest` | 30.5.2 | Latest release (2026-09-18). |
| `nock` | 14.0.17 | Latest 14.x (2026-07-30). nock 15 is ESM-only and jest 30 cannot `require` it on Node 20 without a transform. |
