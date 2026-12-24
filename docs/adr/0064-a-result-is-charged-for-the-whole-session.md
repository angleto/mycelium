# ADR-0064: An MCP result is charged for the whole session, so the default shape is the cheap one

Status: Accepted (2026-09-17)
Relates to: ADR-0038 (the 8-hex short id, whose input half this completes),
ADR-0049 (working memory stays with the caller — this is what makes the
caller's context the scarce resource), ADR-0028 (identities and handles, which
is why a handle can replace the uuid beside it).

## Context

The dynamic-toolset gateway was built on the observation that an MCP client
pays for `tools/list` on every request, and it cut that payload from ~21k
tokens to ~1k. That framing was right about the mechanism and wrong about where
the money was.

Measured on 2026-09-17 over 32 recorded client sessions on this repository
(18,819 assistant turns, 721 gateway calls, tokenized with cl100k):

| | |
|---|---|
| result tokens | 553,547 (17,298 per session) |
| result token-turns (tokens x turns the result then sits in context) | 494.5M |
| static `tools/list` + instructions | 1,356 tokens per request |
| static share of this server's context weight | **4.9%** |

A tool result is not read once. It enters the caller's context and is re-read
on every subsequent turn of the session, so its true cost is its size times its
residency. That is why `whoami` — twelve calls in the whole corpus — carried
10% of the weight: it is called at turn 1 and sits there for a thousand turns.
Four tools carried 77%: `get_task` (30.6%), `search` (23.6%), `list_tasks`
(12.8%), `whoami` (10.1%).

What those payloads were made of is the rest of the context. Long text fields
were 29.1% of all result tokens; raw uuids 21.3%, of which **90% were never
passed back to anything**; JSON indentation 12.3%; fields identical on every
row of a page 15.7% of all row tokens.

The surface already had the right mechanisms and nobody was reaching them.
`memory_search` had capped recall text with a `text_truncated` marker since it
was written. Capability tokens (`get_text_block_capability` and its siblings)
return a `curl` that writes content to a FILE, costing no tokens at all: used
three times in 32 sessions, while `get_task` shipped 147,990 tokens of
description inline. `fields=` projection existed on `list_tasks` and was used
in none of the 721 calls.

That is the pattern this ADR is about. An efficiency that has to be asked for
is an efficiency nobody gets.

## Decision

**The default shape of a result is the cheap one, and the expensive one is
asked for by name.** Five changes, each with the measurement that decided it in
the code beside it.

**1. One compact copy on the wire.** `execute_tool` returns a `TextContent`
holding compact JSON. FastMCP renders a non-`str` return with `indent=2`, and
`execute_tool` was the only meta-tool reaching that path (`search_tools` and
`describe_tools` annotate a `list[dict]` return and therefore travel as compact
`structuredContent`). A `TextContent` also keeps the payload at ONE copy: a
structured return sends it twice and leaves the client to decide which copy it
charges for.

**2. The order is the ranking.** `score` and `scores_by_stage` on `search` and
`memory_search`, and `rrf` in the `whoami` recall, are emitted only under
`explain=True`. They are for auditing recall, not for reading results.

**3. A field nobody can read or reuse is not emitted.** `model_id` is hoisted
to the response `meta` and returns to the rows only when a page genuinely mixes
models. `blob_id` survives only on `kind='blob'` hits, where it is the row's
only handle. `workflow_id` leaves the lean task row: it answers a question
about the page. `assignee_id` / `owner_id` leave it too, since that shape
resolves no handles and emitted a pair of unreadable uuids; on `get_task` the
id survives only where the handle did not resolve. `ts_headline`'s `<b>` markup
is stripped in the MCP adapter, and kept for the SPA that renders it.

**4. A long description is capped and says so.** `get_task` returns the first
1,200 characters with `description_truncated` and the full `description_chars`,
the contract `_blob` has always had. Two ways to the whole text, named in the
tool's own description: `get_text_block_capability`, which writes it to a file
and costs nothing, and `full_description=True`, which inlines it. The
work-handing tools (`task_pull` / `task_claim` / `task_offer` /
`task_decline`) are NOT capped: the description is the brief they exist to
deliver.

