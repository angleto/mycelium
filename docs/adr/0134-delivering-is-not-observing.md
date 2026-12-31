# ADR-0134: Delivering is not observing

Status: Accepted (2026-12-25, task b4009abd; proposed the same day). Two points
were Angelo's and he decided both that day: the figures taken on a loaded
machine (see the Context) and the licence of the extracted package (decision
10). Not built yet: tasks 538a8baa and f6e49cfa wait for it.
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
written outside the adapter (`session_boundary.py`). And the two ends of a
session have always waited for the hub: a start for two calls, a close for one.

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

The 85 of the last row are neither crashes nor timeouts. When a subagent is
taken up again its start hooks run again. A second count, taken two hours later
and keeping the order of the records, finds that of 155 new texts printed then
80 have no record of entering the context, although the host records each hook
as a success; at a first start none of 1,679 is missing. That the host drops
them is an inference: what is counted is a record that is not there. The
sender's own record cannot tell any of these losses from a delivery: the hook
ran, printed and ended well.

A compaction is worse. Claude Code runs `SessionStart` again when a **subagent**
compacts: in 106 subagent transcripts, 55 compactions, 55 starts. ADR-0078's
hook takes each for the start of the session. 52 of the 55 subagents were given
the text composed for their parent, and 7 were told that they hold the parent's
task and should go on from there.

What one event with nothing to say costs, in processor time (user and system).
40 rounds, each case once per round in shuffled order, 25 December 2026, the CLI
at 983e654b on CPython 3.12, 8 cores, load average 85 to 110. The deliverer is a
prototype that reads a bundle of 244 KB and the reader's ledger, and finds that
nothing is due.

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

These are the figures of a loaded machine and say nothing of an idle one. The
decision does not rest on them but on the comparison, paired within each round.
One process cost less than two in 40 rounds of 40 where both ask before they
load the observer (72 ms against 115), and in 37 of 40 with the code as it is
(224 against 280). Angelo accepted figures taken under load on 25 December 2026
(comment 32112551 on task b4009abd).

The observer's cost is what it imports before it can say that nothing changed:
`importlib.metadata`, read for a version number, is 35 ms of it. The last three
rows are lower bounds. Their observer reads the session's state file and nothing
else, where a real one also parses the event through the adapter and asks
whether the reset shadow (ADR-0081) records this project. The two last rows
leave out the same, so the difference between one process and two stands.

For comparison, the handbook's hooks spend about 750 ms on one shell call (744
and 781 in two measurements of 30 rounds), in six processes. Four of the six are
the same program: one hook may return one string of 10,000 characters, so a text
that might be longer is given four hooks, and three of them almost never have
anything to say.

## Decision

1. **Two roles, two promises.** *Observing* reports to the hub what the session
   is doing. ADR-0078's promise stands for it: no fault of it fails the session.
   Between the two ends of a session nothing waits for its work, only for the
   question whether there is any (decision 5). At the two ends the session does
   wait for it, and for the hub: at the start because the key and the text of
   ADR-0127 have to be in the context before the first prompt, at the end
   because the process is exiting. Decision 4 has the limits.

   *Delivering* puts text in front of the model, or refuses a call or an end.
   The session waits for it, up to a limit, and it may stop what the model asked
   for. It promises three other things: it hands over only what is already on
   the machine, so it never waits for the network; it never says "delivered" on
   its own word (decision 6); and when it breaks the session goes on without it
   (decision 7).

