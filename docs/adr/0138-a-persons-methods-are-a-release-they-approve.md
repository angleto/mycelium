# ADR-0138: A person's methods are a release they approve

Status: Proposed (2026-12-25, task b2b4f38b; the design was reviewed twice by a
reader who had not written it). Two points were Angelo's and are decided: that
the source is in Mycelium and nothing changes without the person's yes, and the
90 days of decision 9.
Amends: [0106](0106-erasure-reaches-what-was-written-from-the-note.md) (an
erasure withdraws the releases made from the note).
Relates to: [0134](0134-delivering-is-not-observing.md) (what a host does with
the methods it holds, and what it may say it delivered),
[0066](0066-a-person-decides-an-agent-carries-it-out.md) and
[0122](0122-a-question-to-a-person-is-a-record-answered-from-any-interface.md)
(the reserved act and the request), [0101](0101-a-workspace-can-be-marked-personal.md)
(personal workspaces), [0015](0015-rls-two-role-and-provisioning.md) (whom the
policies bind).

The rules a person's agents work by are written in notes and in a repository.
This record decides how the two become one thing that a person approves, who
receives it, what a machine that delivers it may read, and what is left of it.

## Context

Measured on 25 December 2026 on the methods in use, one private repository of
219 files and 3.9 MB, 51 releases in the last month:

- **A note does not keep every version.** Of six edits of one part, all are
  readable at once over the API and only the last after 40 days and a pass of
  the retention. After an erasure none is.
- **In production the owner of the tables is bound by the policies, and in
  development it is not.** The first draft of this design had five writes that
  reach another person's rows. Run as an owner with no privileges they touched
  zero rows and raised nothing.
- **Kept whole, the 51 releases weigh 151 MB; by the digest of each file, 27.**
- **The recogniser of secrets stops at 3 files of the 219**, all invented
  examples inside the checks on secrets, and takes 4.84 seconds of processor.

## Decision

**1. A release is a closed set of files, and a person approves its digest.** A
manifest lists each file with its digest, its size, its execution bit and, for
a file made of a note, the note, its parts and their versions. What is approved
is the digest of the manifest's bytes. The bytes of the files are in the
release: a note edited afterwards does not change it.

**2. The lock names, the server serves.** The lock is written in the
repository. The server composes each file from the versions it names, joined
with nothing between them, and stops when a version is gone or its bytes have
another digest, naming the note and the part. The current version never takes
its place. A file that comes from a note is refused in the upload, so a text
other than the note's cannot enter under its name.

**3. The server reads no rule.** The bundle and its cases are files with a
digest and a schema number. What a rule says is not looked at, in the build, in
the difference or in the delivery.

**4. A release answers a person, never a workspace.** One function
(`services.methods.bundle_for`) says which one a session receives: the active
one of the person it acts for, in whatever workspace. Another member, the
owner of the workspace included, receives their own or none. A caller that acts
for no person is refused. When there is none it says why.

**5. Activating and stopping are the person's.** An agent proposes; the request
carries the digest and the activation it would replace, is worth 30 minutes, and
is refused when either changed. Activating (`methods.activate`) is permanently
human-only and never delegable — an explicit security exception to task 8a35f199
enforced in the server authorization layer with no bypass through rollback,
reactivation, replacement, or delegation APIs. Stopping (`methods.stop`) is
human-only by default.

**6. A machine reads its person's active release and nothing else.** Its
credential comes from the device ceremony that exists, for one machine and 90
days. The session declares the digest of the token and not a person: the policy
of the database finds the person, at every read, while the credential is neither
expired nor revoked. The test opens such a session and reads every table of the
catalogue, so a new table that shows it a row fails the test.

**7. What looks like a secret stops the build, unless those bytes are declared.**
The declaration names a path and a digest. The request says how many there are
and how many the release in use does not declare; the page lists those first,
with what is around the value, and says beside it what the recogniser does not
see.

**8. A personal workspace makes no release**
([0101](0101-a-workspace-can-be-marked-personal.md)), and is
not made of one that has a release in use. The database refuses both.

**9. What is left, by the rule for stores of personal data:**

| | |
|---|---|
| name | `method_releases`, `method_release_files`, `method_blobs`, `method_activations`; `method_credentials` for the machines |
| what | the text of a person's notes and files, as it was when the release was built; which release was in use and when; the name of a machine and when it last asked |
| how long | the one in use, while it is in use. One replaced or stopped, 90 days from its last end (`method_release_retention_days`, decided by Angelo on 2026-12-25): then the manifest, the list of files and the bytes go, and the row stays with its digest and dates, and its activations, so what was in use on a day can still be told. One never activated, 30 days (`method_release_unused_days`), and then nothing of it is left |
| who reads it | the person and their agents, and their machines the active one. No other member of the workspace, whatever their role |
| erasing one person's data | leaving the workspace, or deleting the person, deletes their releases with a foreign key. The erasure of a note withdraws every release that holds it, whoever it is of |
| what it does not protect | the same bytes in a file uploaded beside the note, a copy in another workspace, a text the bundle quotes from a note the release does not hold; and a machine that is off, or whose credential expired, does not learn of a withdrawal until it asks |

## Consequences

- Going back is activating an old release again, by a new request. After its 90
  days it is made again from its lock, as a release of its own beside the old
  row, if every version the lock names is still there.
- Removing a person from a workspace now destroys something: their releases. A
  change of role or adding them again does not.