**5. Task and note ids travel short, and the gateway owns both halves.** The
ADR-0038 8-hex prefix is what a task or note id looks like on this surface, and
`execute_tool` expands one back to a uuid before dispatch. A uuid costs ~23
tokens and a prefix ~4.

The last one has a rule about WHERE that is the whole of its safety. Both
halves live in `gateway.py`: shortening and expansion are one convention, and
a surface that emits an identifier it cannot consume is broken. The walk is
narrow — a key that names its kind (`task_id`, `note_id`, ...), the bare `id`
at the top level or in the rows of a top-level `items` / `hits` / `open_tasks`
list for the tools in `_ENTITY_ROW_TOOLS`, plus the multiplexer arguments whose
kind is decided by a sibling (`resource_id` under `kind`, `parent_id` under
`parent_kind`). Nothing deeper is touched, which keeps `get_note`'s `parts[].id` and
`memory_search`'s `hits[].blob.id` full: nothing can expand a prefix of a part
or a blob.

An ambiguous prefix is REFUSED, with the candidates' full ids, never resolved
to the freshest match. `resolve_prefix` orders its results, so picking the
first would always succeed and would occasionally write to the wrong entity,
which the caller has no way to notice.

## Consequences

Replaying the same 721 recorded results through the shipped transforms:
**553,547 tokens become 303,259, a 45.3% reduction**, or 17,298 tokens per
session down to 9,476. Per tool: `get_task` -67.9%, `search` -60.6%,
`list_notes` -43.7%, `whoami` -43.1%, `list_tasks` -43.0%. The replay models
the lean row carrying a resolved handle where it used to carry the assignee
uuid, which is why it saves a little less than the uuid was costing.

A byte budget now gates it. `test_mcp_response_budget.py` asserts a lean row
and a `get_task` against recorded ceilings that only move down, because every
individual field here was defensible and the failure mode is accumulation, not
any one decision.

The registry surface (stdio, and most of the test suite) keeps full uuids. It
has no expansion, so it must not hand out a form it cannot take back. The two
surfaces therefore disagree about how an id is spelled, and that is the
intended reading of a domain that lives in one place with every surface an
adapter over it: shape is the domain's, spelling is the adapter's.

The bytes/token constant used by the `mcp_io` fee was 4, in three files.
Measured here it is 2.87, so the fee was under-counting by 28%; it is now one
`BYTES_PER_TOKEN` in `billing` and the metered fee moves up accordingly.

**Which arguments take a task or note id had to be ENUMERATED, not guessed,
and the guessing failed twice.** A short id is usable only where the
dispatcher expands it, and reading argument names is not enough:
`resource_id` is the capability tools' id, and `get_task` points a caller
holding a short id straight at it; `seed` is the note a graph walk starts
from and reads like a parameter. Both surfaced as `ValueError: badly formed
hexadecimal UUID string` from inside unrelated tests. The tables are now
derived from every `@mcp.tool()` argument the body passes to `uuid.UUID(...)`,
and `test_every_id_argument_is_classified` fails on a new one until somebody
classifies it as expandable or explicitly not an entity. The reverse guard
rejected two entries on its first run.

**A PROGRAMMATIC gateway client that parses an id as a uuid breaks, and that
is the sharp edge of decision 5.** An LLM caller is unaffected: it holds the id
as a string and hands it straight back, and the surface expands it. A client
that converts -- `uuid.UUID(note["id"])` -- gets a `ValueError`. The evaluation
harness in `mcp/eval_scenarios.py` is exactly that client, because it takes ids
from the gateway to the DATABASE, which keys on the whole uuid; it now expands
through `lookup.resolve_prefix` at the two places that cross that boundary
(`_entity_uuid`). Any other automation reading this surface needs the same
treatment, and there is no deprecation window: the short form arrived in one
release.

An 8-hex prefix is not unique. Two entities can share one (~1% somewhere in an
org of 10k entities) and nothing checks at emission; the refusal on the way
back in is the guarantee. This is the exposure ADR-0038 already created by
putting short ids into note bodies, widened to every read.

The saving on the description cap is realised only when the offloaded text is
worked as a file. A caller that fetches it back into context saves nothing.
11% of `get_task` calls in the corpus refetched a task already fetched in the
same session, which a cap makes cheap; the modal next action after a `get_task`
was `Bash`, which is consistent with the design without proving it.