2. **One vocabulary of events, for adapters and drivers.** Every event names its
   *reader*: the session, or one subagent in it. Two readers share a session and
   never a context.

   | Event | Carries | Claude Code | Codex | agy | Gemini CLI |
   |---|---|---|---|---|---|
   | `started` | why: startup, resume, clear, compaction, fork | `SessionStart`, `SubagentStart` | same names | `SessionStart`; a subagent has an id other than its root's; no event known for a compaction | `SessionStart`; for a compaction `PreCompress`, which comes before it |
   | `prompted` | | `UserPromptSubmit` | same | `PreInvocation` | `BeforeAgent` |
   | `call_asked` | tool, arguments, call id | `PreToolUse` | same | `PreToolUse` | `BeforeTool` |
   | `calls_settled` | per call: tool, arguments, outcome, files touched | `PostToolBatch` | `PostToolUse`, one call | `PostToolUse`, one call | `AfterTool`, one call |
   | `asked` | the registers, facets and stacks the model names | a settled call of the kit's own command | same | same | same |
   | `ending` | turn, or subagent; whether an end was already refused | `Stop`, `SubagentStop` | same | `Stop` | `AfterAgent` |

   The observer's own kinds (attention, person idle, close) stay as they are. A
   failed call is a settled call with that outcome, not another event. *Files
   touched* is a field of a settled call, computed by the adapter, not an event:
   a second event for the same fact would be a second thing to deliver on. A call
   also says what its tool is for (shell, read, write, delegate, or other),
   because what is delivered cannot name the tools of four hosts. An outcome the host does not tell is `unknown`, never `ok`. On Claude Code that
   is every call of a batch: a call has its arguments and its result as text,
   and one that failed or was refused differs only in what that text says.
   Nothing decided here needs more: a command that failed may still have written
   a file, and methods handed over for a call that was refused are early, not
   wrong.

   `asked` is the one event the model raises on purpose, for work that no file
   and no command reveals. No hook fires for it: the adapter recognises the
   kit's command among the settled calls, so the event has its reader, which the
   command itself cannot know (on Claude Code its environment names the session
   and not the subagent). What was named joins what is known of that reader's
   work, and a text the call's result holds whole counts as held.

3. **Four outputs, declared with their limits.** `start_context`;
   `step_context`, text the model reads before its next step; `refuse_call`,
   with a text; `refuse_end`, with a text. The promise of `step_context` is
   "before the next step" and not "with the result", because that is what every
   host can keep: Claude Code and Codex put it beside the result, agy hands it
   over at the `PreInvocation` that follows. An adapter declares, as data, which
   it can produce, and for each text the limit, its unit, what the limit is
   counted on and whether a receipt can be read (decision 6). `refuse_end` is
   asked at most once per turn, only of a reader that started, and the adapter
   holds each host's own guard against a loop. Changing a call's arguments,
   which Claude Code and agy allow, is not an output: what runs would no longer
   be what a person or a rule approved. The adapter declares too how many copies
   empty the queue at a start (decision 5), apart for a session and for a
   subagent, since what they need differs and the limit is the host's.

   The sessions page says what a session lacks, and of these it is the deliverer
   that knows, not whoever reports the session. So the five new names are a
   closed type of their own, `DeliveryCapability`, sent in a field of its own,
   `delivery`, beside the `capabilities` of ADR-0078. (`start_context` has its
   name there already, `context_injection`.)

   Two of the five read like an output turned round, `call_refusal` for
   `refuse_call` and `end_refusal` for `refuse_end`. They are two types on
   purpose: an output is what a deliverer does at an event, a capability is what
   a session has or lacks, and only the second reaches the hub and its page. One
   table in the package says which capability stands for which output, and
   nothing else pairs the names.

   | Name | Where the host's hooks run | A driven session without hooks |
   |---|---|---|
   | `step_context` | as the adapter declares | lacking: the protocol adds no text during a turn |
   | `call_refusal` | as the adapter declares | lacking: a permission is answered with one of the options offered, and no text |
   | `end_refusal` | as the adapter declares | lacking: a turn that ended is followed by another, not held open |
   | `subagent_events` | as the adapter declares | lacking: no reader but the session is known |
   | `delivery_receipt` | as the adapter declares, until decision 6 finds an output in use that has none | does not apply: the answer of decision 8 is its own receipt |
   | *who tells the hub, if the hooks report the session* | the opening, and a later report if the list changes | |
   | *who tells the hub, if a driver does* | the driver, with a report | the driver, an empty list |

   In a driven session the hooks tell the hub nothing (decision 9). The
   deliverer writes its list in the reader's ledger at each start, and the
   driver, which runs on the same machine for the same person, reads it there.

   Two things in the code at 983e654b rule out five more members of
   `HostCapability`. `_CAPABILITIES_OF` gives each reporter every name but a
   few, so a new one would apply to both. And an opening that names a capability
   the server does not know is refused with 422, so a newer CLI would register
   no session at all on an older server, and the deliverer's names would have
   taken the observer down. A *field* the server does not know is ignored. That
   settles unequal versions:

   - newer CLI, older server: the session opens as today, and the page says
     nothing about delivery;
   - older CLI, newer server: the field is absent, which means *not declared*
     and shows no gap, the difference `missing_capabilities` already makes;
   - a sixth name one day: of `delivery` the server keeps the names it knows and
     returns the others, which the CLI logs. It refuses no opening for them.

