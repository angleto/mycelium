# ADR-0118: The transcription tool is the user's, the notes it writes are the workspace's

Status: Accepted in principle (2026-12-12, by Angelo, task 77fd63ee: who owns
what, and where voiceprints live); mechanics proposed. Amends
[ADR-0101](0101-personal-data-lives-in-a-personal-workspace.md) with one
exception, the voice library. Relates to:
[ADR-0097](0097-a-connector-reads-a-source-through-an-adapter.md) (one
recording, one note), [ADR-0002](0002-multi-tenant-optimistic-concurrency-rls.md)
(row-level security).

This record decides who owns the transcription tool and its state, where the
association between a person and their voice is stored, how it reaches a
recording in a workspace and how it is erased.

## Context

Mycelium transcribes recordings itself (task 969fe32d), and the segments of a
transcript carry anonymous speakers. Naming them (task 77fd63ee) needs a voice
library: for each person the user has named, a voiceprint, so that the next
recording proposes the name instead of asking again.

A voiceprint used to identify someone is biometric data, and here it is mostly
of third parties: colleagues and clients in meetings. Three places were
considered for it.

- The workspace that holds the recording. Everything in a workspace is
  readable by every member, guests included (ADR-0101), so a client invited
  into a workspace could read a colleague's voiceprint and recognise them in
  their own recordings. The same person appears in recordings of several
  workspaces, so there would be one copy per workspace and erasing a person
  would mean finding them all.
- The user's personal workspace (ADR-0101). Matching runs on a recording in
  workspace W and would have to read another workspace; ADR-0101 refuses
  reach into a personal workspace from outside on purpose, and any grant
  across workspaces must refuse it as either side.
- An area of the user that is not a workspace. Measured on 2.6: row-level
  security by user already exists (`p_memberships_self_read` on
  `memberships`, `p_telegram_links_self` on `telegram_links`, both on
  `app.current_user`), so this is an existing mechanism, not a new axis.

Today a connector lives in a workspace and acts for one user
(`ingest_connectors.acting_user_id`, `mcp_connections.owner_user_id`).

## Decision

1. **The transcription tool is the user's.** Its state belongs to the user who
   runs it: the voice library and the record of what their transcriptions
   cost. The service's keys stay a secret of the deploy (task 969fe32d), not
   the user's.
2. **The notes it writes are the workspace's.** A transcript, with the names
   in its segments, is a part of the recording's note in the workspace the
   connector writes to, and follows the rules of every note: who reads it, who
   edits it, how long it is kept, how it is erased. A name in a transcript is
   text, not biometric data.
3. **The voice library is a user-scoped table.** `voice_prints(id, user_id,
   label, embedding, model_id, created_at, updated_at)`, row-level security
   `user_id = app.current_user` for reading and writing, the same shape as
   `telegram_links`. `label` is the name the user gave; it references no row
   of any workspace, because the library serves every workspace the user works
   in. `model_id` names the embedding model: a print is compared only with
   embeddings of the same model, and a model change re-enrols rather than
   compares across models.
4. **Matching runs for the connector's acting user.** The job that transcribes
   a recording in W opens its library read with `app.current_user` set to the
   connector's `acting_user_id`, and only while that user is a member of W.
   Another member's recordings in W never use this user's library.
5. **Only a name crosses into the workspace.** The embeddings of a recording's
   speaker clusters are computed in the job and not persisted in W; what the
   job writes in W is the proposed name and its confidence, as transcript
   content. When the user names a cluster, the cluster's embedding goes into
   their library: the flow from W to the library is the user's own act on a
   recording they can read.
6. **Retention is until the user erases it** (Angelo, 12 December 2026:
   "voglio salvare le impronte e i nomi e poterle cancellare quando
   necessario"). Erasing an entry deletes the print and its label from the
   library, in one place. The names already written in transcripts stay: they
   are note content, and removing them is an edit of the note under the
   workspace's rules (decision 2). Deleting the user deletes their library
   (`ON DELETE CASCADE` on `user_id`): unlike a personal workspace, the library
   has no content of its own that should outlive the person who built it.

## Consequences

- One library per user across all their workspaces; recognition improves
  wherever they record, and erasing a person is one delete.
- Two users who name the same person hold two prints. Nothing reconciles them,
  by design: a shared library would be readable by people the user did not
  choose.
- A recording in a workspace the user has left is no longer matched, and its
  names stay as written.
- ADR-0101's rule "personal data lives in a personal workspace" has one stated
  exception, data that a user's tool needs in every workspace and that no
  other member may read; the MCP server's instructions say so when the table
  ships.

## Known limit

The isolation stops at the user and at the people who administer the server
and its database, as in ADR-0101. The legal basis for processing third
parties' voiceprints (their consent or another) is not decided here; it is
to be written before the library is used on real recordings.

## Rejected

- **Prints in the recording's workspace:** readable by every member and guest,
  duplicated per workspace, erased in as many places.
- **Prints in the personal workspace:** matching would need reach from W into
  it, which ADR-0101 refuses for a reason that still holds.
- **Erasing a print also rewrites the names in transcripts:** it would make a
  user-scoped action edit workspace content, possibly in workspaces the user
  can no longer write to, and it mixes the tool's state with the notes'.
