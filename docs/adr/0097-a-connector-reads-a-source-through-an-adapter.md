# ADR-0097: A connector reads a source through an adapter, and each recording becomes one note

Status: Accepted (2026-12-05, by Angelo; layers 2 and 3 of design note 89986f80,
task c72f3c6d, project mycelium). Released in 2.5.13 (migration 0053); the
takeover in 2.5.14 (migration 0054), its timezone reading, the tally on read
and deletion in 2.5.16, the interval presets and the categorisation switch in
2.5.17 (migrations 0055, 0056); one live taker per replaced connector and the
list of deliveries left unbound in 2.6 (migration 0058). Not yet observed in production when accepted:
a pull of a recording made after the connector was created, and the first
refresh of the access token (ADR-0095).
Relates to: ADR-0095 (layer 1: the person's connection to a remote MCP server,
which this reads through), ADR-0086 (inbound connectors, which this extends
with a second mode, see the amendment there), ADR-0087 (streaming attachments,
the path the audio takes), ADR-0092 (a connector's tags).

This record decides how Mycelium reads a person's recordings from a service
it is connected to (ADR-0095) and turns each one into a note: a source
adapter per service, a pull mode for inbound connectors, a leased sync run by
the worker, one voice note per recording with a part per section, and a
takeover that binds the recordings a zap already delivered before the first
sync writes anything.

## Context

A Plaud recording arrives in three steps hours or days apart: the audio when
the device syncs, the transcript and the summary when Plaud has transcribed it,
and never for a recording made after the plan's transcription minutes ran out
until the person transcribes it by hand. The Zapier trigger fires only at the
second step (design note 89986f80, measure 1), so a recording without a
transcript never reaches Mycelium, and its audio never does at all.

Plaud's MCP server is the only way to the data. Measured between 2026-12-04
and 2026-12-05 (measures 2 to 6 of the note): `list_files(date_from, date_to)`
lists by calendar day and pages; `get_file(file_id)` answers the recording
with a presigned audio URL valid one hour and a block per section, each with an
inline `data_content` that is sometimes empty and a presigned `data_link` to
the same content, a gzip for transcripts. The summary is Markdown with
`plaud://` links no reader can follow. A Plaud 4.0 account exposes another tool
set (`list_recordings`, `get_recording`, `read_content`) whose arguments are
not documented and no account here exposes.

## Decision

1. **A source adapter is the only place that knows a service**
   (`mycelium_core/sources`). It lists recordings since a time and fetches one
   as a normalised `Recording`: title, start in UTC, duration, summary
   Markdown, transcript segments (speaker, start, text), outline, marked
   moments, audio (URL, type, extension), and what is still missing (`None`
   for a section the source does not have yet, distinct from an empty one).
   Adapters are discovered by presence: a module of the package that defines
   `ADAPTER` is one; a module that fails to import is logged and skipped.
   Plaud is the first. It reads the legacy tool set, downloads a block from its
   link when the inline content is empty, detects gzip by its magic bytes and
   inflates at most 16 MiB, removes `plaud://` images and highlight cards,
   turns a transcript source link into its timestamp, and refuses a server
   that exposes only the 4.0 tool set with a plain error rather than guessing
   its arguments.
2. **Every request goes through the public-address check.** The adapter talks
   to the server with the MCP SDK's streamable HTTP client over
   `PublicOnlyTransport`, with the connection's access token (ADR-0095). Data
   links and audio are fetched by a second client over the same transport
   that carries no credential: the server's bearer never travels to the
   storage host. No redirect is followed. An error never carries a URL, since
   a presigned URL is a credential.
3. **A pull connector is an inbound connector in a second mode**
   (`ingest_connectors.mode = 'pull'`, migration 0053). It has no key; it has
   an adapter, the acting person's connection, an interval (`manual`, every
   15 or 30 minutes, `hourly`, every 3, 6 or 12 hours, `daily`; migration
   0055), the adapter's cursor and the last sync's time, outcome,
   counts and error. A CHECK makes each mode's shape exact. It writes as its
   person, the connection's owner (the connection is read under their
   session, so another person's is not found), with the actor kind
   `ingest_connector`, through the ordinary services, and applies its default
   project and tags as a push delivery does.
