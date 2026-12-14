# ADR-0096: A reference is written with an `@`, and only that form is a reference

Status: Accepted (2026-12-05)
Revises: ADR-0038 (the backticked id prefix stops being the way to cite a
task or a note), ADR-0073 (the projection gains the `at` syntax; the chip and
the bare code stay readable until the stored bodies are rewritten).
Relates to: ADR-0055 (the editor's two views), ADR-0068 (one operation
registry for REST and MCP), ADR-0049 (what an agent keeps where).

## Context

A body cited a task or a note in three ways (ADR-0073): a backticked 8-hex
prefix, a bare hex code in prose, and a mention link `[label](@note:<uuid>)`.
Counted on the production corpus on 2026-12-05 (240 notes, 1,722 task
descriptions; comments and agent memory not counted):

| form | occurrences |
| --- | --- |
| backticked code that names a note or a task | 1,915 |
| backticked code that names nothing (commit hashes, digests) | 834 |
| bare code that names something | 2,421 |
| bare code that names nothing | 472 |
| a code inside a fenced block | 339 |
| mention link | 3 |
| `@` followed by a hex code | 0 |
| `@` followed by a name (`@handle`, `@media`) | 43 |

A backtick says "this is code", not "this is a reference": a third of the
backticked codes are hashes, and the editor styled every one of them as a
pending chip until the server answered. A bare code was text that became a
reference only if it happened to match something. A pasted commit hash was
taken for a platform id, which is what the owner reported.

A body cites five kinds of thing: notes, tasks, people and agents, web pages,
attachments. The marker was chosen against all five, and against what
neighbouring systems do: kiwiprocess writes `@CODE` for its entities and
`@user:<uuid>` for people; Mycelium already writes `@handle` for people and
agents; Notion and Linear use one `@` for people, pages and issues; GitHub
uses `@` for people, `#123` for issues, and recognises commit hashes by shape,
which is the behaviour being removed here.

Alternatives rejected:

- `#7d101690`: `#` is the near-universal tag marker, is a heading at the start
  of a line, and is a URL fragment.
- `@id:7d101690`: longer, and says nothing the eight hex digits do not.
- `@task:` / `@note:` mandatory: whoever pastes an id often does not know its
  kind, and does not need to: tasks and notes share the UUID space and
  `/lookup` tells them apart. Among the 1,963 notes and tasks of the
  workspace no 8-hex prefix was shared (counted 2026-12-05). The typed form is
  kept, optional, for when disambiguation is wanted.

## Decision

### D1. The grammar

| what | short form | typed form, optional |
| --- | --- | --- |
| note or task | `@7d101690`, a UUID cut after a group, or the full UUID | `@note:7d101690`, `@task:7d101690` |
| tag | | `@tag:<code>` |
| person or agent | `@handle` | `@user:handle` |
| web page | an ordinary Markdown link | |
| attachment | `[name](/attachments/<id>/download)` or `![]()`, as before | |

- An untyped code names a task or a note. A typed code names only its kind:
  a typed code that matches an entity of another kind is a **broken**
  reference, never a reference to the other entity.
- A type Mycelium does not know (`@foo:7d101690`) stays text.
- Case does not matter (`@Task:7D101690`).

### D2. Only that form is a reference

- A bare code is text, like any other word. A backticked code is code.
- Nothing inside inline code, a fenced block, maths, raw HTML, a link (label
  or destination), an image or a URL is read.
- The `@` must not follow a letter, a digit, `_`, `.`, `/`, `-` or another
  `@` (`name@cafe1234.com` is an address), and the code must not run on into a
  longer hex, word or dashed token.

The backticked chip and the bare code were projected (ADR-0073) until task
17013870 rewrote the stored bodies to `@` (production, 2026-12-14: 2,822
bodies, none naming less). Since then they are not references anywhere: the
projection, the editor and the reading view treat them as code and text,
migration 0093 removed the rows recorded under the old rule and narrowed the
CHECK to `at` and `mention`, and only the migration's own reader
(`extract_legacy_references`) still recognises them, for its undo.

### D3. One grammar, three readers, one corpus

The server (`core/src/mycelium_core/services/reference_extract.py`, syntax
`at` in `body_reference`), the read view (`web/src/lib/remarkEntityRefs.ts`)
and the editor (`web/src/lib/markdownSource/entityChips.ts`, table cells in
`widgets.ts`) read the same shared corpus,
`web/src/shared/fixtures/body_references.json`. A disagreement between any
two of them is a failing test on the side that disagrees. The boundary rule of
D2 lives in one client function, `findAtRefs` (`web/src/shared/prefix.ts`),
mirrored by `_AT_RE` on the server.

`body_reference.token` keeps the type a reference was written with
(`task:7d101690`), so a recheck asks the same question the first resolution
did (migration 0052 widens the column to 48 characters).

### D4. A handle never has the shape of a code

`@handle` and `@7d101690` share the `@`. A handle minted from a seed that
reads as a code (`deadbeef`, `cafe1234-beef`) gets a `-u` suffix, which no
code can end with (`core/src/mycelium_core/services/actors.py`). The five
handles in the workspace on 2026-12-05 are not code-shaped.

### D5. What the typeaheads insert

- `@` and a query searches tasks, notes and people, and inserts `@<8 hex>`
  or `@handle`.
- `@task:`, `@note:`, `@tag:`, `@user:` and a query search only that kind
  and insert the typed form: writing the type is how a reference says what
  it names, so it is kept. A tag is offered only typed, since an untyped code
  cannot name one.
- `[[` and a query inserts `@<8 hex>`.

### D6. Agents learn it from the server

The MCP server instructions state the form, because agents otherwise learn
the convention from the bodies they read, which until task 17013870 still
hold the older ones.

## Consequences

- A commit hash, in backticks or bare, is no longer a pending chip or a
  reference.
- Until the migration runs, a body can hold both forms; both resolve, and the
  `@` form is the only one written.
- A person's `@handle` is read as text: it has no chip and no backlink yet.
  The single chip with its hover bar (task dd291bc6) is where people, tags,
  pages and attachments get one look.

## What this does not cover

- The migration of stored bodies (task 17013870): a dry run reviewed by a
  person, then a versioned, reversible rewrite. Done on 2026-12-14; see D2.
- The chip's hover bar (preview, pin, copy) and keyboard access (task
  dd291bc6).
- In-place editing of tables and blocks in the visual view (task 93e55255).
- Comments and agent memory were not counted in the corpus above.
