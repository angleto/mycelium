# ADR-0070: A period is reported from a collection, not from a summary

Status: Accepted (2026-11-16)
Relates to: [0002](0002-multi-tenant-optimistic-concurrency-rls.md), whose
append-only activity log is where the task events of a period are read;
[0068](0068-one-operation-registry-for-rest-and-mcp.md), on whose registry
the operation is declared once for REST and MCP.

This record decides how Mycelium answers "what happened on this client's or
this project's tasks between two dates", the question a weekly status
meeting asks: what the answer contains and in what order, where each part
of it is read from, what a credential with a narrow scope sees of it, and
why the server collects but does not summarise.

## Context

A person who reports weekly to a client keeps the record of the work in
Mycelium as it happens: the description of a task when it is created, the
comments on it while it is worked, the memo of each timer session. Before the
meeting all of that has to be gathered, and nothing gathered it.

The existing reads could not do it together. Measured on 2026-11-16:

- `list_tasks(updated_since=...)` does not list a task whose only activity in
  the period is a comment: adding a comment does not touch `tasks.updated_at`.
  That is the commonest shape of a task being worked.
- Comments were readable one task at a time, with no query across tasks by
  date.
- `list_time_entries` and `time_report` on MCP took no window and no client,
  although the service and `GET /time/entries` and `GET /time/report` did.
- The activity log recorded `set_state` with no states, so it said a task
  had moved without saying where.

## Decision

1. **One read, `tasks.work_digest`**, bound as `GET /tasks/digest` and as the
   MCP tool `work_digest`. It takes a half-open window `[start_from,
   start_to)` whose ends must carry a UTC offset between -12:00 and +14:00,
   at most 92 calendar days long, each end read on its own offset's clock (so
   Q4 across the end of daylight saving, 92 days and one hour of elapsed time,
   is one call), and a client tag, a project tag, or neither (the whole
   workspace). The web app sends the start with the browser's offset at that
   instant and the end, the close of the last day, with the offset of the day
   that closes: where a change of clock skips the midnight after the range
   (America/Santiago, 2025-09-07), that instant is written 00:00-04:00 rather
   than 01:00-03:00, which read 92 days and an hour. Sending both in UTC
   turned the DST quarter back into 92 days and an hour, refused. The offsets
   are the caller's, so the elapsed span can exceed 92 days by at most 26
   hours. It answers
   every task of that scope with something in the window, most recent
   activity first, each with its events in order and its hours (read in
   pages, in the order the tasks were created: see the amendment below).

2. **The events and their sources.**
   - Created, state changed, description edited: the activity log, which is
     append-only and kept. Not `entity_revision`, whose rows are purged after
     the retention window, so a report on an older period would lose its
     transitions without saying so. `set_state` now records `from_state_id`
     and `state_id`; a transition logged before that is reported with both
     empty, not reconstructed. Consecutive description edits by one actor
     fold into one event with a count, because an editor that saves as the
     person types would otherwise bury the diary.
   - Comments: the task's work-diary comments created in the window and not
     deleted, in full. Suggestions are proposed edits to the description;
     an accepted one appears as a description edit.
   - Time entries: those STARTED in the window, the rule every time report
     applies, so the hours here and there agree; with the memo. A running
     timer is listed and not counted.
   - Tasks in the bin are left out; archived tasks are kept.

3. **Each section follows the scope that reads it.** The gate admits a
   credential holding any of `tasks:read`, `comments:read`, `time:read`; the
   operation then leaves out the events of every section the credential may
   not read and names it in `withheld`. A task with no event the credential
   may see is not listed, so its title is not disclosed through this door.
   To make this possible the operation context carries the scope list of the
   assistant behind the credential (`OpCtx.scope`, None for a person and for
   a token with no assistant), set by both transports.

4. **The server collects and does not summarise.** The prose of the report
   is written by whoever reads the collection, a person or a language model
   in front of that person, citing the tasks it draws on.

## Alternatives rejected