## Alternatives rejected

**Prune the tool schemas further.** The reflex, and measurement kills it: the
whole static payload is 4.9% of this server's context weight, against the
12.3% that indentation alone was costing on the execute path.

**Leave the capability tokens as an opt-in and document them better.** They had
been documented and were used three times in 32 sessions. Defaults move
measurements; advice does not.

**Let the row-list key be `items` and `hits` alone.** `whoami` puts its task
rows under `open_tasks`, so the first version of the walk skipped the single
payload with the longest residency in the whole corpus. Found by reading a real
payload after the unit tests were green, which is the argument for reading one.

**Shorten ids in the serializers, where the entity kind is known.** Tried
first, and it is where the kind IS known, which is what made it attractive.
Those serializers are shared with the stdio registry, which has no expansion,
so that surface handed out an id its own `get_task` then refused to parse. The
test suite caught it. The two halves of a convention live together.

**Resolve an ambiguous prefix to the best match.** It would always succeed,
which is exactly what makes it wrong.

**Guarantee prefix uniqueness at emission, as git does.** It costs a query per
response to buy what a refusal on the way back in already provides, and git's
short hashes go into commit messages and scripts, where nothing can refuse them
later.

**Hoist per-response constants into a `common` envelope key.** It is the
largest remaining item — the two tag objects are ~250 bytes of a 472-byte row,
identical on every row — but the paginated envelope is one shared contract
across every listing, pinned by a test on purpose. It is a decision about that
contract, not a drive-by, and it is recorded as open.

**Cap `get_note`'s part bodies by default.** A caller that asks to read a note
is asking for the note; the outline escape hatch (`include_part_bodies=False`)
already exists and is documented.

## Amendment (2026-11-27, task dae6858d): note text is read by windows

The last rejection above did not survive contact with a single-part note.
On 2026-11-25 three notes of 95 to 137 kB could not be read from Claude Code
at all: each was one part, so the outline led to a `get_note_part` that
returned the same 120 kB, and the client refused the result. The outline is
an escape from many parts, not from one long one, and a part may be up to
`note_body_max_bytes` (1 MiB). `garden_review_read` had the same hole one
level down: it budgeted its sources and returned the proposal and the
original it revises whole.

**Decision.** Every note text an MCP answer carries is spent from one budget
of 24,000 UTF-8 bytes (`mycelium_core/text_window.py`), in the order the
answer lists the texts. A text the budget does not hold whole is cut at the
end of a line (on a character boundary when a single line is longer than
the budget) and says so: `body_truncated`, the whole `body_bytes`, and a
`next_cursor`. `get_note_part` with that cursor returns the next window, and
the windows joined are the body exactly. A cursor carries a prefix of the
body's SHA-256; asked of a body that changed since, it is
`concurrency.stale_version` with the current version, so two revisions are
never spliced. `garden_review_read` shares the same budget among the
proposal, the original and the sources, and `garden_review_read_source`
continues any of the three from a cursor; its `full_text` is no longer
offered on MCP.

This is not the cap rejected above, and the reason given there is why.
That cap would have answered a request for the note with part of it and no
way on. A window answers with the note, a piece at a time, and nothing is
out of reach. The operations still return whole bodies; the window is the
MCP surface's (`mycelium_mcp/read_budget.py`), and the web reads whole.

