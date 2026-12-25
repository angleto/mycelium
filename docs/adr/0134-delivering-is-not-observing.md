# ADR-0134: Delivering is not observing

Status: Proposed (2026-12-25, task b4009abd). One point waits for the person:
the licence of the extracted package (decision 10).
Amends: [0078](0078-a-session-is-what-a-person-steers.md) (its promise never to
fail the session covers observation only, and the hooks may now deliver),
[0119](0119-a-rule-restarts-a-session-at-a-successful-boundary.md) (its hook at
the end of a turn answers through the adapter),
[0121](0121-a-run-executes-in-a-client-of-the-hub.md) (a driver also says what
its agent does with tools, and who delivers in a session it drives),
[0127](0127-a-session-is-told-at-its-start-what-there-is-to-do.md) (who the
start text is for, and what limits it).
Relates to: [0079](0079-a-person-writes-to-a-session-through-its-inbox.md) and
[0122](0122-a-question-to-a-person-is-a-record-answered-from-any-interface.md)
(a wake reaches a session through its host's relay and is not an output of a
hook).

This record decides how a host adapter puts text in front of a session's model
and refuses a call, apart from how it reports what the session is doing: the
events, the outputs, which hooks the session waits for, how many processes run,
what counts as delivered, what happens when delivery breaks, what a host without
hooks gets, and where the contract lives.

## Context

ADR-0078 built an observer. Every hook runs `mycelium-hook`, all are
asynchronous but the first and the last of a session, and a fault is logged and
exits 0, so that the hook never fails the session it observes. Three pieces of
work now need the same hooks to do something else: hand the model the working
methods its work calls for (tasks 538a8baa, f6e49cfa, b2b4f38b), and tell it
what other agents wrote to it (a34c214c). A third (4fd0eee5) rings a session
when a person answers.

The promise is no longer whole at 983e654b. `mycelium-hook --boundary` runs on
`Stop` synchronously, waits for the server up to 4 seconds and answers
`{"decision": "block"}`: it delivers and refuses, in Claude Code's own words
written outside the adapter (`session_boundary.py`).

Delivery already exists on one machine, in the hooks of the engineering
handbook, a separate and private repository. It holds a second implementation of
the same hosts' wire formats, and its record of what each reader has received is
written by the sender. Its behaviour is the evidence this record rests on.
Counted over every Claude Code transcript of that machine from 18 to 25 December
2026 (669 files with something in the period, versions 2.1.335 to 2.1.358, the
machine under heavy load):

| What | Count |
|---|---|
| shell calls | 61,344 |
| of them, calls whose four delivering hooks were all stopped at their 5-second limit, and whatever they had to say dropped | 3,368 |
| start hooks of a subagent stopped at the limit, of those that left a record | 882 of 3,489 |
| texts a hook printed after a tool, within the host's limit, and found in the reader's context | 4,799 of 4,799 |
| texts printed at a session's start and found there | 1,560 of 1,560 |
| texts printed at a subagent's start and found there | 2,522 of 2,607 |

The 85 of the last row are neither crashes nor timeouts. Those looked into, in
108 of the files, were all of one kind: when a subagent is taken up again its
start hooks run again, and the host can drop what they print although it records
the hook as a success. Of 45 new texts printed at a second start, 24 have no
record of entering the context; at a first start, none of 396 is missing. The
sender's own record cannot tell any of these losses from a delivery: the hook
ran, printed and ended well.

A compaction is worse. Claude Code runs `SessionStart` again when a **subagent**
compacts: in 106 subagent transcripts, 55 compactions, 55 starts. ADR-0078's
hook takes each for the start of the session. 52 of the 55 subagents were given
the text composed for their parent, and 7 were told that they hold the parent's
task and should go on from there.

What one event with nothing to say costs, in processor time (user and system).
40 rounds, each case once per round in shuffled order, 25 December 2026, the CLI
at 983e654b on CPython 3.12, 8 cores, load average 85 to 110. The machine was
never idle, so the figures are to be taken again on an idle one; the comparisons
are paired within a round. The deliverer is a prototype that reads a bundle of
244 KB and the reader's ledger, and finds that nothing is due.