4. **One sync per connector at a time, claimed and leased.** The worker claims
   due or requested connectors with `UPDATE ... FOR UPDATE SKIP LOCKED`,
   setting `sync_claimed_until` and `sync_started_at` in a transaction that
   commits before any work. A run renews its lease after every recording and
   clears it at the end; a run that died is taken over when its lease ends,
   and a run that lost its lease stops and records nothing. "Sync now"
   (`POST /ingest-connectors/{id}/sync`) sets `sync_requested_at`, or answers
   the running sync and its start instead. A run writes at most
   `source_sync_max_items_per_run` recordings; the rest are listed again next
   time.
5. **The listing is read from the cursor minus an overlap.** A listing is not
   a change feed: a device that syncs a day late adds a recording under an
   older start. Each run reads from the cursor minus
   `source_sync_overlap_days` (3), and re-reads every recording in that window;
   fingerprints make an unchanged one cost a read and no write. A recording
   still missing a section is read again for `source_sync_recheck_days`
   (default 7) after it first arrived, whatever the cursor; so is a recording
   a run failed to read before it was ever written, which the cursor keeps in
   a retry set because no item remembers it. The 7 is a guess: long enough for
   a person to transcribe by hand, pending the measure of open point 6 of the
   design note. A run reads new recordings first, then those missing a
   section, then the known ones in the overlap, so the per-run limit never
   starves a new recording behind a busy week of known ones.