**Limits.** The budget counts the text's bytes, not its JSON: a newline or
a quote is two bytes on the wire and a control character six, which the
margin to the client's limit absorbs for markdown and not for text made of
nothing else (the next amendment, as corrected, counts the wire's bytes). The checks attached to a proposal are outside the budget: each
is capped where it is written (a 2,000-character summary, 50 findings), but
their number is not. Task text was not covered by this amendment; the next
one covers it, and moves the cut out of the note tools.

**And a read capability is single-use** (same task, 2026-11-27). Point 4
above offered `get_text_block_capability` as the way to a whole text. Its
token rides in the conversation that runs the `curl`: an MCP server cannot
hand a credential to the client's shell any other way, and moving it to an
environment variable or a file only moves where it is written. Multi-use
for its TTL, it was a working key to that text for anyone who could read
the transcript. A text read capability (note part, task description,
comment) is now consumed by the download that serves it; one GET with
`-D -` already carried the body and the base-gate headers, so nothing
legitimate needed a second. With the windows above, reading a note needs
no capability at all; the capability remains for putting a body in a file
to edit and patch.

What it does not close: the window between minting a token and its first
use, for reads and for the single-use write and patch tokens alike, and
`attachment:read`, which stays multi-use for its TTL because one token
downloads every file of a parent.

## Amendment (2026-12-08, corrected 2026-12-22, task 0fa73a5c): every string, cut in one place, in the wire's bytes

The note amendment left the task texts whole, and they broke a client the
same way. Measured on 2026-12-08 through the gateway, over one task with a
124,000-byte description and three comments as long: `work_digest` answered
513,059 bytes (about 245,700 tokens at 2.87 bytes a token), `get_task` with
`full_description` 128,629 and `task_pull` 129,046, against the 24,000 of
text the note reads are held to. And the note budget was spent by each note
tool calling it, so a tool that forgot to was unbounded and nothing said so.

The first form of this amendment (631f46d4) cut only the texts a serializer
had wrapped, and found the ones left unwrapped by a list of field names; its
first non-author check measured what that missed, through the gateway:
`task_handoff_get` answering 521,005 bytes and `task_handoff_write` echoing
520,993 (handoff fields are capped one by one at write, not together),
`task_escalations` 129,514 and `escalate_task` 129,304, and a new
hand-written tool returning a description whole at 220,062 bytes with every
budget test green. It also counted UTF-8 where the wire carries JSON: 120,000
bytes of U+0001 went out whole at 720,018, and a 30 kB coloured log whole at
39 kB. The review of the correction measured what a budget on strings alone
leaves: `work_digest` over 250 tasks titled in four-byte characters answered
399,782 bytes, every title under the size that is ever cut, because the list
was not paged at all, and the lists that are paged count rows that cost
anything from 400 bytes to 1,600. This text is the corrected decision.

**Decision.** The budget belongs to the answer, not to the tool, and sees
every string in it. The registry every tool is added to renders each answer
after the tool returns (`mycelium_mcp/read_budget.py`), so the cut is made
in one place for every tool, hand-written or bound to an operation, on both
transports. It spends one budget of 24,000 bytes, counted as the gateway
writes them (JSON with `ensure_ascii=False`: a quote or a newline two bytes,
a control character six; `text_window.wire_bytes`), over every string of the
answer in the order the answer lists them, in two passes: first the strings
nothing else reads on, then the texts that carry a way to read on, which
take what is left. Whatever its key, a string that does not fit is cut and
says so under its own key `K`: `K_truncated` and the whole text's `K_bytes`
(its UTF-8 size). A list of texts each under the budget is held to it in
total: the later ones come back empty, declared.

A serializer adds the way on. It wraps a long text in a marker that is
still a `str` and names what it is and where the rest is read; a tool bound
to an operation names its texts by path instead. Such a text, cut, also
carries `K_cursor` (`next_cursor` on a note part, the name it already had),
and one tool, `read_text`, continues any of them. Its scope is the read
scope of the kind of text the cursor names, and the read goes through the
same service read as the tool that showed the text, so a cursor naming
another workspace's text reads as absent. `read_text` takes a smaller
`max_bytes`; a larger one gets the ceiling and the answer says which
applied.

What carries a cursor: a task's description (`get_task`, the work-handing
tools, `work_digest`), a comment's body and what it quotes, replaces and
proposes (every comment and annotation tool, `work_digest`, `today`), an
item of a
task's checklist, a note part, a note's summary, a conversation turn, a time
entry's memo, every text in the snapshot of a revision of a task, a comment
or a note (addressed by the revision and by where in the snapshot it
stands), every field of a task's handoff (done, remaining, decided, doubts,
the outside section and each outside entry's what, state and command, on
`task_handoff_get` and `task_handoff_write` alike, addressed by the task,
the part of the work note that is the handoff, and the field), every text
of an escalation's question (context, question, each option's label and
consequence, recommendation, answer, on `task_escalations`,
`escalate_task` and the person's day, `today`, addressed by the request
that asks it), and the reason of a person's decision (`task_decisions`). A note's transcript is cut without one: its
parts reach every byte of it.

