# 0136: a creation answers with what it resembles, and is never stopped

Status: accepted 2026-12-25 (task afcfc1b2). Builds on
[0133](0133-a-notes-title-is-its-own-source-in-the-search-index.md) (the title
of a note has its own vector).

## Context

Creating a task or a note looked for nothing like it. Sessions working in
parallel opened tasks that were open already, and `duplicated` came later, when
somebody noticed and somebody else paid for the reconciliation. Asking the
author to search first does not work: what was written in other words is not
found, and whoever is in a hurry does not ask.

What to answer was measured before building it, on this project's own
workspace. 39 tasks had been closed as duplicates or merged into another. Where
the later text already named the earlier task there was nothing to tell its
author, and those were left out. For the 25 creations that remain, the title
and the description of that day were compared with every task created before
(2,321 in all, bge-m3):

| what is shown | duplicates found | price |
|---|---|---|
| above a cosine, titles | 10 of 25 | a hint on 10% of the other creations |
| above a cosine, title and description | 13 of 25 | the same |
| the three nearest | 21 of 25 | three lines, always |
| the same creations read by a model that sees the five nearest titles | 20 of 25 recognised | 3 wrong among 60 creations taken at random |

The highest cosines are series: weekly meetings, numbered chapters, the steps of
one plan. A cosine cannot tell them from duplicates, and a reader of the titles
can. The order works and the threshold does not.

## Decision

1. **The answer of a creation carries `similar_existing`**: up to three items of
   the same kind that already exist, nearest first, each with its id, its title
   and, for a task, its state. No second call: whoever is in a hurry would not
   make it.
2. **To a model, always the three nearest**, with no threshold and no score.
   Being listed is not being a duplicate, and the tool's description says so and
   says what to do with one that is. "Model" is `services/caller`'s answer:
   every credential that is not a person's own session, over MCP or REST.
3. **To a person, only what is near enough**, at a cosine that one creation in
   twenty reaches: 0.70 for a task (9 of the 25 duplicates, from the title
   alone), 0.90 for a note. The web says it beside the
   new item, with a link and a way to dismiss it.
4. **The creation is never stopped** and asks for no declaration. The server does
   not know which of the three is the duplicate, so it would have to ask at
   every creation, almost always for nothing.
5. **Null is "not compared"** and an empty list is "nothing to say": the embedder
   was late or failed, the item is out of the index or has no title, or the
   credential writes that kind and may not read it. An item that exists and has
   no vector yet, because the embedder failed when it was made, is not among
   those compared until the backfill writes one.
6. **Left out**: what the text already names by its id, in any form, the parent,
   the trash, a note held at the review gate, what is out of the index.
7. **The vector is the index's own**, computed once: the comparison asks for it
   before the commit and the index stores the same one
   (`services/index_ahead`). Title and description for a task, the title for a
   note.

The comparison runs in a savepoint that is always undone: it only reads, and
what it sets for its query does not reach the rest of the transaction. If it
fails, or a query of it runs for more than two seconds, the item is created and
the answer says null.

It reads outside the project a request names (`X-Project-Id`). The row rule of
the vectors keeps to that project and the ones of tasks and notes do not, so
under it a task that exists was answered as "nothing near". Nothing more becomes
readable: the caller reads those tasks and notes already. A search with that
header still hides them, which is a decision on the rule itself (task 116e6167).

Its query is written for the vector index, and three things keep it there: only
the distance in the order, the task's state read outside, and a plan made at
every call (`plan_cache_mode`), because from the sixth on a connection Postgres
kept one that reads every vector. The index is approximate: where many vectors
of another kind are almost the same, its walk can end among them and answer
fewer than three, or none. A short answer is therefore asked again of every
vector, with two seconds of its own.

## Consequences

- An agent reads about 530 characters more at each creation (mean over the
  creations of the sample; 630 at the 95th percentile).
- A creation takes longer by the comparison alone, the vector being the one the
  index computed anyway. On a machine with ten times the work it can carry, over
  several runs: median 70 to 250 ms with 2,353 tasks, 90 to 165 ms with 46,452
  (twenty times today's). The 21 of 25 are found at both sizes.
- The reading boundary is the workspace, as for search: the nearest may be in
  another project, which is where the duplicate that opened this task was.
- Two items created at the same moment do not see each other: each is compared
  with what is committed. The next one sees both.
- What creates without anybody reading the answer (mail, connectors, recurring
  tasks, Telegram) is unchanged.
- The thresholds belong to the embedding model. A new model needs them read
  again; the three nearest need nothing.

Not measured: whether an agent at work acts on the three lines (the reader above
was asked to judge), and how many duplicate notes are found (no sample exists).
The 25 are duplicates that somebody discovered; the ones nobody did may be
harder.

## Alternatives rejected

- **A threshold for everybody.** See the table: at a price of one hint in ten
  creations it misses about half.
- **Refusing the creation until the author links the duplicate or declares the
  difference.** It asks at every creation, because of the reason in point 4, and
  a declaration asked every time is written without reading.
- **A reason beside each item** ("same rare words in the title"). The reader that
  recognised 20 of 25 saw titles only.
- **A separate tool that looks for similar items.** It is `search`, which exists
  and is not called before creating.
