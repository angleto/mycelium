# ADR-0099: An entity opens as a window over the page, the windows arrange themselves, and both have an address

Status: Accepted (2026-12-13; proposed 2026-12-06, rewritten 2026-12-13; project mycelium, branch 2.6).
Revises: [ADR-0038](0038-uuid-prefix-resolver.md) where it names `/tasks/{uuid}`
and `/notes/{uuid}` as the canonical page of an entity: those addresses stay
valid, and what they open is the window described here.
Relates to: [ADR-0096](0096-a-reference-is-written-with-an-at-sign.md) (the
reference chip, whose click in the editor edits it).

## Context

Until 2.5 a task or a note had three ways to open: its page, a dialog over a
list with no address, and a preview popover in the editor. Three ways meant
three behaviours for Back, for a reload and for a shared link, chosen by where
the click happened rather than by what the person wanted. The first version of
this record (2026-12-06) replaced them with one: a dialog over the page, 96vw by
94vh, stacked in the address, only the top one visible.

That version answered "one way to open" and left two needs unanswered:

- **Seeing more than one thing at once.** The person works on several things in
  parallel: a note and the task derived from it, an agent session and the task
  it is working on, a graph and the card selected in it. With one visible
  dialog, opening the second hides the first. Two pages (the garden, its mind
  map) asked for a side detail panel, which "every opening is a dialog" ruled
  out.
- **Views that are not a task or a note.** An agent session, a task's history,
  the indicators: the person asked to keep them open beside the work.

It also declared the dialog modal without making the page under it inert or
keeping keyboard focus inside it, and the other hand-written modals of the
interface share that defect: a keyboard user could Tab out of a dialog onto a
page that assistive technology was told was hidden.

What the person needed from a windowed desktop was measured on an earlier site
of theirs built on a window manager: the behaviours in use were seeing several
windows at once and closing them all with one gesture. Free placement existed,
but every window opened at the same corner and was used maximized, and
positions were never remembered.

## Decision

1. **One way, as windows.** Every opening of a task, a note or a monitor view
   is a window over the page the person is on. There is no task page and no
   note page; `TaskDetailRoute` and `NoteDetailRoute` exist only inside a
   window.
2. **What can be a window.** A closed catalogue of kinds, each with parameters
   validated by kind: `task:{uuid}`, `note:{uuid}`, `session:{uuid}`,
   `sessions`, and further monitor kinds added to the catalogue by a decision.
   A view that keeps its own state in the address (the task list, the note
   list) is a page, never a window: two instances on one screen would contend
   for the address. A component hosted in a window takes its identity by prop
   and keeps no fixed DOM id, since a kind may be open twice.
3. **Two arrangements, chosen by the person, laid out by the interface.** No
   free placement.
   - **Stacked**: one window visible, modal. The default, and the only one
     below the width at which the navigation becomes a drawer.
   - **Side by side**: the page becomes the first column and the windows share
     the remaining width, up to three visible columns; older windows collapse
     to their tab in the window bar. Not modal.
4. **Windows and arrangement have an address.** The windows are written in the
   query string of the page under them, in order:
   `?open=note:{a}&open=task:{b}`; the arrangement as `layout=side`. Without
   `layout` the arrangement is stacked, so every address written before this
   rewrite keeps its meaning. On a screen too narrow for side by side,
   `layout=side` is read as stacked and left in the address. `layout` is
   removed with the last window. The page's own parameters are kept. A bare
   `?open={uuid}` reads as a note.
5. **History moves windows, not the arrangement.** Opening a window pushes a
   history entry. Back closes the window opened last: going back in this
   session, or replacing the address without it when it arrived with the
   address. The arrangement is state of the tab: changing it replaces the
   current entry and keeps that entry's history state, and an entry reached by
   Back is shown in the current arrangement. Closing a window that is not the
   last one (from its tab, side by side) removes its `open` entry by
   replacement.
6. **The current window is the one with focus.** Escape closes the current
   window when focus is inside one; with focus on the page, Escape does nothing
   to the windows. Stacked, the current window is the top one. A control inside
   a window that handles Escape first marks it handled and the window leaves it
   alone.
