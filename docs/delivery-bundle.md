# The delivery bundle, schema 4

A person's working methods reach their agents as a delivery bundle: the units, the sentences around
them, and when each is said. This page is what an evaluator of schema 4 has to do with one, step by
step. `agent_harness_adapters.evaluator` is this page as code, and its test reads the example
([ADR-0134](adr/0134-delivering-is-not-observing.md), decision 10).

The example is in `core/tests/invented_methods/out`. A baker with a garden wrote its sayings, and none
of them is real: they were invented so that a program which hands out somebody's working methods can
be built and tested in the open. The builder that packs true releases packed this one.

| File | What it is |
|---|---|
| `bundle.json` | the sayings ("units"), the fixed sentences ("texts"), and when each is said |
| `cases.jsonl` | one case a line: what happens to a reader, and what must be answered |

## Running the cases

Write an evaluator from this page, for the bundle and the cases of one schema: both are of schema 4
here. Read nothing of another schema. For each line of `cases.jsonl` start a new reader, feed it the
`steps` in turn and compare the answer of each. A step carries what an evaluator is given:

| Key | Meaning | When missing |
|---|---|---|
| `event` | one name out of `events` | never |
| `add` | tags arriving now, a list | never |
| `facts` | names that are true now, a list; here and in `add`, a name given twice counts once | none is |
| `given` | strings that come with the event, by name | there are none |
| `room` | the largest measure one string may have; here a measure counts code points | no bound, and `strings` says nothing |
| `strings` | how many strings may carry units at this event | 1 |
| `holds` | a list of `id`, `name`, `wording` that the case writes among the units the reader holds, before step 1 and even if the step is then refused. A unit held already takes the new name and wording | nothing is |

and what it must answer: `refused` with the value true, or `said`, the strings from the first handed
over to the last. Each has its `output`, its length `chars` in code points, the `sha256` of its
UTF-8 bytes in hexadecimal, and here also the string itself as `text`, which the cases of a true
release leave out. An empty `said` means that the reader is told nothing. Strings reach their reader
in every case, so what one step said is held when the next begins. `kind` only sorts the cases, and
`about`, where there is one, says in words what a case is after.

A case with `every`, a list of tags, stands for many readers and has a single answer, `sha256`, for
all of them. Count from 0 up to, and without, 2 to the power of the length of the list. For each
number start a new reader, and give it the one step of the case with some tags of `every` put into
`add` as well: the tag at position i, counting from 0, when bit i of the number is set, bit 0 being
the lowest. Write down the `sha256` of the one string it is told, or nothing if it is told nothing,
and a line feed. The answer, beside `every`, is the digest of what you wrote. None of these readers
is refused, and none is told two strings.

One sentence of this page is shown by no case: that a unit said again, because its wording has
changed, keeps its place among those held. Inside one bundle a unit that was said stays selected
until a restart empties the record, so nobody ever sees that place. It is seen when a later release
drops the unit while its reader is still at work, and `gone` names it. To try it, give one record
three bundles in turn: as it is, with a unit changed, and without that unit and another one.

## Words

A **reader** is one context of a model: a session, or one agent working inside it. Two readers never
share a record. A **tag** says something of the work. Its kind is register, facet or stack. A tag, a
unit and a text are known by an `id` that is compared and never cut into pieces; what is spoken
stands beside it. A **fact** is a name that is true or not at one step.

A **condition** is a list of alternatives, each a list of tags or facts. It holds when all the names
of at least one alternative are true, a tag being true while the reader carries it. So `[[]]` always
holds and `[]` never does. Nothing negates.

## What the bundle holds