- One release is active per person and not per project: trying another project's
  replaces the methods in use, and the request says so.
- An erasure that withdraws the release in use leaves its person without methods
  until they activate another.
- The packed file (`mycelium_core.archive`: tar, manifest first, read within
  limits) is the format the export of a workspace is to use (task a1fab653).

## Alternatives rejected

- **Reading the bytes from the notes at every request.** They are not there
  after 40 days, nor after an erasure.
- **Withdrawing by equal bytes too.** A member who writes a note with the text of
  a short known file, puts it in a release of theirs and erases it would
  withdraw everybody else's.
- **Declaring an example of a secret by its path.** A real one added later to
  the same file would pass.

## Trusted kit bootstrap boundary (task 974510c4)

`agent_setup(host)` (`GET /methods/agent-setup`, MCP `agent_setup`) returns the
server build identity (from `mycelium_core.build_identity`, the same source as
`/api/buildinfo`), the matching public kit archive reference and SHA-256 (when
configured for a release tag), idempotent plugin install/uninstall commands for
the requested host, and whether the host requires manual plugin review before
hooks run (`codex`, `agy`).

The boundary separates:

- **Trusted public kit bootstrap:** `mycelium_cli` and `agent_harness_adapters`
  installed from the matching release tag, host hook reconciliation
  (`mycelium_cli.plugin_state`), `mycelium doctor`, and the server's build
  identity and approval checks.
- **Personal methods release:** the rule bundle, test cases, lock file, and
  note-composed or optional non-bootstrap files approved by manifest digest.

To enforce that boundary at build time, `services.methods` refuses any upload
or lock path under `.claude/`, `.codex/`, `.gemini/`, `.config/mycelium/`,
`.local/state/mycelium/`, `mycelium_cli/`, or `agent_harness_adapters/`
(case-insensitively, `methods.bootstrap_path_reserved`). `agent_setup` never
falls back silently from an unknown host to another host and never instructs
editing global user instruction files (`CLAUDE.md`, `AGENTS.md`, `GEMINI.md`).

**Residual OS limitation:** the kit verifier and any personal methods release
execute under the same OS user account and therefore share filesystem
authority. Path reservations stop a methods archive from directly overwriting
kit bootstrap or host configuration paths, but cannot isolate a compromised
executable running as the same OS user.

## Server-side context budget and duplicate refusal (task 7d00549c)

Amends decision 3 for schema-4 bundles: while the server never parses private
handbook rule grammar, it evaluates schema-4 `bundle.json` bytes with the
shared stdlib-only `agent_harness_adapters.evaluator` at build time, at
activation time (rejecting stale approvals after a ceiling drop or startup-text
change), and whenever a person updates their ADR-0127 server startup text
override (`PUT /methods/startup-text`).

- Ceilings (`methods_startup_ceiling_chars`, `methods_event_ceiling_chars`)
  and the startup text override (`methods_startup_text_override`) live on
  `users` (migration `0142`) and are human-only (`PUT /methods/budget`,
  `PUT /methods/startup-text`).
- Normalized duplicate sentences co-deliverable on the same event — between
  two units or against the server startup text — are refused naming both
  sources; identical sentences behind provably mutually exclusive conditions
  pass.
- `GET /methods/releases/{release_id}/diff` returns `context_budget` with
  baseline, candidate, server startup chars, deltas, ceilings, and worst-case
  triggering tags, rendered on the approval screen.
- **Deleting the row of an expired release.** It weighs 237 bytes, and 101 for
  each activation. Without it a person who had stopped the methods 91 days
  before read that none had ever been approved.
- **A database role for the machine's session.** `RESET ROLE` in the same session
  undoes it.
- **A trigger that closes the activation when a member is removed.** The foreign
  key does it with no code.

## Amendment: zero-git handbooks and single shared compiler (2027-01-01)

Following three adversarial reviews, Mycelium `2.9.0` moves all handbooks
(both simple multi-line notes and structured rule/stack/config projects) onto
one shared stdlib-only compiler (`agent_harness_adapters.compiler`):

- **Decision 3 reversed for public source grammar:** Mycelium owns the public
  structured markdown grammar and its one compiler (used by both the server and
  CLI); private rule content, rationale prose, and house-style limits remain
  private user data.
- **Explicit source binding and note roles (migration `0144`):**
  `method_sources` binds a person's source project (refusing personal
  workspaces); `method_source_notes` records explicit membership
  `role IN ('rules', 'stack', 'config')`. Notes without a row are never
  compiled or delivered. Drift compares part digests, order, and membership
  against the active release manifest (never `note.version`).
- **Note-only server build; pure-data releases:** `POST /methods/build`
  compiles and secret-scans source notes in a bounded process pool with no DB
  transaction held open (2 MiB source cap, 15s timeout, 1 in-flight build per
  person), then re-checks exact part versions under `hold_lineage`.
  `POST /methods/releases` tarball upload, mandatory 40-hex commits, and
  executable release scripts are removed; already-stored releases remain
  readable, servable, diffable, and reactivatable.
- **Compiled-unit diff & offline rationale:** `methods.diff` returns compiled
  schema-4 unit text diffs (`units`) so humans approve the exact text agents
  will receive. Each compiled unit records its byte slice `{file, start, end,
  sha256}` in the source archive for offline `mycelium methods why <ID>`.
- **90-day retention unchanged:** Decision 9 remains as chosen on 2026-12-25.
