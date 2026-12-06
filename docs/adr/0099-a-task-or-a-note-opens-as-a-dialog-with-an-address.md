# ADR-0099: A task or a note opens as a dialog over the page, with an address

Status: Proposed (2026-12-06; project mycelium, branch 2.6).
Revises: [ADR-0038](0038-uuid-prefix-resolver.md) where it names `/tasks/{uuid}`
and `/notes/{uuid}` as the canonical page of an entity: those addresses stay
valid, and what they open is now the dialog described here.
Relates to: [ADR-0096](0096-a-reference-is-written-with-an-at-sign.md) (the
reference chip, whose click in the editor now edits it).

## Context

Until 2.5 a task or a note had two ways to open. A link, a chip, the command
palette, a create or a convert navigated to its page, `/tasks/{uuid}`. A row of
a list (recent tasks, the board, the notes list) opened the same screen in a
dialog over the list, with no address of its own. In the editor a chip opened
a third thing: a preview popover with the first paragraph.

Three ways to open one entity meant three behaviours for Back, for a reload and
for a link shared from the address bar, and the choice between them was made
by where the click happened rather than by what the person wanted. The page
also threw away the place the person was working in: following a reference
from a note left the note.

## Decision

1. **One way.** Every opening of a task or a note is a dialog over the page the
   person is on, filling most of the window (96vw by 94vh). There is no task
   page and no note page; the screens `TaskDetailRoute` and `NoteDetailRoute`
   exist only inside the dialog.
2. **The dialog has an address.** It is written in the query string of the page
   under it: `?open=task:{uuid}`. Several are a stack, in order:
   `?open=note:{a}&open=task:{b}` is a task opened from a note. The page's own
   parameters are kept. A bare `?open={uuid}` (the older notes deep link) reads
   as a note.
3. **Back closes the top dialog.** Opening pushes a history entry; closing one
   that was opened in this session goes back, and closing one that arrived with
   the address (a reload, a shared link) replaces the address without it.
   Escape and the close button do the same, and Escape closes only the dialog
   on top. A control inside the dialog that handles Escape first (a popover, a
   menu, the palette) marks it handled, and the dialog leaves it alone.
4. **The old addresses still work.** `/tasks/{uuid}`, `/notes/{uuid}` and the
   prefix forms of ADR-0038 redirect to the list with the dialog open, so a
   bookmark, a link in an email or a link in another tool lands on the same
   thing as a click in the app.
5. **Links are intercepted once.** A click on an in-app anchor whose path is a
   task or a note, anywhere in the shell, opens the dialog instead of
   navigating. A click with a modifier key, or a middle click, is left to the
   browser, which opens the old address in a new tab and gets rule 4.
6. **Leaving from inside.** A gesture that ends on another entity (derive a
   task from a note, a new work note, convert) puts that entity in the top
   dialog's place; one that ends on nothing (archive, delete) closes it.
7. **In the editor a click on a chip edits it.** The chip's bar carries the
   actions: the eye opens the dialog of rule 1, pin, copy. There is no preview
   popover.

## Consequences

- Back, reload and a shared address behave the same wherever the entity was
  opened from.
- The "back to the list" link and the per-tab memory of the last list search
  are gone: the list is under the dialog, with its filters in its own address.
- A create that hands its result to the screen (the task returned by
  `POST /tasks`, so the dialog does not race the commit with a GET) passes it
  in memory, keyed by id and taken once, since history state no longer belongs
  to the entity.
- Tests that asserted a page URL assert the `open` parameter instead.

## Rejected

- **Keep the page and the dialog, and pick by context.** That is the state
  this replaces.
- **A dialog with no address.** Back would leave the page under it, and an
  open entity could not be reloaded or shared.