| Case | median, ms | p10 to p90 |
|---|---|---|
| a bare interpreter | 25 | 22 to 29 |
| the observer as it is | 205 | 147 to 217 |
| the deliverer alone | 73 | 61 to 81 |
| one process: deliver, then observe | 224 | 194 to 240 |
| two processes, in parallel | 280 | 212 to 305 |
| two processes, one after the other | 281 | 224 to 301 |
| one process that loads the observer only when the state changed | 75 | 61 to 83 |
| *second run, load 72 to 92:* the same one process | 72 | 70 to 74 |
| two processes, in parallel, the observer also asking before it loads | 115 | 113 to 118 |

The observer's cost is what it imports before it can say that nothing changed:
`importlib.metadata`, read for a version number, is 35 ms of it. For comparison,
the handbook's hooks spend about 750 ms on one shell call (744 and 781 in two
measurements of 30 rounds), in six processes. Four of the six are the same
program: one hook may return one string of 10,000 characters, so a text that
might be longer is given four hooks, and three of them almost never have
anything to say.

## Decision

1. **Two roles, two promises.** *Observing* reports to the hub what the session
   is doing. ADR-0078's promise stands for it: no fault of it fails the session,
   and the session waits for none of its work, except the one file read of
   decision 5. *Delivering* puts text in front of the model, or refuses a call
   or an end. The session waits for it, up to a limit, and it may stop what the
   model asked for. It promises three other things: it never waits for the
   network, it never says "delivered" on its own word (decision 6), and when it
   breaks the session goes on without it (decision 7).

2. **One vocabulary of events, for adapters and drivers.** Every event names its
   *reader*: the session, or one subagent in it. Two readers share a session and
   never a context.

   | Event | Carries | Claude Code | Codex | agy | Gemini CLI |
   |---|---|---|---|---|---|
   | `started` | why: startup, resume, clear, compaction, fork | `SessionStart`, `SubagentStart` | same names | `SessionStart`; a subagent has an id other than its root's | `SessionStart` |
   | `prompted` | | `UserPromptSubmit` | same | `PreInvocation` | `BeforeAgent` |
   | `call_asked` | tool, arguments, call id | `PreToolUse` | same | `PreToolUse` | `BeforeTool` |
   | `calls_settled` | per call: tool, arguments, outcome, files touched | `PostToolBatch` | `PostToolUse`, one call | `PostToolUse`, one call | `AfterTool`, one call |
   | `ending` | turn, or subagent; whether an end was already refused | `Stop`, `SubagentStop` | same | `Stop` | `AfterAgent` |

   The observer's own kinds (attention, person idle, close) stay as they are. A
   failed call is a settled call with that outcome, not another event. *Files
   touched* is a field of a settled call, computed by the adapter, not an event:
   a second event for the same fact would be a second thing to deliver on. An
   outcome the host does not tell is `unknown`, never `ok`. On Claude Code that
   is every call of a batch: a call has its arguments and its result as text,
   and one that failed or was refused differs only in what that text says.
   Nothing decided here needs more: a command that failed may still have written
   a file, and methods handed over for a call that was refused are early, not
   wrong.

3. **Four outputs, declared with their limits.** `start_context`;
   `step_context`, text the model reads before its next step; `refuse_call`,
   with a text; `refuse_end`, with a text. The promise of `step_context` is
   "before the next step" and not "with the result", because that is what every
   host can keep: Claude Code and Codex put it beside the result, agy hands it
   over at the `PreInvocation` that follows. An adapter declares, as data, which
   it can produce, and for each text the limit, its unit, what the limit is
   counted on and whether a receipt can be read (decision 6). `HostCapability`
   gains `step_context`, `call_refusal`, `end_refusal`, `subagent_events` and
   `delivery_receipt`, so that the sessions page says what a session lacks.
   `refuse_end` is asked at most once per turn for the same reason, only of a
   reader that started, and the adapter holds each host's own guard against a
   loop. Changing a call's arguments, which Claude Code and agy allow, is not an
   output: what runs would no longer be what a person or a rule approved.

