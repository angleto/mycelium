# ADR-0091: An inbound connector is reached over OAuth, by a client that proves a secret and a person who chose the connector

Status: Accepted (2026-12-04; Angelo chose OAuth over pasting a connector key
into Zapier, and a private Zapier app as the first client)
Relates to: ADR-0086 (inbound connectors; this record is its phase 3),
ADR-0069 (the layered authorization server this record extends), ADR-0028
(identities).

This record decides that an inbound connector can be reached with an OAuth
access token as well as with its `mycelium_ck_` key. The client is a
confidential client a person registered in the settings, the consent page asks
the person which connector the client delivers through, and the tokens are
bound to that connector: one-hour access tokens, single-use refresh tokens
rotated at every refresh, and a refresh token seen twice revokes the grant.

## Context

ADR-0086 gave a connector a long-lived key. Wiring Zapier with it means
copying the key into a Zapier field by hand, where it stays until somebody
remembers to rotate it, and a person who stops using an automation has no
place to see that the automation still holds a working credential.

ADR-0069 already runs an authorization server for AI assistants: client
strategies, a consent page whose Approve and Deny only a person can press,
PKCE, resource indicators. What it does not have is what a server-side client
needs: a client that authenticates with a secret, a token that is not a
permanent assistant credential, and a refresh grant.

## Decision

### 1. Confidential clients, registered by a person

`POST /oauth/clients` takes `confidential: true` and answers once with a
`mycelium_cc_` client id and a `mycelium_cs_` secret. The secret is stored as
a keyed digest with its own domain separator and is shown again only as a new
one (`POST /oauth/clients/{id}/rotate-secret`). There is no dynamic
registration for this kind: a secret is issued to a person, never to whoever
asks. The token endpoint takes the secret by HTTP Basic or in the form body,
and checks it before it looks at the code or the refresh token, so a wrong
secret spends nothing.

A confidential client still needs PKCE and still needs consent every time:
the secret adds to the public client's guarantees and replaces none of them.
Public clients (`mycelium_pc_`) can hold an ingest grant too, without a secret.

### 2. The scope decides the purpose, and the purpose decides the issuer

A request whose scope is exactly `ingest:deliver` is an ingest request; any
other scope is an assistant request; a scope mixing the two is refused with
`invalid_scope`. The purpose is stored on the authorization request at
`/authorize`, the resource indicator is checked against it (an ingest request
names `/api/v1/ingest`, never the MCP endpoint), and at the exchange the
issuer is chosen by it. An assistant consent keeps the credential of ADR-0069;
an ingest consent becomes a grant on a connector.

### 3. The person chooses the connector, and only one they write as

On an ingest request the consent page replaces the scope picker with a
connector picker: one of the person's live connectors whose acting person is
the person approving, or a new one named on the page. A workspace owner may
manage another member's connector but cannot hand it to a client, because the
grant would deliver notes signed by somebody who never consented. The
connector is read again at the exchange; one revoked in between issues
nothing.

### 4. Tokens bound to the grant

A grant (`ingest_oauth_grants`) is one approved consent on one connector; its
tokens (`ingest_oauth_tokens`) are stored as keyed digests.

- Access tokens (`mycelium_cat_`) last one hour and authenticate on
  `/api/v1/ingest` exactly as a connector key does: the delivery acts as the
  connector and its person.
- Refresh tokens (`mycelium_crt_`) last ninety days and are spent on use:
  every refresh returns a new pair.
- A refresh token presented after it was spent revokes the grant and deletes
  every token it issued, the legitimate client's newest pair included (RFC
  9700 §4.14.2): two parties holding one refresh token is what a stolen one
  looks like. Within thirty seconds of the first use the replay is taken for a
  client that retried after losing the response, and gets a fresh pair.
- A refresh token presented by a client other than the one it was issued to
  is refused without revoking: that client never held the grant.

The lookups run in `SECURITY DEFINER` functions, because the tenant is not
known until the token is resolved.

### 5. What ends a grant

The person revoking it on the connector's page, the connector being revoked,
the client being removed (its grants in the same workspace are revoked; its
grants elsewhere stop at the next refresh and their access tokens lapse within
the hour), a refresh-token reuse. The reason is recorded on the grant and
shown with it.

## Alternatives rejected

- **API by Zapier's generic OAuth2 with a public client.** It works without a
  Zapier app, but the client would hold no secret, and the app gives the
  connection a name and a delivery action a person can find in Zapier.
- **Long-lived access tokens with no refresh.** They are the connector key
  with extra steps: nothing expires that a person did not revoke.
- **Reusing the assistant credential of ADR-0069 for ingest.** That
  credential carries MCP scopes and lives as long as the assistant; an ingest
  token must reach one route, through one connector, and expire.
- **A connector chosen by the client.** The client would decide which
  person's name its notes are written under; the person approving must.

## Consequences

- Zapier connects through the private app in `integrations/zapier/`; no key
  is pasted anywhere. The connector key keeps working for clients without
  OAuth (n8n's HTTP Request, scripts).
- The discovery document advertises `refresh_token` and the two secret
  methods. The `ingest:deliver` scope is published by the delivery endpoint's
  own resource metadata (`/.well-known/oauth-protected-resource/api/v1/ingest`),
  not in the authorization server's `scopes_supported`: MCP clients, the
  official SDK among them, request that list whole, and a scope that cannot be
  combined would make every one of them fail. The secret methods now stay advertised
  while hand-registered clients are enabled, even with the assistant secret
  clients switched off.
- A person sees, under each connector, the clients holding a grant on it,
  when each was last used, and revokes them there.

## What this does not cover

- Refresh for AI assistants. Their credential has no expiry; nothing here
  changes that.
- Whether Zapier forwards the PKCE verifier on the token request. The app
  sends it when Zapier provides it; the first real connection is what shows
  whether it does, and a client that omits it is refused, not let through.
- Rate limits on the token endpoint. It has none of its own, for the refresh
  grant as for the code exchange: a refresh token is 256 random bits and a
  wrong guess costs one digest lookup. The per-origin bound of ADR-0069 sits
  on `/authorize`, where a request writes a row.