- **A language model reads the existing tools and assembles the period.** It
  inherits the `updated_since` blind spot, opens every task one by one for
  its comments, and two runs over the same week gather different material.
  A model is the right reader of the collection, not the way to make it.
- **A summary generated and stored by the server.** Nothing on the server
  can check it against the source, and it is stale the moment a comment is
  added after it. The person's own writing is not to be rewritten by an
  automatism until the models doing it have been verified and accepted.
- **An all-of scope on the operation** (all three keys or nothing). The scope
  model has only any-of sets, and both gates, the drift guards and the
  coverage generator read them as such; adding a second meaning to the same
  shape would let a reader that does not know about it widen access
  silently. Filtering per section also gives a narrow credential the part it
  may read instead of nothing.
- **Making a comment touch `tasks.updated_at`.** It would fix `list_tasks`
  for this question and change what "updated" means for every other reader
  (the recent list, the conflict check of an open editor). Left open.

## Consequences

- A weekly report is one call. A quarter is one call too; longer is several.
- The binding of a GET operation now validates its arguments through the
  operation's own parser, so a rule across arguments (the window) is refused
  as `operation.invalid_argument` with a 422 instead of escaping as a 500.
- What this does not cover: the content of a comment is reported as written,
  internal remarks included; choosing what is fit to tell the client remains
  the reader's job. Work done on a task in another client's scope is not in
  this client's digest, and work recorded nowhere is in no digest.

## Amendment (2026-12-22, task 0fa73a5c): a paged walk orders by what does not move, read as of one instant

Decision 1's order, most recent activity first, moves while the digest is
read in pages: over MCP the digest comes in pages (docs/adr/0064), and a
page's cursor is a key in that order. A second check of task 0fa73a5c
measured it: 40 tasks, a comment on a task the walk had not reached, and 13
pages read 39 tasks. The comment made the task the most recent, before the
cursor, and every one of its events, the earlier ones included, was on no
page.

**Decision.** The order depends on whether the reader pages, and one
function decides it (`work_digest.digest`, from `paged`, which the
operation sets from the reader's page budget).

- Read whole (REST, the web Diary), nothing moves between pages, so decision
  1 stands: most recent activity first, each task's events in the order they
  happened. A cursor there is refused, since none is issued.
- Read in pages (MCP), the tasks come in the order they were created, and
  each task's events in the order they were recorded, by the row's own
  creation time and id (a time entry's start can be corrected, so it is not
  the key; a time entry entered by hand for an earlier day comes where it
  was entered). Both are what no later write changes. The first page fixes
  the instant the digest is read as of (`as_of`, the database's clock), the
  cursor carries it, and every page leaves out what was recorded after it.
  So every event recorded when the walk began is on exactly one page,
  whatever is written while it walks, and the answer says the instant, so a
  reader knows a later comment is in a later digest.
- Paged, the consecutive description edits decision 1 folds are folded
  within a page only, once its events are chosen, never across two. A fold
  is derived from which events stand next to each other, which a write
  changes, so it is no key: folded before paging and keyed by its last
  edit, two edits read as three when the comment between them was deleted
  during the walk (a third check of the task measured counts [1, 2]). A run
  of edits a page boundary splits shows as two events, one on each page.

**What it does not cover.** In a paged walk a row is read as it is at each
page: a comment edited or a timer stopped during the walk shows its new
text or duration on the page that carries it, and the hours are those of
the page's read. A row deleted during the walk is on no later page. A row written
by a transaction still open when a page passed its key, with a creation
time before that key, is on no page. The two transports list the same tasks
in different orders; a reader composing a report orders them as the report
needs.

**Alternatives rejected.**

- Most recent activity first for the paged walk too, with the event set
  fixed at `as_of`: the last event of a task then moves only when it is
  deleted, which reads the task twice rather than losing it. It still moves,
  and a keyset on a key that moves is the defect this corrects.
- Creation order for the whole answer too: one order on both transports, at
  the price of the order the person reads the Diary in, which nothing about
  paging requires.
