# ADR-0118: The transcription tool is the user's, its notes are the workspace's, and no voiceprint outlives the job

Status: Accepted in principle (2026-12-12, by Angelo, task 77fd63ee: who owns
what, and that no voiceprint is kept); mechanics proposed. Rewritten the same
day: the first version kept a per-user voice library, and Angelo replaced it
with naming per recording. Relates to:
[ADR-0101](0101-personal-data-lives-in-a-personal-workspace.md) (personal
data), [ADR-0097](0097-a-connector-reads-a-source-through-an-adapter.md) (one
recording, one note).

This record decides who owns the transcription tool and what it writes, and
how the speakers of a recording get their names without any voiceprint being
stored.

## Context

Mycelium transcribes recordings itself (task 969fe32d), and the segments of a
transcript carry anonymous speakers. Naming them (task 77fd63ee) means
proposing short clips to the person, who listens and says who is speaking.

Recognising a voice from one recording to the next needs a stored voiceprint
per person. Used to identify someone, a voiceprint is biometric data, and here
it is mostly of third parties: colleagues and clients in meetings. A store of
it needs a legal basis for every person in it, a retention bound and an
erasure path, and it is readable by whoever can read where it is kept. The
first version of this record put it in a user-scoped table; the rewrite does
not keep it at all.

Separating the speakers inside one recording needs speaker embeddings too,
but only while the recording is being processed: they are compared with each
other, not with anyone known.

A calendar was considered as the source of names and measured on 10 December
2026: three recordings that day, no event with attendees on the owner's
primary calendar. It is not a source to rely on.

## Decision

1. **The transcription tool is the user's.** It runs for the user the
   connector acts for (`ingest_connectors.acting_user_id`), and its
   configuration and cost are that user's. The service's keys stay a secret of
   the deploy (task 969fe32d).
2. **The notes it writes are the workspace's.** A transcript, with the names
   in its segments, is a part of the recording's note in the workspace the
   connector writes to, and follows the rules of every note: who reads it, who
   edits it, how long it is kept, how it is erased.
3. **No voiceprint outlives the job.** Speaker embeddings are computed inside
   the job that processes one recording, used to cluster its segments and to
   find clusters that are probably the same person, and discarded when the job
   ends. Nothing derived from a voice is written to any table, file or cache,
   in a workspace or outside one.
4. **What the job writes is text.** In the note: each segment's raw speaker
   (the provider's cluster), the suggestions it found ("cluster 1 and cluster 3
   are probably one person", with a confidence) and the clips to propose, as
   time ranges of the recording's own audio. A clip is cut from that audio
   when it is played; it is not a stored copy.
5. **The person names, per recording.** They listen to the proposed clips and
   say who each cluster is, which clusters are one person, which segment
   belongs to someone else. The names proposed to choose from are names already
   written in notes of the same workspace (for example the speakers of other
   recordings in the same project): text the workspace already holds, not a
   voice match.
6. **Reconciliation rewrites the transcript part** with the names, keeps the
   raw speaker beside each name, and a later sync of the same recording keeps
   the names given.

## Consequences

- There is no biometric store, so there is nothing to bound, erase or protect
  beyond the notes themselves, and no legal basis to write for voiceprints.
  Recording people still needs its own basis, as it did before this record.
- ADR-0101 needs no exception: nothing personal is kept outside a workspace.
- Every recording is named from scratch. With two to four speakers that is
  about one clip per cluster, plus one for each uncertain segment.
- A name given in one recording helps the next only as a proposal in a list,
  never as an automatic attribution.

## Known limit

Whether separating speakers inside one recording, without matching anyone
known, falls outside the GDPR's biometric category is a reading of article 9,
not a ruling; it is the common reading, and nothing here depends on a stored
template to hold.

## Rejected

- **A voice library per user** (the first version of this record): a
  user-scoped table under row-level security, recognition across recordings,
  erasure per person. Rejected by Angelo on 12 December 2026 for the biometric
  store it creates and the legal basis it needs for every third party in it.
- **Voiceprints in the recording's workspace:** readable by every member and
  guest, one copy per workspace, erased in as many places.
- **Voiceprints in the personal workspace:** matching a recording in another
  workspace would need reach into it, which ADR-0101 refuses.
- **The calendar as the source of names:** measured, it does not hold the
  meetings that get recorded.
