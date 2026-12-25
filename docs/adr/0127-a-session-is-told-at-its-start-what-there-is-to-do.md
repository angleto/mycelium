# 0127 A session is told at its start what there is to do

What an agent's session is given before its first prompt, which function
composes it, how it reaches a client with a start hook and one without, and
what happens when it does not all fit.

- Status: proposed 2026-12-19
- Amends: [0078](0078-a-session-is-what-a-person-steers.md) (the start hook
  carries more than the join key),
  [0119](0119-a-rule-restarts-a-session-at-a-successful-boundary.md) §6 (what
  the successor of a reset is told)
- Builds on: [0126](0126-a-task-hands-its-context-to-whoever-takes-it.md)
- Amended by: [0134](0134-delivering-is-not-observing.md) (accepted 2026-12-25,
  not built yet): who the start text is for, and what limits it on each host

## Context

The person starts a session by pasting a prompt: what the project is doing,
which tasks come next, what another session holds. They wrote it by hand, or
had the previous session write it in a file, and both age from the moment they
are written. The hub already held all of it.

Two things were in its place. `whoami` recalled the agent memory lane with a
query that asked for the "operational state", so notes about what was in
progress came back by similarity, days old and beside notes that contradicted
them. And the start hook wrote a text of its own for the successor of a reset:
a second composer, which said which calls to make and nothing of the task.

Three limits decided the shape. Claude Code gives a start hook's text at most
10,000 characters. The hook has 10 seconds, and the session opens inside them.
A session that starts has no worker yet, so "not my own work" cannot be asked
of the worker, as the queue does.

## Decision

1. **One function.** `startup_context` composes the start as one text, and
   each task in it is the text of `task_context.compose_task_context`,
   verbatim. Nothing else writes about the work at a session's start.
2. **Two ways in.** The `SessionStart` hook of every host that has one sends
   the registered session's id, and the server finds the project from the name
   the session was opened with (exact, whatever the case; a worktree is its
   repository). A client with no hook calls `whoami(project, role)`. The route
   and `mycelium auth whoami --project` give the same text. The hook adds the
   join key, which only its machine holds. `whoami` with no argument is
   unchanged, except that its recall no longer asks for the state of the work.
3. **Which tasks.** A session that holds tasks is told about those. The
   successor of a reset is told about the task it takes back. Any other
   session gets the head of its role's queue: what `task_pull` would hand out,
   by the same clause and in the same order. `implement` is the default;
   `verify` leaves out what the calling identity authored, by the rule that
   keeps an author from closing its own work
   ([0102](0102-a-model-closes-work-it-did-not-author.md)).
4. **Then what changes most.** The tasks of the project that wait for a
   person's decision, and what the other sessions hold.
5. **A budget in tokens** (`startup_context_budget_tokens`, 3000), and the
   whole text stays within it. The first three tasks share the room; the
   decisions and the holders together take at most a third. A task whose
   context cannot be cut to fit (a send-back never is) is left out and the
   next one is given. Everything left out is counted, with the reason and the
   call that returns it: over the budget, not takeable now, the caller's own
   work, or because the session already holds a task.
6. **It takes and consumes nothing.** Tasks are still taken with `task_pull`
   or `task_lease_acquire`, and the handoffs of finished predecessors are
   consumed there.
7. **Absence is said.** A project nobody knows, an empty queue, a scope that
   does not read tasks and a server that did not answer each say so. None of
   them reads as "nothing to do".

## Consequences

- Every session opened by a hook starts with up to 3000 tokens more, also one
  opened for a question that has nothing to do with the queue.
- The start makes two calls, each with the hook's timeout of 4 seconds. If the
  second fails the key is still delivered, and the agent is told how to ask.
- Identity is wider than worker. A person whose sessions all use one
  credential sees an empty `verify` list when every task there is theirs; the
  text gives the count, and `task_pull` in `verify`, which asks the worker,
  still hands them out to a session that did not write them.
- A project's name that two projects share but for the case is refused as
  ambiguous. It was a server error.

## What it does not cover

- Proposals that wait for a person's confirmation are not listed: they carry
  no project.
- The limit on injected text was measured on Claude Code. The same budget is
  assumed to fit Codex and Gemini CLI. Antigravity goes through the same
  adapter and has not been seen showing it.
- A directory whose name is not the project's gets no tasks. The text says so
  and how to name the project.
- The text is composed at the start and ages with the session. The take reads
  the tables again.
- Text inside a frame can still persuade a model, as ADR-0126 says.
- A button that starts a session, and installing the hooks on a machine.

## Measure in use

Two weeks after the release: sessions started by each way in, new files of
next-session prompts, and handoffs that carry something outside the hub. If
people still paste a prompt, what they paste is what is missing here.

## Alternatives rejected

- **A text in the hook.** It was there for the reset. Two composers drift, and
  a client with no hook has neither.
- **The state from memory.** A recall returns a few notes by similarity, and
  one that says "in progress" does not stop saying it when the work ends.
- **A tool of its own over MCP.** One more thing to choose at the moment the
  agent knows least. `whoami` is already the first call.
- **The project from the agent.** It guesses from a path or from what it
  remembers, and the session already names it.
- **Matching part of a project's name.** A directory called `site` would get
  the tasks of another client's `site-old`.
- **A stored summary of the session that ended.** It is a second place for the
  state, and it is wrong as soon as anything else moves.
- **Titles only, with no context.** Fewer tokens, and then the agent rebuilds
  the context call by call, which is what ADR-0126 ended.