A string cut with no cursor is lost for that read, which no real text may
be, so the render logs a warning naming the tool and where the text stood,
and the test suite fails any test in which a tool's answer made such a cut.
That is the guard on the next tool, in place of the list of field names: a
test that sends a long text through a tool fails if the tool gives it no
way on, whatever the field is called.

Decision 4 changes with it. `get_task` still answers a head of 1,200 by
default, now in bytes like the budget, with `description_bytes` in place of
`description_chars` and a cursor. `full_description=True` is a first window
of the full budget rather than the whole text, since a description of 1 MiB
in one answer is a refused answer. The work-handing tools are budgeted, not
headed: the brief is what they deliver, in windows.

A cursor carries the kind and the address of its text with the offset and
a prefix of the text's SHA-256: a cursor read after the text changed is
`concurrency.stale_version`, with the current version where the row has one
(an escalation's request and a person's decision have none), never a splice
of two revisions. A window is the longest piece whose JSON fits, and ends,
where it holds one, at a line end outside a markdown code block, so a reader
is not handed half a fenced block; it holds at least one character,
whatever was asked, or its cursor would be the one it came with.

A cut never makes an answer longer: a cut is compared with the whole in the
same unit, markers included, and a text no longer than what a cut would
leave goes whole. 2,000 rows of 60 bytes had come back longer than they
were. A part composed within a budget of its own, which says itself what it
left out, is charged first and not cut again: the start context that taking
a task answers with (the brief beside it has what is left, 1,200 bytes at
least; added to a brief with the whole budget, it answered 45 kB), a problem
report read by position, a page of recalled memories, and `garden_review_read`,
which shares its window among the proposal, the original and the sources.
That holds only if such a part never gives a text whole past its own
budget, and the start context did: the send-back and a checker's handoff,
whole by rule, made a checker's take answer 446,682 bytes. It now cuts them
like any other piece, each text cut listed with the cursor that reads it on
(docs/adr/0126, amendment); a note of a check's report is a kind of text
with a cursor of its own for it.

A list of a task's texts is paged over MCP by what its rows cost, not by
how many there are: `work_digest`, `list_turns`, `list_comments` and
`list_annotations` end a page before the first row that would take it past
the budget, each row measured as the answer writes it, and say
`next_cursor` (a keyset on the list's order, so every row is on exactly one
page and none is cut mid-list) and `truncated`. The keyset holds only on
keys no write changes: `list_turns` orders by the turn's ordinal,
`list_comments` and `list_annotations` by creation time and id, and the
digest by the task's creation and each event's recording, read as of the
instant its first page fixes and its cursor carries (`as_of`, docs/adr/0070,
amendment). Ordered by latest activity, a digest walk lost a task commented
on while it walked: 39 of 40 tasks read. A row larger than the budget
is a page of its own, and the render windows its texts as it windows any
answer's. `list_comments` answered a bare list before and answers that
envelope now, as `list_annotations` already did; 250 comments as long as a
title made it 169,501 bytes. The rule is one function, `text_window.page`,
which every list read calls with how it writes a row and the reader's
budget; no tool weighs rows of its own. The budget is the reader's, not the
list's: an operation bound to both transports receives it in its context
(`OpCtx.page_bytes`), set by MCP and left empty by REST, so the web, which
renders a digest whole and copies it as markdown, keeps getting all of it in
one answer. With the page in the shared operation for every transport, the
web Diary received the first page only, 12 tasks of 250. The digest's unit
is the event, not the task: a task with 250 comments in the window answered
79,972 bytes as one row, of ids and times no text cut shortens, so a task
whose events do not fit goes on over the next page, which says
`events_from` and leaves out the description already given, and
`events_total` says how many there are. Its hours stay the whole window's,
on every page.

So the guard has a second half. After spending, the render measures the
whole answer on the wire, and one longer than the budget and an envelope of
8,000 bytes (what the budget does not charge: keys, ids, numbers, the
markers of the texts it cut) is logged as a warning naming the tool and its
size, and fails the test in which it happened, like a cut with no cursor. A
tool that returns a list bounded by a count, or by nothing, fails the first
test that feeds it enough rows, whatever it is called and however it was
written.