| Key | Content |
|---|---|
| `schema` | 4 |
| `events` | each event with the `outputs` it can use. The names are those of the host contract |
| `restarts` | for each cause of the event `started`, `anew` or `keep` (step 2) |
| `facts` | `event`: names the host tells; `given`: names some script of the release finds true, with their meaning; `worked_out`: names the evaluator decides (last table) |
| `given` | every string an event may bring, with its meaning |
| `tags` | in the order names are always listed: `id`, `kind`, `name`, `label`, and `needs_one_of`, registers of which the reader must carry at least one; an empty list asks nothing |
| `facets` | what each facet means, once for each register that admits it: `tag`, `register`, `name`, `register_name`, `means` |
| `groups` | in the order they are written: `id` (a tag), `name`, `family`, `heads` (ids of three texts: `first`, `more`, `again`), `separator`, `units` |
| `units` of a group | in the order they are written: `id`, `name`, `text`, `wording` (equal for two texts that say the same), `when` (a condition over tags), `on` (events) |
| `texts` | `id`, `text`, `variables`: for each name in braces, and for no other, a sequence; the text has no brace besides. `on` lists the events where it can be heard; it is there to be read by people, and changes no answer |
| `messages` | in order: `id`, `on` (events), `output`, `alone`, `if` (a condition), `say` and `next` (sequences; `next` is empty when there is none). A place for units stands once in a `say` or not at all, never under an `if`, and a `next` always has one |
| `joins` | what stands between two things: `head` (a head and its units), `groups`, `messages`, and `end`, put after a string whose last words are units |

## One step

A reader's record has four things, all empty at first: the tags it **carries**; those among them
that stood in the `add` of any `started` step, even one the reader carried already; the units it
**holds**, each with name and wording, in the order they came to be held, where one that is held
again keeps its place; and the units it is **owed**, an ordered list. A held unit may be one the
bundle does not have: it is in no group.

1. **Refuse** the step, and change nothing at all, when its event, a tag, a fact or a given string
   is not in the bundle; when a fact is one the evaluator decides; when a `started` step does not
   name exactly one cause (a key of `restarts`), or another step names one; when a tag in `add`
   needs a register and the reader, with the tags that steps 2 and 3 would leave it, carries none of
   those in its `needs_one_of`. So a facet and the register it needs may arrive in one step.
2. **Restart.** On `started`, if `restarts` says `anew` for the cause, the reader holds nothing, is
   owed nothing, and of its tags keeps those that a `started` step had in `add`. `keep` alters
   nothing.
3. **Carry** the tags in `add`.
4. **Owe.** A unit is selected while its `when` holds. One that is owed leaves the list if it is no
   longer selected. It leaves as well if the reader holds it with its present `wording`: a string
   believed lost did arrive, which a case tells through `holds`. Then, group by group, each selected
   unit joins the end of the list if it is not on it, if its `on` names this event, and if the
   reader does not hold it with this same `wording`. So `on` rules only when a unit starts to be
   due. Any later event with a place for units takes it along, named there or not.
5. **Choose the messages**: those with this event in `on` whose `if` holds, in order. When one of
   them has the output `refuse_call` or `refuse_end`, the first such is the only one said; units
   wait if it has no place for them. The units go with the first message chosen that has a place for
   them, and any later one with a place is left unsaid, also when nothing is owed.
6. **Compose.** A message that is `alone` is a string by itself, and never has a place for units.
   The others, which always share one output, are joined by `joins.messages` into one string, handed
   over where the first of them stands. Divide it as below. A message that comes out empty is left
   out, and so is an empty string.
7. **Record.** Units said are held, in the order they were written and in their present wording, and
   owed no more. A held unit that is not selected is forgotten at the end of a step in which an
   `each` over the list `gone` was said.

## Dividing a message

The string with units may be longer than `room`. A unit is never cut, and no text is either: a
string that has no place for units is handed over whole, however long.

- Take units from the front of the list of what is owed: the largest number, and never fewer than
  one, with which the string measures at most `room`, all of it, `joins.end` too. Whoever talks to
  the host deals with a single unit that is too long by itself.
- The units taken are written in the bundle's order, each group under its head, whatever order they
  were owed in.
- If some are left, and the message has a `next`, and fewer than `strings` strings were made,
  another string follows, composed of `next` alone. What is still left stays owed, in its order.
- While measuring, `part` and `parts` both count as `strings`. Afterwards each string is written
  with its own number and with how many there turned out to be.
- Where there is no `room` everything goes in one string.
- A string that is `alone` is no part of the division: it counts neither among `strings` nor in
  `part` and `parts`.

Within one step, units of an earlier string are held, and owed no more, for the strings after it.

