# Architecture

Python monorepo + TypeScript frontend.

## Components

- `core/`: domain + the **single service layer** (business logic, RBAC,
  state machine, scheduler, advisory planning engine (feasibility +
  ranking + constrained selection), budgets, memory engine, SDI XML
  generation/validation, mandate and conservation). Single source of
  truth.
- `api/`: FastAPI, REST + WebSocket. Thin adapter over the service
  layer.
- `mcp/`: MCP server (Python SDK). Thin adapter, co-equal to `api/`.
- `agent-harness-adapters/`: how the coding-agent harnesses are read and
  answered, one adapter for each, and the closed types `core/` and `cli/`
  share about them (ADR-0134, decision 10). It depends on nothing, because a
  hook imports it on every tool call.
- `web/`: React/TS SPA (lists/board/calendar, graph, Gantt, email
  triage, invoices, reports). Types generated from OpenAPI.
- `worker/`: jobs (IMAP sync, scheduler, memory/promotion/re-embedding,
  recurrences, reminders).
- `sdi-inbound/`: an always-on SOAP service with mutual TLS for push
  SdI notifications (not a polling worker).
- `db`: PostgreSQL with `pgvector`. SQLAlchemy + Alembic. `org_id`
  everywhere, mandatory RLS, memory partitioned by `org_id`.
- `cache/broker`: Redis (job queue, pub/sub for WebSocket).
- connectors: Gmail OAuth2; Proton Bridge sidecar (arm64); generic
  IMAP; `SdiChannel`; `ConservationProvider`; `Embedder`/`LLMProvider`
  (bitvision_phoenix pattern); `PaymentEventMapper` (inbound payment
  connectors, ADR-0051).

## Diagram

```
 Claude → mcp/ ─┐
                ├─► core/ (service, RBAC, scheduler, memory, SDI) ─► PG+pgvector (part. per org, RLS)
Browser → web/ ─┤          ▲                                    ▲
      REST/WS   │          │                                    │
              api/ ────────┘                                    │
                │                                               │
            worker/ ── IMAP · scheduler · memory/re-embed · recurrences · reminders
                │
   sdi-inbound/ (SOAP mutual-TLS, push SdI notifications)
   connectors: Gmail · Proton Bridge · SdiChannel · Conservation · Embedder
               · PaymentEventMapper (inbound provider webhooks -> FatturaPA)
```

## Architectural principles

- `api/` and `mcp/` contain no business logic: they are two thin
  adapters over the same `core/`. GUI and MCP stay genuinely co-equal
  and do not diverge.
- MCP is served by the API process (`/mcp`, `/mcp/registry`). The stdio
  transport, `python -m mycelium_mcp.main` started by an MCP client, is a
  bridge to `/mcp/registry` over HTTP with an agent token, and holds no
  database credential (ADR-0117): every MCP call crosses the same server.
- Enforcement of RBAC, the state machine, workspace isolation and
  optimistic concurrency is in the service layer: it is the single
  choke point crossed by GUI, REST and MCP.
- Pluggable abstractions (`SdiChannel`, `ConservationProvider`,
  `Embedder`, `LLMProvider`, `PaymentEventMapper`) with a DB-driven
  factory and neutral DTOs, reusing the bitvision_phoenix pattern (see
  [ADR-0012](adr/0012-llm-embedder-abstraction.md) and
  [references.md](references.md)). The inbound payment connector
  (ADR-0051) is the newest boundary of this shape: a Protocol plus a
  registry keyed on the connector's `provider` column, with a mapper per
  provider (`stripe`) and one for Mycelium's own published contract
  (`mycelium`, [payment-connector-contract.md](payment-connector-contract.md)),
  so the vendor's vocabulary never reaches the fiscal code.
- v1 deploy: Docker Compose on a cloud ARM node; K8s-ready design.
- The API, the worker and the migration run from one image, the backend's,
  each with its own command, since they share the source and the
  environment. The image's build fails if the API or the worker cannot start
  from it. The commands are in the [README](../README.md#released-images).

## Monorepo layout (indicative)

```
mycelium/
  agent-harness-adapters/ # how a coding-agent harness is read and answered,
               # and the closed types core and cli share (ADR-0134). Standard
               # library only; imports nothing of the others.
  core/        # domain + service layer (Python package)
  api/         # FastAPI REST + WebSocket
  mcp/         # MCP server
  sdi-inbound/ # inbound SdI SOAP service
  worker/      # background jobs
  web/         # React/TS SPA
    src/shared/  # rules that belong to the API, not to a client:
                 # the error envelope, the entity code, the recents
                 # contract, the query grammar, the generated types.
                 # Compiled into the extension as well; imports nothing.
  extension/   # Chrome MV3 extension (own lockfile, no runtime deps)
  cli/         # `mycelium` command-line client
  nvim/        # `mycelium-nvim` editor plugin
  deploy/      # Docker Compose, config, migrations
  docs/        # this documentation
```

Four adapters over one domain: the SPA, the CLI, the editor plugin and the
browser extension. None holds business logic (ADR-0001), and the two that
share a language share the rules that belong to the API rather than to
either of them (`web/src/shared`, ADR-0057).