4. **The session waits only at events that can answer.** On Claude Code those
   are the two starts, `UserPromptSubmit`, `PostToolBatch`, the two ends, and
   `PreToolUse` with a matcher naming the tools a call can be refused for or
   whose files must be looked at before they run. Never `PreToolUse` on every
   tool. `PostToolUse` and `PostToolUseFailure` stop being registered for
   delivery: a batch is one process for 1.73 calls on average (92,499 calls in
   53,536 steps of the week above), it covers failures, and two deliveries never
   race for the same reader. A host without a batch event delivers per call.

5. **One process per event, and nothing slow after the text.** `mycelium-hook`
   stays the one entry point. It finds the deliverer by its presence, a module
   looked up by name and not through the metadata of the installed packages,
   whose import alone costs 35 ms; without one it observes as today. In one
   process it delivers, writes its text, and then asks the observer's question:
   is there anything to report? The answer is one read of the state file. Only
   when there is, a detached process with none of the hook's streams makes the
   report. Nothing else may come after the text, because a host that stops a
   process at its time limit drops what it had already printed. Measured: a
   complete answer, printed some 20 seconds before the limit, was in the host's
   own record of the stopped hook and never reached the model.

   Two savings are in this, and they were measured apart. Asking before loading
   is the larger: it takes the observer from 205 ms to 43. Sharing the process
   is worth 44 ms more, the cost of a second interpreter (40 rounds of 40), and
   leaves the event at what the deliverer costs alone (72 ms against 72). Merged
   as they are, one process saves 52 ms of processor time (37 of 40) and no
   waiting.

   A start is the exception. One string holds at most 10,000 characters and the
   median start of a subagent hands over 28,321 (86 starts, 24 and 25 December),
   so a start registers the same command several times. The copies are alike:
   each takes from the reader's queue the next texts that fit. A copy that is
   stopped loses nothing, because what it took is still owed.

6. **Delivered means the reader's side shows it.** For each reader and each text
   there are three states. *Owed*: the reader should have it. *Sent*: a hook is
   about to print it, with its fingerprint (sha256) and the length of the
   reader's transcript at that moment, written before the printing. *Held*: the
   adapter has found the same text among the context records of that reader's
   own transcript, after the last compaction. Only the third is "delivered", in
   the record and in anything the kit reports.

   - It is looked for from the model's next message on, not before. In a session
     made for this, 26 texts of 26 were in the transcript by the following step,
     and 3 of 10 were not yet there when the next hook of the *same* step ran.
   - A text sent and not found by then, in a transcript where other receipts are
     found, is owed again, and goes with the next event. After three attempts it
     is *undeliverable*, and decision 7 says who hears of it.
   - The transcript is read only when something is sent and unconfirmed, or a
     run was left open (decision 7), and only the bytes added since: 26 KB at
     the median step, 0.4 ms of processor time to read (p99 6 ms).
   - What is compared is the whole text, not a token put in it. A text over the
     limit is replaced by a preview of its first 2,000 characters, and a token
     at its head would be found there.
   - Only a context record counts. A model that prints the ledger, or quotes a
     text, has the same words elsewhere in its transcript.
   - A start with cause `compaction` or `clear` empties that reader's held
     texts, and no other reader's. One with cause `resume` does not: the host
     puts back what it had saved.
   - A refusal needs no receipt. The call that did not run is one.
   - **Where no receipt can be read, the state stays *sent*,** shown as "sent,
     unconfirmed" and never as delivered. It is not sent again, because nothing
     would ever stop it. This is the case of a host whose payload names no
     transcript, of a run that keeps none, and of a transcript whose form is not
     recognised. The start text is the probe: if its receipt is not found,
     receipts are off for that session and the doctor says so.

