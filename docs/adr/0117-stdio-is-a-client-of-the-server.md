# ADR-0117: stdio is a client of the server, and holds no database credential

Status: Proposed (2026-12-11, task 6568cd4d, decision 2bd90419 on the task).
Amends the stdio part of [ADR-0066](0066-a-person-decides-an-agent-carries-it-out.md)'s
amendment of 2026-12-08, rewritten 2026-12-09. Relates to:
[ADR-0001](0001-architecture-monorepo-python-service-layer.md) (one service
layer, surfaces as adapters), [ADR-0115](0115-every-write-by-a-model-names-its-worker.md)
(the worker a model writes as).

This record decides where the MCP stdio transport runs its tools, what the
process a model's client starts holds, and how a person configures it.

## Context

Until this record the stdio entry point (`python -m mycelium_mcp.main`)
served the tool registry in-process: it called the services, opened its own
database sessions, and so needed the database credential, read from the
`.env` of the checkout it ran from. That process is started by the model's
client, as the same OS user, and a model can read its environment and the
files next to it.

The second verification of task 6568cd4d measured what that gives a model
(2.6 at b44ec976): with the application role's credential, a session sets
`app.current_actor_kind` to `human_api` for itself, and a model so decided
its own proposal and wrote the person's act directly, one row each. The
guards of ADR-0066 hold on every path that goes through the server; a model
holding the credential does not go through the server.

## Decision

- **The stdio process is a bridge.** It reads two values from its
  environment, the address of the server's MCP registry endpoint
  (`MYCELIUM_MCP_URL`, `<origin>/mcp/registry`) and an agent token
  (`MYCELIUM_MCP_AGENT_TOKEN`), and forwards every JSON-RPC message it reads
  on stdin to that address with the token as its bearer, writing the answer
  to stdout. It imports nothing that reaches the database.
- **The server serves the registry over HTTP** at `/mcp/registry`, inside
  the `/mcp` mount and behind the same bearer middleware as the gateway
  (`server_http.RegistryView`). On every request it authenticates the token
  and publishes it as the caller (`acting_as`); every call meets the
  gateway's scope gate (`scope_refusal`) before the tool; `tools/list` shows
  only the tools the scope permits; `initialize` tells the client only of
  tools it may call (`registry_instructions`, built per request because the
  transport is stateless); a call that passes a `token` argument is refused
  with what to configure. The tools are the registry's, one implementation
  for both transports.
- **The process refuses to start with a database credential in its
  environment**: a variable this repository uses for one
  (`MYCELIUM_DATABASE_URL*`, `MYCELIUM_DB_APP_PASSWORD`), libpq's
  (`DATABASE_URL`, `PGPASSWORD`), or any value that is a PostgreSQL URL with a
  password (`auth.stdio_database_credential`). It also refuses a credential
  that is not an agent token before sending it anywhere
  (`auth.stdio_agent_token`), a missing address (`auth.stdio_url`), and a
  token or an address the server does not accept, checked with a `ping`
  before the client is answered.
- **The web app's snippet** (Connectors, MCP) writes both values: the token
  it mints and the registry address of the origin the page is served from
  (`mcpRegistryUrl`).

## Why a bridge to a second endpoint, and not to the gateway

The candidate with the least code forwards the client's JSON-RPC to the
existing `/mcp` endpoint. Measured on the SDK in use (`mcp` 1.27.1), it would
change what a stdio client sees: `/mcp` serves the gateway, four meta-tools,
whose instructions tell the client that every other tool is called through
`execute_tool`. A stdio client that calls `whoami` by name, as every
configuration written so far does, would be told the tool does not exist.
Serving the registry itself at a second path keeps the stdio surface what it
was, every tool by name, while the tools, the gate, the caller and the
instructions stay the server's.

What the SDK offers for the bridge: `mcp.server.stdio.stdio_server` reads and
writes the framing, and the bridge posts each message itself with `httpx`.
The SDK's own streamable HTTP client was not used: read in its source
(`mcp/client/streamable_http.py`, `_handle_post_request`), a refusal (`401`)
is raised by `raise_for_status` inside the task that sends the request, and
no answer reaches the caller of that request. The bridge answers such a call with a
JSON-RPC error that carries what the server said.

What is kept and what is lost, against the in-process server:

| | in-process (before) | bridge (now) |
|---|---|---|
| instructions | the whole text | only the parts naming tools the scope permits |
| `tools/list` | filtered by scope | filtered by scope, on the server |
| scope refusal, token refusal | structured envelope | the same envelope, from the server |
| a refusal the tool raised | `isError` with the message | the same, from the server |
| an error nobody handled | `isError` with the text of the exception | `isError` with the code `internal` and a correlation id, from the server, which logs it (task bc8fb35b) |
| a revoked token | refused on the next call | refused on the next call (`401`, as a JSON-RPC error) |
| server-initiated messages | none used | none: the endpoint answers in JSON, one message per call |
| works without the server | yes, against a database | no: the server must be reachable |

## Consequences

- A person configures stdio with an address and a token, from any checkout
  of the repository, with no `.env`: the process never needs the database.
- `make run-mcp` and every test that starts the process give it the address
  and the token only. A developer who exports the database variables in the
  shell that starts the model's client gets a refusal instead of a process
  that carries them.
- stdio costs an HTTP round trip per call, on loopback when the server runs
  on the same machine.
- The registry endpoint is a public surface: anyone with an agent token can
  list every tool its scope permits with their schemas, which `search_tools`
  and `describe_tools` already give on the gateway.

## What this does not cover

- **A model that reads a credential from elsewhere on the machine.** The
  bridge holds none, but a server's own checkout on the same machine, with
  its `.env`, is readable by a model running as the same OS user. Running the
  server and the model as the same user is the operator's choice, outside
  what this process can see.
- **Whoever holds the API's own database credential.** The database trusts
  the session settings of its application role; a holder of that role's
  password can claim to be a person. That is a property of the server's
  deployment, opened as a task of its own, not of stdio.
- **The person's web session.** It is a bearer token the browser keeps in its
  storage, on disk, readable by a process of the same user (ADR-0066,
  limits).

## Alternatives rejected

- **Keep stdio in-process with a credential of lower privilege.** Any role
  the process holds is one a model holds: a role that cannot set the actor
  kind cannot serve the tools either, since the tools set it.
- **A development exception that keeps the credential in the environment.**
  The model's client is started from the developer's shell, so the exception
  is the defect, in the place where it is most often run.
- **Forward to the gateway.** See above: the stdio surface would change for
  every configured client.