**Alternatives rejected.** Re-running the tool to serve the next window,
with the tool's arguments in the cursor: generic, and wrong for the tools
that matter most here, since re-running `task_pull` takes another task.
Cutting in the gateway's `execute_tool`: one place, but not the stdio
surface's. A `shares`-style fair split among the texts of a list, as
`garden_review_read` does among its sources: in a digest of thirty tasks it
gives each a sliver of every text and a cursor on all of them, where the
order of the answer gives the first ones whole. Finding the texts to budget
by their field names, which was this amendment's first form: a name outside
the list was neither budgeted nor declared, and a handoff of 521 kB passed.
Charging every string in one pass in answer order: a title after a full
window would be the string cut, with no way on, while the text before it had
one.

**Limits.** A plain string no longer than a title (1,200 bytes, a
300-character title in four-byte characters) is charged and never cut, and
keys are not charged: what bounds a list of them is the cut of its rows
(amendment of 2026-12-23, which closed the three reads this one left past the
budget). A start context is bounded by its own budget in estimated
tokens, not by this one. A composed part is bounded by its own budget, not
by this one: the checks attached to a garden proposal are capped where they
are written (a 2,000-character summary, 50 findings) but their number is
not. An element of a list has nowhere beside it to say it was cut: the
object holding the list says it under the list's key, and it has no cursor.
The texts that have no cursor yet are cut, declared and logged rather than
sent whole: a memory blob read whole, client, project, workflow, state and
invoice-line descriptions, and the texts of the tools outside the task's
(email bodies among them). The guard is behavioural: it catches a text with
no way on only where some test sends a long text through the tool. One test
does that for every tool that only reads, over a workspace where every text
is long (`core/tests/test_read_budget_every_string.py`), and lists what is
still without a cursor, so the list can only shrink; a read tool whose
arguments that workspace does not supply, and every tool that writes, is
covered only by the tests that call it. A page
is a keyset on the list's order, so a row whose place in it moves between
two calls (new activity in the digest's window) can be read twice or not at
all.

## Amendment (2026-12-23, task 0fa73a5c): rows, cut where the strings are

Each of five checks of the task found one more read, or one more kind of row,
that nobody had bounded. The fifth measured, through the gateway, `get_task`
at 67,199 bytes for a task that waits for 300 others, `task_lease_acquire` at
97,313, `task_handoffs_list` at 153,891 for 100 handoffs and `list_checklist`
at 58,581 for 300 items; `graph`, `list_tasks` and `list_notes` were known
and declared. The rule of the amendment above, that a list read calls
`text_window.page`, is right where it is called and says nothing of the list
where nobody thought to call it. The person's decision for the task is that it
closes with every read within the budget, whatever the number of rows, and no
declared exception. What that covers is the answers of the registered tools,
the ones that carry the data of a workspace. It is not `search_tools` and
`describe_tools`, which the gateway answers itself about the tools and not
about any row: how long they are follows the catalogue and what was asked of
it. Asked for everything they are past the budget, with no cursor:
`describe_tools` on the whole catalogue answers 378,386 bytes and
`search_tools` with a limit of 400 answers 62,268.

**Decision.** The render that cuts the strings of every answer cuts its rows
too (`mycelium_mcp/row_pages.py`, called from `read_budget.render`). An answer
longer than the budget and its envelope, or one in a list of which a text was
cut with nothing to read it on, keeps the first rows of its lists, whole, as
many as fit: the outermost lists first, sharing the room, and the lists inside
a row only when one row alone is too long. What was cut says so and gives the
way on:

- On a tool that only reads, a list `K` says `K_truncated`, `K_total` and
  `K_cursor`, and the same call with that as `cursor` answers its next rows.
  Every such tool whose answer can hold a list takes the argument, added by the
  registry where the tool has none. Where the tool has pages of its own the cut
  is said by the `next_cursor` its readers follow already, and the tool's own
  comes back in its place once the page is read. An answer that is a bare list
  becomes `{items, next_cursor, truncated, total}` when it does not fit, and
  only then.
- The cursor names the list, how many rows were given and a digest of which
  ones, and the read is run again. If the list no longer begins with them the
  answer is `concurrency.stale_version`, so no row is skipped or repeated
  without the reader being told, on a list ordered by something a write moves
  (a checklist's position) as on any other. It is refused with other
  arguments.
- A tool that writes is not run again. It names the read that has its lists
  whole, and a list it cuts says that call as `K_ask`. The waits of a task
  (`held_back_by`) are named by task and title when they do not all fit in
  full, as many as the room beside the context holds (measured with 300:
  `get_task` names them all, a take 85 and the total), with `task_holds` for
  each of them whole.
- A call named for the rest is one the reader may make. A read names only
  calls that the scope of the read is enough for. A write cannot always: its
  scope reads nothing, and a caller with `tasks:write` alone is given back the
  task it wrote and is refused every read of it. Then the scope is said beside
  the call or the cursor, as `K_needs`, and in `needs` for the calls a take's
  context names. The waits named `list_dependencies` at first, which asks for
  `dependencies:read`: at 300 waits a caller with `tasks:read` had lost the
  reason, the author and the id of every wait it was shown whole before.
  Rejected: opening `list_dependencies` to `tasks:read`, which gives that
  caller the graph of the whole workspace; and a cursor on `held_back_by`
  itself, which a take, being a write, cannot be run again to follow.
- A cursor that a list did not give is refused with
  `operation.invalid_argument` by every read, from the one place that turns a
  cursor into the values of its columns (`operations/paging.py`). Hand-written
  lists had raised the error of whichever cast failed.
- A refusal is an answer too. `task.held_back` names every wait, in its
  sentence and in its parameters: 74,434 bytes for 1,000. On MCP one parameter
  of a refusal keeps its first 4,000 bytes, whole ids, and says how many there
  were.

Reads that ended a list at a count and said nothing of the rest page now: the
revisions of a task, a comment and a note stopped at 50 (the service at 200,
with no way past for a comment), time entries at 100, workers at 50, the comments
assigned to one at 100. The bare list is unchanged when there is no other page.

An answer whose rows are the keys of an object cannot be cut or read on:
`garden_clusters` answers rows now, and the inventory refuses another.

A bound on the answer does not help when the read behind it does not end. The
waits of a task counted the other holds again for each of them: 13.1 s for
300, more than nine minutes for 1,000. They are counted once a task
(`services/waits.py`), 0.6 s for 1,000.

All of this is on MCP. REST, the CLI, the web and the extension read the
operations and services, whose answers did not change and stay whole.

The guard is an inventory of the registered tools
(`core/tests/test_read_budget_inventory.py`), not of the ones somebody
remembered: a tool that only reads and is not in it fails, each read of a
task or a conversation is walked to its end over hundreds of rows of every
kind, every page measured, and what the pages carry is compared, list by list,
with what the tool answers before any cut; and each write that answers a list
names a read or says what bounds it. A read that answers no row fails it, since
a walk over nothing proves nothing: seven had, one of them asked with
arguments to which it always answers none. Each read is also made with its own
scope alone, and a call it names that this scope is refused fails.

**Alternatives rejected.** A page in each tool, by `text_window.page`: it is
what was done for four checks, and each left out the list nobody had thought
of; it is kept where a list has an immutable order and may be long enough that
reading it whole for every page matters (dependencies, handoffs, leases,
relations, steps), as the cheaper read. A keyset for every list, derived by the seam: a
render sees rows, not the query, and a checklist's order is a write's to
change. Keeping the rows for the next page on the server: state per reader,
lost at a restart and wrong on two replicas. Cutting the text of every row
instead of dropping rows to a page: 300 rows of names and ids are too long with
no text in them.

**Limits.** The seam bounds what is on the wire, not what a read costs: a page
runs the read whole, so a walk over n rows reads them once a page. An object
used as a map, whose keys are data, is not a list and is not cut: ids and
numbers as keys are refused by the inventory, words are declared there with
what ends them, and the render logs an answer it leaves too long, which fails the test in which it happens. A
row is told from another by its id, or by all it says when it has none, so a
row given and then changed in a field that is not its id does not make the
cursor stale. A list that is itself an element of a list is part of its row. A
read that answers the best of a ranking (`search`, `memory_recall`) ends at its
`limit`, which is the question asked.