7. **When the deliverer breaks, the session goes on, and the next run says it.**
   No host is asked to block on a failed hook, though Claude Code can
   (`onFailure: "block"`): a fault here would stop every session of the person
   at once. A process that is killed cannot log, so nobody waits for its word:

   - each run opens an entry in the reader's ledger and closes it. An entry left
     open is a broken run, seen by the next one;
   - the event is not lost with it. The same added bytes of the transcript list
     the calls that no run has recorded, and the next run evaluates them as
     settled. What a shell command changed on disk is then known only from the
     command's own text, and the entry says so;
   - an exception, an open entry and an undeliverable text go to `hooks.log`;
     the next event that reaches the model says in one line what did not arrive;
     `mycelium doctor` fails its check while any is newer than a day;
   - the time limit of a delivering hook is 30 seconds and the deliverer stops
     itself at 10. The two numbers are chosen, not measured. What is measured is
     that 5 seconds protected nobody: of the hooks that did deliver after a
     tool, one in a hundred took over 4.7, and the slower ones turned a wait
     into a loss.

   It follows that a refusal is guidance that holds while the deliverer works.
   It is not a security boundary, and nothing may rest on it that a permission
   of the host or a check of the server should hold.

8. **A host without hooks asks.** As ADR-0127 answers a client without a start
   hook with the same text through `whoami`, a session with no delivering hook
   asks for its methods, naming the facets and stacks of its work. The server
   answers from the approved bundle with the evaluator the kit uses, the same
   code. The answer is whole each time and carries the bundle's digest. It is
   the receipt of itself. Who may ask, and for which bundle, is task b2b4f38b's
   to say. What such a session lacks is declared, not imitated: no event reveals
   a stack by itself and nothing is refused.

9. **In a driven session the driver reports and the host's hooks deliver.**
   ADR-0121 decision 7 stands: one reporter, the driver. Its closed list of
   events gains `call_asked` and `calls_settled`, which a driver over the Agent
   Client Protocol has from `tool_call` and `tool_call_update`, with their
   locations. That protocol has no way to add text before the next step, so a
   driver declares no `step_context`. Where the driven program runs its own
   hooks, as Claude Code does in print mode, they deliver and report nothing;
   where it does not, decision 8 holds. There is never a second deliverer: the
   ledger belongs to the reader, and whoever holds its lock is the one that
   sends.

10. **The contract is a package of its own, now.** `agent_harness_adapters`,
    distribution `agent-harness-adapters`, becomes a member of this repository's
    workspace, with the standard library as its only dependency. It holds the
    vocabulary, the four adapters, the ledger, the files a command touched, and,
    as a module that imports none of these, the evaluator of a bundle. `cli` and
    `core` depend on it. The reason not to wait for a second consumer is that it
    is here: `HostCapability` is written twice today, in `core` and in `cli`,
    with a test that holds the copies equal, and decision 8 makes the server run
    the evaluator, which `core` cannot import from the CLI. What ties the
    contract to the CLI is two imports: `config.state_dir` in `agent_host.py`
    and `hook_entry` in `hosts/claude_code.py`; the directory and the command
    become arguments. The move comes first and changes no behaviour; the new
    events come after it. When the engine delivers, the handbook's copy of the
    wire formats is deleted, not kept as a consumer.

    **The licence is open, and it is the person's.** What the decision has to be
    taken knowing:

    - this code is AGPL-3.0-or-later, in a public repository, with an
      attribution term under section 7(b) and a commercial licence on offer;
    - `git log` over `agent_host.py`, `session_hook.py`, `hook_entry.py` and
      `hosts/` names one author, Angelo Leto, on all 27 commits, and `git blame`
      gives the same author every line; no commit names a co-author;
    - the detection of touched files and part of the wire formats come from the
      handbook, whose repository is private and grants no licence at all: moving
      them here is a second licensing act, under either licence. The same single
      author, on all 16 commits of the three files;
    - Apache-2.0 lets others build closed products on the package and drops the
      section 7(b) attribution for it; a copy once published under it stays so.
      An AGPL program may depend on an Apache-2.0 package; the reverse would
      bring the AGPL with it.

    > Confirmation of the person: **not given yet.** Until it is written here,
    > with its date and place, the package is a workspace member under this
    > repository's licence, and is not published on its own.