7. **Close all.** One command closes every window and leaves the page.
8. **The window bar and the commands.** With at least one window open, a bar
   under the header shows one tab per window, the arrangement switch and
   close-all; with none it is absent. The same commands are in the command
   palette and on keys that collide neither with the terminal multiplexer nor
   with text input.
9. **A side detail panel is the side-by-side arrangement.** A page that shows
   the detail of a selected item (a card, a node) opens it as a window side by
   side, with the page as the first column; the person can switch back to
   stacked. No page builds its own panel.
10. **Accessibility.** The window layer makes the rest of the interface inert
    while a stacked window is open, and keeps focus inside it; the command
    palette, menus and annotation popovers live outside the inert tree, so they
    work over a window. The platform's modal dialog is not used, because it
    would make those inert too and closes itself on Escape outside the address.
    A window stays the same element when the arrangement changes, and focus
    stays on the current window. Stacked windows are `dialog` with
    `aria-modal`; side by side windows are named `region`s whose reading and
    Tab order is the column order. The browser suite selects windows, tabs and
    commands by role and name. Every modal of the interface follows the same
    rule, not only the windows.
11. **The old addresses still work.** `/tasks/{uuid}`, `/notes/{uuid}` and the
    prefix forms of ADR-0038 redirect to the list with the window open.
12. **Links are intercepted once.** A click on an in-app anchor whose path is a
    window kind opens the window instead of navigating. A click with a
    modifier key, or a middle click, is left to the browser, which opens the
    old address in a new tab and gets rule 11.
13. **Leaving from inside.** A gesture that ends on another entity (derive a
    task from a note, a new work note, convert) puts that entity in the current
    window's place; one that ends on nothing (archive, delete) closes it.
14. **In the editor a click on a chip edits it.** The chip's bar carries the
    actions: the eye opens the window of rule 1, pin, copy.

## Consequences

- Back, reload and a shared address give the same windows wherever they were
  opened from; the arrangement travels with a reload and a shared link, and on
  a narrow screen it falls back to stacked.
- The home that brings forward what waits for the person is a page, and opening
  one of its rows side by side keeps it visible while the row is worked.
- Per-view preferences in local storage are shared by every window of a kind.
- A create that hands its result to the window passes it in memory, keyed by id
  and taken once.
- Tests that asserted a page URL assert the `open` and `layout` parameters;
  tests that selected the dialog by class select it by role.
- Opening a window, changing the arrangement and the number of windows open are
  recorded by the page-visit telemetry (kind and arrangement, no content), so
  whether side by side is used is measured rather than remembered. If it is not
  used after four weeks it is retired and stacked remains. If several windows
  beyond the visible columns are routinely open, an overview that shows them
  all is added. If the person asks to move, resize or keep a window small,
  user-arranged layouts are reconsidered with that measurement.

## Rejected

- **Keep the page and the dialog, and pick by context.** The state the first
  version replaced.
- **A window with no address.** Back would leave the page under it, and an open
  window could not be reloaded or shared.
- **Free placement (drag and resize anywhere, overlap, remembered positions).**
  The behaviours measured in use did not need it; it moves arrangement work
  onto the person; pixel positions do not survive in an address across screen
  sizes; and dragging needs a keyboard alternative that makes it the costliest
  part to make accessible. What it alone allows, a small window kept in a
  corner, is what the measurement above is there to detect.
- **User-arranged docking (tabs and splits dragged into a layout tree).** It
  answers the same need with more freedom and a layout model to persist. It is
  the next step if the measurement asks for it, not the first one.
- **The arrangement as history.** Back would undo a change of arrangement
  before closing a window, and an entry would carry an arrangement the person
  has since left.
- **Every page as a window.** List pages keep their filters in the address, and
  two of them on one screen would contend for it.
- **A window-management library.** None of those surveyed lays windows out
  automatically, which is layout over the windows' rectangles and would be
  written in any case; the platform's `inert`, popovers and view transitions
  cover the rest.