**Heads.** Each group with a unit in the string opens with one of its heads; `joins.head` follows,
and then its units, joined by `separator`. To choose the head and to fill in its numbers, look at
the record as it is just before this string, and at all the units of the group that are owed then,
those that wait for a later string included. The head is

- `again`, if the reader holds one of those units. It holds it in another wording, or the unit would
  not be owed;
- otherwise `more`, if any unit of any group of the same `family` is held, even one no longer
  selected;
- otherwise `first`.

## Sequences

A sequence is a list of nodes, said one after another. A node has exactly one of these:

| Node | Says |
|---|---|
| `text` | the text with this id, each name in braces replaced by its sequence. What is put there is not searched for braces again |
| `given` | the string of this name that came with the event. Bringing it is up to the caller: no case leaves one out |
| `units` | the groups with their units, joined by `joins.groups`. Only in `say` and `next` |
| `number` | `part` or `parts` |
| `own` | a property of the thing being spoken of: the element an `each` has reached, or the group of a head |
| `each` | the elements of a list, one after another with `join` between them: for each the `text` or the `own` named beside it. One that comes out empty keeps its `join` |

and may have `if` (skipped unless the condition holds), `gap` (written before it only if something
was said earlier in the same sequence), `before` and `after` (always written around it), and, for
`each`, `none` (said when the list is empty). All of these but `if` are strings to be written as
they are. A node that comes out empty is as good as absent: it brings no `gap`, no `before` and no
`after`.

| List for `each` | Elements, in order | Properties |
|---|---|---|
| `registers`, `facets`, `stacks` | the tags of that kind the reader carries, as `tags` orders them | `name`, `label` |
| `all_stacks` | every stack there is | `name`, `label` |
| `brought` | tags of this step's `add`, other than registers, that the reader lacked after step 2, as `tags` orders them | `name`, `label` |
| `vocabulary` | the entries of `facets` whose register is carried | `name`, `register_name`, `means` |
| `replaced` | units of this string of which another wording is held, in the bundle's order | `name`, the present one |
| `gone` | units held and not selected now, whether or not they ever were, in the order they came to be held; the same all through a step | `name`, the one in the record |

The group of a head has `name`, `selected` (its units that are selected), `total` (all its units)
and `owed` (its units on the list).

## Facts an evaluator works out

| Fact | True when |
|---|---|
| `units` | the string has a unit. In the `if` of a message: something is owed |
| `brought` | the list `brought` has an element |
| `gone` | the list `gone` has an element |
| `more` | the string has a place for units, it is the last of its division, and something is still owed after it |
| `replaced` | the list `replaced` has an element |
| `gained` | all of this is so: the event is not `started`; at this step a unit joined the list that was held in no wording, whether it goes out now or waits; `brought` is false; `replaced` is false |
| `steady` | none of `replaced`, `gained` and `gone` |
| `waited` | all of this is so: the event is not `started`; `units` and `steady` are true; `brought` is false |

The `if` of a message uses only the first three of these.

## Left to others

The room in a string, the number of strings an event can carry and the unit they are measured in
belong to the adapter of each host. Whether a string arrived belongs to the engine's ledger: one
that was lost puts its units back at the front of what is owed. Which tags a file reveals, and when
a given fact is true, are decided before the evaluator is asked.

## Generic public packager (`mycelium methods pack`)

Anyone without a private handbook repository can compile plain Markdown notes with YAML
frontmatter into a valid schema-4 `bundle.json`, `cases.jsonl`, `routing.json`, `release.json`,
and uploadable `.tar.gz` archive:

```yaml
---
id: sql-index-fk
name: Indexed migrations
register: studio
facet: sql
on: [started, calls_settled]
glob: ["**/*.sql"]
---
Add an explicit index for every new foreign-key column.
```

Run:

```bash
mycelium methods pack ./rules --lock lock.json --version 1.0.0 --commit <40-hex-sha> --out release.tar.gz
```

The packager accepts only the closed set of event names (`started`, `prompted`, `call_asked`,
`calls_settled`, `asked`, `ending`), rejects symlinks, traversal segments, and reserved public kit
bootstrap paths, and validates the compiled `bundle.json` with `agent_harness_adapters.evaluator`.