11. **The start text's limit is per text, not shared.** Measured on Claude Code
    2.1.358 in a throwaway project: three `SessionStart` hooks of 9,900
    characters each arrived whole, and the model read back the first and the
    last word of each; a fourth of 10,400 was replaced by a preview of its first
    2,000. They arrived in the order the processes ended, not in that of the
    settings. In the week above 184 of 616 starts held more than 10,000
    characters in all. The 3,000 tokens of ADR-0127 therefore do not compete
    with another hook's text on Claude Code. On Codex the limit is about 2,500
    tokens for each handler, so ADR-0127's text would be cut to a preview there:
    that adapter sets `additionalContextLimit` on the start hook it registers.
    And the start text of ADR-0127 is for the session: at a subagent's start or
    compaction the adapter does not ask for it.

## What was attacked

The first design of this record was: one process per event, a token in each
text, the token found in the transcript as the acknowledgement. What tried to
break it, and what changed:

- **A deliverer that fails silently.** A killed process loses more than its
  text: it loses the event, so the next run would not know that a file was
  touched. Added: the open entry in the ledger, and the calls read again from
  the transcript (decision 7).
- **The token.** A text over the limit is cut to a preview that keeps its head,
  token included, and would count as delivered. Replaced by the whole text's
  fingerprint: over the week it found 4,799 texts of 4,799 after a tool, and
  rightly did not find the one over the limit.
- **A receipt that is late.** Looking for it at the next hook would have sent
  again 3 texts of 10. Changed to the next step.
- **A receipt that stops existing.** Claude Code and Codex both write that the
  form of their transcripts is internal and may change with any release. In the
  week it held across ten releases of Claude Code. What protects from the day it
  does not is that a missing receipt never becomes a claim, in either direction:
  the start text is the probe, and without it nothing is sent twice.
- **One process per event.** It does not hold at a start, where the text is
  three times what one process can hand over (decision 5).
- **Two readers in one session.** The compaction of a subagent, above. In a
  session made for this, the `SessionStart` of a subagent's compaction named the
  subagent 3 times of 3, so the adapter can tell the two apart. Each compaction
  also ended with a `SubagentStop` of an agent that had never started and had no
  type: the compaction itself. Refusing that end would have held the compaction
  up, so an end is refused only to a reader that started.
- **A synchronous hook on every step.** It is one process per step where the
  handbook's hooks run four per call. The session waits for the deliverer alone:
  at most 74 ms of elapsed time in the fastest tenth of the runs above, 0.8 s at
  the median with a load of about 95 on 8 cores. The same day the median of
  4,360 shell calls took 9.6 s from the model's request to its result.
- **A host that gives no transcript.** Nothing was found that proves delivery
  there. The state *sent* says it.

## Consequences

- **ADR-0078** keeps its promise for observing. The sentence "only
  `SessionStart` and `SessionEnd` are synchronous" is replaced by decision 4,
  and the one entry point of its amendment of 2026-12-17 is kept and extended.
  With the hooks on every single call gone, a session that waited for a
  permission is seen working again when its batch ends, not when the first of
  its calls does.
- **The server takes the new capability names first.** They are an enumerated
  input and a database check (`ck_agent_sessions_capabilities`), so they need a
  migration, words on the sessions page, and a release of the server before a
  CLI that sends them: an older server refuses to open the session.
- **The package ships with the CLI.** The Homebrew formula installs the CLI from
  one source archive; the release has to build and pin the package beside it.
- **ADR-0119**: `--boundary` answers through `refuse_end`. It is the one hook
  that waits for the server while the session waits for it, for the sessions of
  its experiment, and it ends with the experiment. Until then the experiment's
  recorder keeps its own asynchronous hook on `PostToolUseFailure`, since a
  batch does not say which call failed.
- **Task 538a8baa** gets its vocabulary here. Three sentences of it change:
  files touched are not an event but a field; an event before *every* tool,
  whose cost it asks to measure, is not registered; the extraction comes first,
  not when a second consumer appears.