6. **A recording is one `voice` note, with one part per section**: a header
   (service, start in the person's time zone, duration, and "no transcript
   yet" while there is none), the summary, the marked moments, the transcript
   with its outline. Titles are in the person's language. The sync keeps, per
   recording, each part it wrote and the version it left (`ingest_items.
   pull_state`) and a fingerprint per section. A later run writes a section
   only if its fingerprint changed, and rewrites its part only while the part
   is still at that version: a person's edit to one part is kept, the other
   parts still update, and a part a person removed is not brought back. A
   section that arrives late is a new part placed after the sections before
   it. This is ADR-0086's rule at the grain of a part.
7. **The audio is streamed into the attachment store once** (ADR-0087), right
   after the fetch while its URL is valid, and becomes the note's
   `audio_ref`, with `audio_seconds` from the duration.
8. **The type tag comes from the transcript**: one speaker `memo`, two `call`,
   three or more `meeting`, applied once, and only if the workspace has a
   generic tag of that name. It is never created. The person can turn it off
   per connector (`ingest_connectors.type_from_speakers`, on by default,
   migration 0056); off, nothing is applied or recorded, so turning it back
   on tags the recordings read from then on. The thresholds are not
   configurable.
9. **Switching from a zap is part of creating the pull connector.** The
   person names, as the connector it replaces, a live push connector of
   theirs in the same workspace that delivers notes
   (`ingest_connectors.takes_over_connector_id`, migration 0054). Every sync
   of the pull connector, right after listing the source and before writing
   anything, binds each item the replaced connector delivered as
   `<adapter>:<create_time>` (epoch seconds or milliseconds, or ISO) to the
   one listed recording that started within 2 seconds of it: the pull
   connector gains an item for that recording, bound to the existing note,
   marked as adopted and missing its audio. When the sync reads it, what the
   source has is taken as the baseline: no part is written over or beside the
   delivered text, the audio and the type tag are added, and a section the
   source changes later becomes a part as for any recording. Binding again
   binds nothing new.

   A delivered time is not always the instant it claims. Measured on
   production on 2026-12-05, a zap wrote the person's local wall clock with
   a `Z` (`plaud:2026-12-04T13:11:57Z` for a recording Plaud lists at
   `12:11:57Z`, Europe/Rome), and none of seven deliveries matched. So a time
   written in UTC or with no offset is read two ways: as the instant it
   claims, and as wall-clock time in the acting person's timezone
   (`users.timezone`), both readings of an hour the clock passes twice. A
   time with an explicit non-zero offset, or epoch seconds, is read only as
   the instant it is, and so is every time of a person with no timezone. An
   item binds when its readings together hit exactly one recording; none, or
   two (two recordings a second apart, or one per reading), leaves it
   unbound and counted, because guessing would attach a recording to someone
   else's note. A fixed offset learnt from the first matches was not used:
   the person's offset changes with daylight saving time, and the zap wrote
   the wall clock of the day each recording was made.

   The connector's row says where the takeover stands: `adopted`, delivered
   notes a recording of the pull connector is bound to, `not_adopted`,
   delivered notes none is, and `leftovers`, which those are, each linked to
   its note so the person can merge it into the pulled note or delete it.
   They are computed from the items whenever the connector is read
   (`takeover` in its output), not kept as a run's counter: the first design
   put them in `last_sync_counts`, and the next run replaced them before the
   person saw what the first had bound. Only notes that still exist count: a
   delivered note the person merged or deleted has been dealt with. Before
   2.6 the list was only in the worker's log, which the person cannot read.

   A replaced connector has one live taker at most: a partial unique index on
   `takes_over_connector_id` over the rows not revoked (migration 0058), and a
   409 `ingest_connector.takeover_taken` naming the taker when a second pull
   connector is created for it. Two would each bind the same delivered notes
   and both would read them as theirs. A revoked taker no longer syncs, so it
   frees the place.

   Deleting the replaced connector once it is revoked (ADR-0086, rule 7)
   ends the takeover: `takes_over_connector_id` is set to null by its foreign
   key, the pull connector keeps every recording it already bound (those are
   its own items), and what the deleted connector delivered and nothing was
   bound to can no longer be bound, because the record of what was delivered
   as what goes with it. The web app says how many such deliveries there are
   before it asks. Deletion is not refused while some are unbound: a delivery
   whose recording is gone from the source never binds, and a refusal would
   leave a row the person could never remove.

   The replaced connector is left as it is: revoking it is the person's act,
   and the pull connector's row asks for it while it is live. Binding runs on
   every sync, not only the first, so a recording the zap delivers while both
   still run is bound too, if the zap delivers before the sync reaches it;
   one the sync writes first and the zap delivers after is a second note,
   which is why the row asks to revoke the zap.

   It is not a command run against the database. The first design was a
   one-off script taking the pull connector's id, but creating the connector
   queues its first sync at once, and that sync lists the whole source: by
   the time the script could run, every delivered recording had been written
   a second time. The script was removed with this change; nothing else used
   it.

## Consequences

- A recording reaches Mycelium when its audio does, and is completed when its
  transcript and summary exist, without Zapier.
- A connection a person disconnects, or one that needs consent again, fails
  the next sync with that error on the connector's row; nothing is retried
  against a dead grant.
- The worker gains a loop that, with no pull connector, costs one indexed
  query per workspace per `source_sync_poll_interval_seconds` (20 s).
- The note of a recording has several parts from the first sync; a reader
  showing one body joins them.

## Alternatives rejected

- **An advisory lock for "one sync per connector".** The design note named it.
  It holds only as long as one database session, while a run spans many
  transactions (one per recording) and a remote call longer than any of them;
  a lock taken in one transaction would be released before the work it
  guards. A leased column survives the transactions, is visible to "Sync now"
  (which must answer the running sync), and is taken over when its holder
  dies.
- **One body rewritten whole on each sync**, as a push delivery does. A
  person's edit to the summary would freeze the transcript forever, or be
  overwritten.
- **Re-reading every recording on every run.** A year of recordings is
  hundreds of `get_file` calls an hour for nothing; the overlap and the
  re-check window bound it to what can still change.
- **Creating the pull connector without its first sync, then re-keying.** It
  would make the connector's first state a special case that a person must
  know to leave, and a "Sync now" pressed in between would still duplicate.
  The binding inside the sync holds whatever order things happen in.
- **Matching zap items by title.** Titles are editable on the device and not
  unique; the start time is the source's and to the second.

## What it does not cover

- The Plaud 4.0 tool set: its arguments are undocumented, and guessing them
  would make a silent wrong read. A follow-up once an account can be measured.
- A summary the source regenerates weeks later, outside the overlap and the
  re-check window: it is not picked up.
- Deleting a note when the recording is deleted at the source.
- The audio with the database attachment store, which cannot take a stream:
  the recording arrives without audio, which is recorded as missing and read
  again during the re-check window, and the deployment needs the S3 store.
- An agent tool for "Sync now": managing an inbound connector is a person's,
  like the rest of ADR-0086's surface, and a sync spends that person's
  connection.
- The Plaud 4.0 adapter: follow-up task 883628e6.