4. **What the session waits for, event by event.** On Claude Code:

   | Event | The session waits for | Over the network | Limit |
   |---|---|---|---|
   | start of the session, or its compaction | the opening, and beside it the texts owed (decision 5) | the opening: two calls, each with a timeout of 4 s | 10 s for the opening |
   | start or compaction of a subagent | the texts owed | nothing | the deliverer's (decision 7) |
   | `UserPromptSubmit`, `PreToolUse`, `PostToolBatch`, `SubagentStop` | the deliverer, then the observer's question (decision 5) | nothing | the deliverer's |
   | `Stop` | the same; in arm B of ADR-0119's experiment also what the server answers | that one call, with a timeout of 4 s | 15 s for `--boundary` |
   | `SessionEnd` | the closing; nothing is delivered | one call, with a timeout of 4 s | 5 s |

   Every other hook is asynchronous. The first and the last row are the
   observer's two exceptions. What the first costs: of the 660 openings recorded
   in the week above, the median took 2.0 s, 106 took more than 5 s, and 11 were
   stopped at 10 s and handed over nothing. (196 of the 660 were a subagent's
   compaction, which should open nothing.) How long a closing takes is in no
   transcript, so it is not known here. One that is lost is made good by the
   next reconcile of the machine, or by the idle sweep where the host lists no
   sessions (ADR-0078).

   `PreToolUse` is registered with a matcher that names the tools a call can be
   refused for or whose files must be looked at before they run, never on every
   tool. `PostToolUse` and `PostToolUseFailure` stop being registered for
   delivery: a batch is one process for 1.73 calls on average (92,499 calls in
   53,536 steps of the week above), it covers failures, and two deliveries never
   race for the same reader. With `PreToolUse` on the shell and the file tools
   that makes about 2.25 processes for a step (67,106 such calls), and at most
   two around one call, where the handbook's hooks run six for a shell call. A
   host without a batch event delivers per call.

   These are the hooks of a machine that delivers. Any other keeps the hooks it
   had, entry by entry, and not one process more. Whether a machine delivers is
   asked of its deliverer when hooks are installed and when the doctor checks
   them, never at an event: an entry says by its option that it delivers. So only
   a command the person runs writes the person's settings, and a method that
   begins to refuse a kind of tool waits for that command, with the doctor
   failing meanwhile. (The other two ways were a hook on every kind of tool from
   the start, a process waited for at each file read that no method refuses, and
   letting an activation rewrite the settings, which agy and Codex would not run
   before the person has reviewed the change.) An entry that delivers reports its
   event too and takes the place of the one that only did; the batch reports for
   the calls of its step, so `PostToolUse` has no entry there. `PostToolUseFailure`
   keeps its asynchronous one: it is the reset shadow's (ADR-0081).