- **Task f6e49cfa** changes in two sentences. "It records the events at the
  moment it delivers" becomes: it records what it sent, and what it delivered
  when the receipt is found. "It resets the count at a start and at a
  compaction" becomes: of the reader that started or compacted, which on Claude
  Code can be a subagent. The fingerprint per delivered text that its comment
  asks for is in the ledger.
- **Task b2b4f38b** is not contradicted: the server evaluates a bundle, it does
  not build one.
- **Task a34c214c** changes in one sentence, its scope 3: the hook that reports
  does not hand over the pointers the server returned. That process is detached
  and has nobody listening. It puts them in the reader's queue, the next event
  that can answer hands them over, and the worker's cursor moves when their
  receipt is found. Its limit of one request in five minutes stays, on the
  asking. On a host without receipts its "once only, after the cursor's
  confirmation" cannot be promised: there the cursor moves at *sent*, and says
  so.
- **Task 4fd0eee5** needs nothing new here. A wake enters through the relay, the
  session sees a prompt, and `prompted` is an event at which what is owed goes
  out.
- A defect to correct apart from all this: `session_hook._start` opens the
  session again, and hands out its start text, when a subagent compacts. The
  payload names the subagent, and `parse_hook` already reads it.

## Alternatives rejected

- **A second command beside `mycelium-hook`.** It isolates the two better: a
  crash in one cannot touch the other. In one process the order gives the same:
  the text is written before the observer's question is asked, and both parts
  are guarded. The cost is another interpreter for every step of every session,
  and two entries in the person's settings that can go out of step.
- **A daemon the hooks ask, or HTTP hooks.** It would save the interpreter's
  start. It adds a process whose death stops delivery in every session at once,
  and a hook must start anyway to notice that. Worth reopening if the cost of
  the one process is felt.
- **Delivering from an asynchronous hook.** Claude Code hands its text over at
  the next turn of the conversation: after the work the text was about.
- **The sender's record as the acknowledgement,** with a longer time limit. It
  is what runs today. A longer limit removes the kills and not the texts the
  host drops while calling the hook a success.
- **The model acknowledges.** It costs tokens at every delivery, and a model
  that did not get a text cannot say so.
- **Handing a host without hooks everything at its start,** through the text of
  ADR-0127. The bundle built today holds 145,343 characters of methods, more
  than ten times that text, and most of them are about work the session will not
  do.
- **One entry of the vocabulary per host event.** The engine would then hold a
  table of hosts, which is what an adapter is for.
- **Growing the contract inside `mycelium_cli` and extracting it later.** See
  decision 10: the second consumer exists, and what is written before the move
  is moved.
- **Blocking when the deliverer fails.** See decision 7.

## What this does not cover

- **The files that define an agent for a host** (its model and effort), raised
  on the task as a ninth point. They are not an event nor an output: they are
  written outside any session, in files the person also writes by hand, and what
  they need is a rule of ownership. That is a record of its own.
- **Which methods, and when.** Conditions, order and what is sent again after a
  compaction belong to the bundle and its evaluator (f6e49cfa).
- **A delivery nobody could observe.** A receipt says the text entered the
  context. It does not say that the model read it, or followed it.
- **Codex and Gemini CLI were not run.** Neither is installed where this was
  measured; what is said of them comes from their references, read on 25
  December
  2026. Codex may name no transcript in the payload. Gemini CLI keeps a text
        added at `BeforeAgent` for that turn only, so its adapter must say how
        long a text lasts before "held" can mean anything there. agy was
        measured on 23 December on two conversations (1.6.3): its full
        transcript keeps an added text whole, one of 10,182 characters included.
- **Hooks that are installed and do not run.** agy and Codex run a hook only
  after the person has reviewed it. The adapter says that its host asks for it,
  and the doctor tells "installed, not reviewed" from "installed".
- **Tools that pass no hook**: Codex's hosted tools, agy with `--remote-agent`.
- **The version of Claude Code from which `PostToolBatch` exists** was not
  established. An adapter that finds an older one delivers at `PostToolUse`.