5. **One process per event, and nothing slow after the text.** `mycelium-hook`
   stays the one entry point. It finds the deliverer by its presence, a module
   looked up by name and not through the metadata of the installed packages,
   whose import alone costs 35 ms; without one it observes as today. In one
   process it delivers, writes its text, and then asks the observer's question:
   is there anything to report, or for the reset shadow to record? The answer is
   in two small files, the session's state and the shadow's switches. Only when
   there is, a detached process with none of the hook's streams does it. Nothing
   else may come after the text, because a host that stops a process at its time
   limit drops what it had already printed. Measured: a complete answer, printed
   some 20 seconds before the limit, was in the host's own record of the stopped
   hook and never reached the model.

   Two savings are in this, and they were measured apart. Asking before loading
   is the larger: it takes the observer from 205 ms to 43, a lower bound (see
   the table's note). Sharing the process is worth 44 ms more, the cost of a
   second interpreter (40 rounds of 40), and it is what decides for one process.
   Merged as they are, one process saves 52 ms of processor time (37 of 40) and
   no waiting.

   A start is the exception. One string holds at most 10,000 characters and the
   median start of a subagent hands over 28,321 (86 starts, 24 and 25 December),
   so a start registers the command several times. The copies are not alike,
   because an opening that does not present the session's key makes the server
   mint another and void the last: three copies that open a new session would
   leave three keys in its context, one of them good, and three relays.

   - **One copy opens.** It does the work of the entry installed today: it
     opens the session, writes the key where the agent's shell finds it, starts
     the relay and the reconcile, and hands over the key and the text of
     ADR-0127. Its option is `--deliver` with no number, which adds one thing:
     it leaves an entry in the ledger, so that the next event knows if it was
     stopped. An entry with no such option never looks for the deliverer. It
     takes nothing from the queue, since that text alone may come near the
     limit. When `SessionStart` is a subagent's compaction it opens nothing and
     says nothing (decision 11).
   - **The others only empty the queue.** They carry an option of their own with
     a number, `--deliver 1`, `--deliver 2`. Each takes, under the ledger's
     lock, the next texts owed to the reader that fit. It opens nothing, reports
     nothing and calls nobody. The start of a subagent has only these. The
     number is there because equal entries would not do: Claude Code documents
     that a handler defined in more than one settings file runs once, and this
     CLI's installer tells its own entries apart by their option.
   - **A copy that is stopped loses nothing that was owed.** Its entry in the
     ledger is left open (decision 7), so what it took is owed again; and what
     does not fit in the copies goes with the next event. When it is the opening
     copy's entry that is found open, the next event's detached process puts the
     key and the text in the reader's queue whatever the state says, and opens
     the session first only if no state says it is open. The state alone would
     mislead: it is written as soon as the server has answered the opening, and
     the request for the text comes after that, before the key is written for
     the shell or printed. Today that key never reaches the agent. An opening
     that failed is made good the same way. One process opens it, however many
     find it unopened: in a run of the real Claude Code the processes of two
     events opened it 0.9 s apart, neither with a key, and the second opening
     voids the key the text of the first has just been given. The text then
     tells the agent to give the key to its shell itself: only the hook of a
     start can.

6. **Delivered means the reader's side shows it.** For each reader and each text
   there are three states. *Owed*: the reader should have it. *Sent*: a hook is
   about to print it, with its fingerprint (sha256) and the length of the
   reader's transcript at that moment, written before the printing. *Held*: the
   adapter has found the same text among the context records of that reader's
   own transcript, after the last compaction or among the messages it kept. Only
   the third is "delivered", in the record and in anything the kit reports.

   - The same record says which hooks the host stopped at their time limit, by
     event and command: the only trace of one stopped before it left its entry.
     The adapter tells them with the rest, in the order they stand in the file.
   - A reader's record may not exist yet when its start is handed over: Claude
     Code's began 1.2 s after the hook of a session's start had run, and 0.95 s
     after a subagent's. Such a record was read to its beginning, not to its end,
     or the texts of the start would never be found.
   - It is looked for from the model's next message on, not before. In a session
     made for this, 26 texts of 26 were in the transcript by the following step,
     and 3 of 10 were not yet there when the next hook of the *same* step ran.
   - A text sent and not found by then is owed again, and goes with the next
     event, if in that transcript a receipt for the *same output* has been
     found. After three attempts it is *undeliverable*, and decision 7 says who
     hears of it.
   - Each output is its own probe, because a host may record the text of a start
     and that of a step in different ways, and one found says nothing of the
     other. Until an output has had a receipt its texts stay *sent*; the first
     one found settles those before it. An output with none after three texts
     (a number chosen, not measured) has its receipts off for that session:
     `delivery_receipt` is withdrawn, and the doctor says so.
   - The transcript is read only when something is sent and unconfirmed, or a
     run was left open (decision 7), and only the bytes added since: 26 KB at
     the median step, 0.4 ms of processor time to read (p99 6 ms).
   - What is compared is the whole text, not a token put in it. A text over the
     limit is replaced by a preview of its first 2,000 characters, and a token
     at its head would be found there.
   - Only a context record counts, and for `asked` the result of that call. A
     model that prints the ledger, or quotes a text, has the same words
     elsewhere in its transcript.
   - A start with cause `compaction` or `clear` returns to *owed* the texts that
     reader held **and those only sent to it**, with their attempts at zero, and
     touches no other reader's. Nearly all of what was in the context is gone,
     confirmed or not (of 4,458 texts that hooks had added before 549
     compactions of the week, the host kept 322, among its last messages), and
     where no receipt can be read nothing is ever held: emptying only the held
     texts would leave such a reader without its methods from the first
     compaction on. The hub's start text is not among them, since each start
     composes a new one. A start with cause `resume` returns nothing: the host
     puts back what it had saved.
   - It is done once for each start, by the first copy to hold the ledger's
     lock, which writes the time beside it. A copy that finds it done less than
     30 seconds ago, the time limit of the hook, takes it for its own start's: a
     second return would send again what the first copy has just sent. The host
     launches the copies together (within 0.5 s in 541 starts) and waits for
     them all, so none can come later than that. Of 330 compactions that
     followed another of the same reader, 4 came within 30 seconds, all in
     contexts of under 53,000 tokens; one came after 35 seconds, and the others
     after 12 minutes or more.
   - Where the transcript can be read it makes good what that rule misses: a
     compaction too close to the last, or a start whose copies were all stopped.
     The compaction is recorded there, so at the next event a text whose record
     comes before it, and is not among the messages it kept, is owed again.
   - A refusal needs no receipt. The call that did not run is one.
   - **Where no receipt can be read, the state stays *sent*,** shown as "sent,
     unconfirmed" and never as delivered. It is not sent again into the same
     context, because nothing would ever stop it. This is the case of a host
     whose payload names no transcript, of a run that keeps none, and of a
     transcript whose form is not recognised.

7. **When the deliverer breaks, the session goes on, and the next run says it.**
   No host is asked to block on a failed hook, though Claude Code can
   (`onFailure: "block"`): a fault here would stop every session of the person
   at once. A process that is killed cannot log, so nobody waits for its word:

   - each run opens an entry in the reader's ledger and closes it. An entry open
     for longer than its hook's time limit is a broken run, seen by the next one,
     and what it took is owed again. Before that it may be a copy of the same
     start still at work;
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
   asks for its methods, naming the facets and stacks of its work: the event
   `asked`, raised through a tool of the hub instead of the kit's command. The
   server answers from the approved bundle with the evaluator the kit uses, the
   same code. The answer is whole each time and carries the bundle's digest. It
   is the receipt of itself. Who may ask, and for which bundle, is task
   b2b4f38b's to say. What such a session lacks is declared, not imitated: no
   event reveals a stack by itself and nothing is refused.

9. **In a driven session the driver reports and the host's hooks deliver.**
   ADR-0121 decision 7 stands: one reporter, the driver. Its closed list of
   events gains `call_asked` and `calls_settled`, which a driver over the Agent
   Client Protocol has from `tool_call` and `tool_call_update`, with their
   locations. Three it had already are events here under other names: "session
   known" is `started`, "turn begun" is `prompted` and "turn ended" is `ending`,
   one that nothing can refuse any more. The package holds that table for every
   driver. That protocol has no way to add text before the next step, nor a
   text to a refused permission, so a driver has none of the outputs of its own.
   (Some services take a message during a turn, `messages_in_turn`. That is the
   person's voice, and a method handed over through it would pass for theirs.)
   Where the driven program runs its own hooks, as Claude Code does in print
   mode, they deliver and report nothing, and the driver passes on what they can
   do (decision 3); where it does not, decision 8 holds. There is never a second
   deliverer: the ledger belongs to the reader, and whoever holds its lock is
   the one that sends.

10. **The contract is a package of its own, now.** `agent_harness_adapters`,
    distribution `agent-harness-adapters`, becomes a member of this repository's
    workspace, with the standard library as its only dependency. It holds the
    vocabulary with both closed types of capabilities, the four adapters and
    their discovery, the ledger, the files a command touched, and, as a module
    that imports none of these, the evaluator of a bundle. `cli` and `core`
    depend on it. The reason not to wait for a second consumer is that it is
    here: `HostCapability` is written twice today, in `core` and in `cli`, with
    a test that holds the copies equal, and decision 8 makes the server run the
    evaluator, which `core` cannot import from the CLI.

    One package and not two, though the server needs only the closed types and
    the evaluator. The package depends on nothing and those two modules import
    nothing else of it, so a second package would save the server a few files,
    and cost another distribution to build, to pin and to name in every image
    that runs Python.
    The evaluator takes tags and a bundle, not events, so the cut stays possible
    if someone ever needs it alone.

    Not everything in `agent_host.py` is the contract. The tmux panes, the git
    and machine names, and `HookState` with its files stay in the CLI, which is
    the observer's side. `parse_hook` is given a `HookState` today, and only
    agy's adapter reads it, for two facts, the last prompt's digest and the last
    attention sent: the package has a small type for those two. What is left of
    the tie to the CLI is `hook_entry` in `hosts/claude_code.py` and the
    ledger's directory, which become arguments. The move comes first and changes
    no behaviour; the new events come after it. When the engine delivers, the
    handbook's copy of the wire formats is deleted, not kept as a consumer.

    **The package is AGPL-3.0-or-later now, and passes to Apache-2.0 when
    someone outside needs it.** Angelo decided it on 25 December 2026, in the
    chat of the session that coordinates this work, and an agent recorded it the
    same day in comment 42c7941f on task b4009abd. It means that:

    - the package is a member of this workspace under this repository's licence,
      with the same attribution term under section 7(b) and the same commercial
      licence on offer as the rest;
    - it is not published on its own;
    - the question opens again when someone outside this project would use it.
      Passing to Apache-2.0 is then a new decision of his, and does not follow
      from this one by itself.

    It changes what the design of the delivery had decided on 22 December,
    Apache-2.0 from the start (note 6cb93d13, section 15), before it was known
    that this code was already under the AGPL. The facts it was taken on, with the
    counts behind them:

    - the code is AGPL-3.0-or-later in a public repository, and no user of it
      outside the project is known;
    - `git log` over `agent_host.py`, `session_hook.py`, `hook_entry.py` and
      `hosts/` names one author, Angelo Leto, on all 27 commits up to 983e654b,
      and `git blame` gives the same author every line. That is what git records
      and not proof of sole authorship: none of the 1,428 commits up to there
      carries a co-author trailer, so its absence on these says nothing. The
      contributor agreement (`CLA.md`, section 2) lets the maintainer license
      the contributions of others under other terms too;
    - the detection of touched files and part of the wire formats come from the
      handbook, whose repository is private and grants no licence at all, so
      moving them here makes them public under either licence. The same single
      author, on all 16 commits of the three files;
    - the package can pass from the AGPL to Apache-2.0 later, while a copy once
      published under Apache-2.0 stays so.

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

    The setting behind those 3,000 tokens (`startup_context_budget_tokens`) has
    a floor and no ceiling, and the test that holds it to Claude Code's limit
    reads its default only: a deployment that raises it gets a preview. It takes
    an upper bound, and the test reads that.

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
  each output is its own probe, and one that never had a receipt sends nothing
  twice.
- **One process per event.** It does not hold at a start, where the text is
  three times what one process can hand over (decision 5).
- **Two readers in one session.** The compaction of a subagent, above. In a
  session made for this, the `SessionStart` of a subagent's compaction named the
  subagent 3 times of 3, so the adapter can tell the two apart. Each compaction
  also ended with a `SubagentStop` of an agent that had never started and had no
  type: the compaction itself. Refusing that end would have held the compaction
  up, so an end is refused only to a reader that started.
- **A synchronous hook on every step.** It is about 2.25 processes for a step
  (decision 4) where the handbook's hooks run six for one shell call. The
  session waits for the deliverer alone: at most 74 ms of elapsed time in the
  fastest tenth of the runs above, 0.8 s at the median with a load of about 95
  on 8 cores. The same day the median of 4,360 shell calls took 9.6 s from the
  model's request to its result.
- **A host that gives no transcript.** Nothing was found that proves delivery
  there. The state *sent* says it.

The record written after that was reviewed on the same day by an agent that had
written none of it. With a script of its own it counted 3,364 stopped of 61,290
shell calls and 3,393 of 61,473 at two cuts, this record's figure between them,
and 52 of 55 again, 185 of 196 over the whole week. It overturned no decision,
and found four places where the text promised what the code at 983e654b
contradicts. Each was checked in the code before the text changed:

- **Alike copies at a start.** Each would have opened the session, and each
  opening without the key voids the last one's. Now one opens and the others
  empty the queue (decision 5). Checking it gave a second reason, the hosts'
  and the installer's treatment of equal entries.
- **"It never waits for the network."** False at the two ends of a session.
  Decision 1 keeps what is true, and decision 4 says it event by event.
- **Five more names in `HostCapability`.** They had no reporter, and would have
  kept every session of a newer CLI from opening on an older server. Tried at
  2.6.17 and at 983e654b, which is 2.6.18, on the input types and by the
  reviewer on the routes: an unknown name is refused, an unknown field is
  ignored, though the docstring of `session_sync.open_session` says it is
  refused. Hence a type and a field of their own (decision 3).
- **A compaction that emptied only what was held.** Where nothing can be held,
  nothing would have come back. It returns what was sent as well (decision 6).
  With several copies at a start, the second would then have sent again what the
  first had just sent, so it is done once for each start.

The same reviewer read the corrections, and found two more. A copy told a new
start from the last one by whether it had itself answered already. That fails
for a copy that was stopped at the start before, and the reviewer counted 896
start hooks of subagents stopped in the week, of 3,582. The time of the return
replaces it (decision 6). And the state could say that a session is open whose
key was never handed over (decision 5). For the first the reviewer proposed
`PreCompact`, which was measured and is among the alternatives rejected.

Of its smaller remarks, these changed the text: the count of processes for a
step; the drop of a text by the host, now called an inference; the observer's 43
ms, now a lower bound; the event `asked`; what of `agent_host.py` is not the
contract, and why one package; the upper bound of the start's budget; what a
missing co-author trailer proves.

One was taken for another reason than the one given: a probe for each output
instead of the start text for all. That the hub's start text is in none of agy's
transcripts on that machine says nothing of how agy records a start, because the
hub's hook is not installed there for agy. The start texts of another hook are
there, recorded as its step texts are (9 and 34 rows of one type in 37
transcripts). The probes are separate all the same, because no host promises
that it stays so.

## Consequences

- **ADR-0078** keeps its promise for observing. The sentence "only
  `SessionStart` and `SessionEnd` are synchronous" is replaced by decision 4,
  and the one entry point of its amendment of 2026-12-17 is kept and extended.
  With the hooks on every single call gone, a session that waited for a
  permission is seen working again when its batch ends, not when the first of
  its calls does.
- **The names of decision 3 need no order of release.** They need a migration (a
  nullable column with its own check, beside `ck_agent_sessions_capabilities`),
  the field on `sessions.open` and `sessions.report`, and words on the sessions
  page and in `mycelium sessions`. The CLI may ship before or after.
- **The package ships with the CLI, and is in the server's images.** The
  Homebrew formula installs the CLI from one source archive; the release has to
  build and pin the package beside it. The images that run Python copy each
  workspace member by name, so each gains the new one.
- **ADR-0119**: `--boundary` answers through `refuse_end`. It is the one hook
  within a session that waits for the server while the session waits for it, in
  one arm of its experiment, and it ends with the experiment. Until then the
  experiment's recorder keeps its own asynchronous hook on `PostToolUseFailure`,
  since a batch does not say which call failed.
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
- **Task 9f8c986d** corrects, apart from all this, a defect of the code as it
  is: `session_hook._start` opens the session again, and hands out its start
  text, when a subagent compacts. The payload names the subagent, and
  `parse_hook` already reads it. Decision 5's opening copy relies on it.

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
  is what runs today. A longer limit removes the kills and not the texts that
  have no record in the context although the host calls the hook a success.
- **The model acknowledges.** It costs tokens at every delivery, and a model
  that did not get a text cannot say so.
- **`PreCompact` as the moment to return a reader's texts.** It is one process,
  so no copies race, and it can be relied on: it ran before all of the 77
  compactions of the week where the reader is not in doubt. But Claude Code can
  write the summary in the background before the context fills up, and the hook
  runs then: a median of 262 seconds before the compaction, more than a minute
  in 47 of the 77, almost three hours in one, and 10 more times with no
  compaction of its own. What is returned at that moment is sent again into a
  context that still holds it and is nearly full. After the compaction the
  outcome would be right, since the host kept what hooks had added after
  `PreCompact` (15 texts of 15) and dropped what they had added before (490 of
  492). A clear has no such event, though on Claude Code it needs none: it
  starts a session with a new id, a reader that holds nothing (seen once). And
  on agy no event tells a compaction at all.
- **Opening the session in the background,** so that a start waits for nothing.
  The key could be made on the machine, and the start text queued when it comes.
  It would come after the first prompt, and a session that answers one question
  without a tool would never see it, while ADR-0127 is for what the model reads
  before that prompt. The server would also have to take a key it did not mint.
  Worth a record of its own if the wait of decision 4 is felt.
- **The five names in `HostCapability`, sent only to a server that knows them.**
  It takes a question before the opening, or an opening tried twice, at the one
  event where the session already waits for the network.
- **Handing a host without hooks everything at its start,** through the text of
  ADR-0127. The bundle built today holds 145,343 characters of methods, more
  than ten times that text, and most of them are about work the session will not
  do.
- **One entry of the vocabulary per host event.** The engine would then hold a
  table of hosts, which is what an adapter is for.
- **Growing the contract inside `mycelium_cli` and extracting it later.** See
  decision 10: the second consumer exists, and what is written before the move
  is moved.
- **Apache-2.0 for the package from the start.** Not taken now, and to be
  weighed again when the question opens (decision 10). For it: another program
  could import the library without taking on the AGPL, a closed one included,
  and an AGPL program may depend on an Apache-2.0 package, while the reverse
  would bring the AGPL with it. Against it: nobody outside is known to want it;
  the package would lose the attribution of section 7(b) and what the commercial
  licence is offered for; and it cannot be taken back from the copies already
  published, while waiting closes nothing.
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
  December 2026. Codex may name no transcript in the payload. Gemini CLI keeps a
  text added at `BeforeAgent` for that turn only, so its adapter must say how
  long a text lasts before "held" can mean anything there. agy was measured on
  23 December on two conversations (1.6.3): its full transcript keeps an added
  text whole, one of 10,182 characters included.
- **A compaction on agy.** No event that tells one is known, so a text held or
  sent before it stays so, and does not come back by itself.
- **Hooks that are installed and do not run.** agy and Codex run a hook only
  after the person has reviewed it. The adapter says that its host asks for it,
  and the doctor tells "installed, not reviewed" from "installed".
- **Tools that pass no hook**: Codex's hosted tools, agy with `--remote-agent`.
- **The version of Claude Code from which `PostToolBatch` exists** was not
  established. An adapter that finds an older one delivers at `PostToolUse`.
