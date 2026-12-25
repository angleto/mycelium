# ADR-0098: In the rendered view a table is a grid written in place

Status: Proposed (2026-12-05; task 93e55255, project mycelium). Amended
2026-12-06 (decision 2 and the limits): a row is a CSS grid on one column
template per table, after the layout first written here was measured to break
on long cells.
Revises: [ADR-0055](0055-two-views-of-one-document.md), for tables only: the
rendered view no longer replaces a table with a widget that gives its source
back on a click. The two views of one document, the byte-exactness guarantee
and the per-construct reveal rule stand as written there.
Relates to: `docs/markdown-syntax.md` (the user-facing statement),
`web/test/markdown-corpus/` (the fixtures the guarantee is measured against),
ADR-0096 (references, whose chip is drawn in a cell as in a paragraph).

## Context

Under ADR-0055 a GFM table in the rendered view was a block widget: a real
`<table>`, drawn by the read view's own parser in a React root. To change one
cell you clicked the table, the whole table turned into its pipes and its
delimiter row, you found the cell in the source, typed, and clicked away. A
note with a table of a dozen rows is a wall of `|` and `:--` for the length of
the edit, which is the opposite of what the rendered view is for, and it is the
view notes are written in most.

The editor people compare it with is Obsidian's, whose table editor is a grid.
It reformats the whole table on every edit, re-padding every row to the widest
cell, and in doing so has deleted the text of rows nobody was editing. A grid
that rewrites bytes nobody typed is the defect ADR-0055 exists to rule out, so
"behave like Obsidian" is a requirement on what one sees and does, not on how
the table is stored.

## Decision

1. **The table's lines stay in the editor.** Nothing replaces them. A cell is
   the stretch of source between two unescaped pipes, so the caret, the
   selection, IME composition, undo, the annotation layer, the chips and the
   inline preview (emphasis, links, `$…$`, `@` references) work in a cell
   exactly as in a paragraph, because to them a cell is a paragraph's worth of
   source. No nested editor, no second document, no serializer.

2. **The grid is decorations.** The whitespace outside the outer pipes and
   the delimiter row (with the line break before it) are folded away, and the
   header row is a header. Each row is laid out as a CSS grid on one column
   template computed for the whole table and written identically on every
   row: a 1px track per pipe, drawn as the column rule, between tracks for the
   cells. A cell's track is a share of the row (`minmax(0, Nfr)`, N its
   column's widest cell in characters, capped at 40), so a long cell wraps
   inside its column and the columns line up whatever the cells hold; the row
   is no wider than the sum of its shares, so a short table keeps its natural
   width. Each cell and each rule is placed in its track by number, and cells
   are aligned as the delimiter row says. An escaped `\|` in
   a cell reads as `|` and shows its backslash when the caret is at it, by the
   reveal rule of ADR-0055. The cell's mark has the lowest decoration
   precedence, so a widget of another layer (a typeset formula) is drawn inside
   the cell rather than splitting it.

3. **A keystroke changes one cell and nothing else.** A transaction filter
   reads every user change that touches a table:
   - a change that would delete a pipe, a line break between rows, the
     delimiter row, the whitespace outside the outer pipes, or the line break
     joining the table to the line before or after it is dropped whole;
   - a line break typed or pasted into a cell becomes a space, and an unescaped
     `|` becomes `\|`, the only way a cell can hold one (a `|` typed right
     after a backslash is left as the escape its author wrote);
   - what is typed before a row's leading pipe or after its trailing one goes
     into the row's first or last cell.

   The filter guards a table only while it is drawn as a grid (decision 7).
   Undo and redo pass untouched (they restore bytes that were there), and so
   does a change with no user event, which is a programmatic one such as an
   external update of the body.

4. **Structure changes only through the table commands**: add a row, add a
   column, delete the table, re-align. They carry an annotation the filter lets
   through whole. Re-aligning is the only thing that re-pads columns, and only
   when it is pressed.

5. **Moving in the grid.** Tab and Shift-Tab go across cells (unchanged).
   Up and Down go to the same column of the row above or below, and past the
   header or the last row leave the table (onto a new paragraph when the
   table ends the note). Enter goes to the cell below, and in the last row
   adds a row and goes into it.

6. **A link in a cell opens on a press**, in a new tab, as in the read view;
   its source is reachable from the keyboard, which puts the caret in it and
   brings the markup back.

7. **A selection that reaches past one cell shows the table's source**, pipes
   and delimiter row included, and the guard does not apply to it. That is the
   reveal rule of ADR-0055 applied to the table as a construct: a caret, or a
   selection inside one cell, touches the cell; a selection across cells, or
   from a cell to outside the table, touches the table. What is selected is
   then what is on screen, so deleting it or typing over it does what it looks
   like, and a select-all shows the whole document as source, as it always has.

8. **The source view has no grid and no guard.** There a table is text and
   every byte of it is editable, which is the escape hatch for anything the
   grid refuses.

## Consequences

The corpus test mounts the editor in the rendered view with the grid
installed, so byte-exactness over every fixture, including the padded and
aligned tables and the escaped pipe, is asserted against it. The guard's
rejections and rewrites are asserted by `tableGrid.test.ts`, and each of its
two rules was removed once to check that the tests fail without it.

The table widget, its React root and the read view's components it carried
are gone from the editor. A cell is drawn by the editor's own inline layers
rather than by the read view's parser, so the two agree on a cell by the same
shared corpus they already agree on for a paragraph (ADR-0096), not by
construction.

Limits, stated where people will find them (`docs/markdown-syntax.md`):

- dragging a selection out of a cell turns the table into its source while
  the drag goes on, and the lines move (the delimiter row comes back); it is
  the same reveal every other construct does, on a bigger construct;
- a table wider than the editor does not scroll sideways: its columns share
  the width and its cells wrap inside them;
- a table inside a blockquote or a list item is not a grid and stays source,
  as before. Tab and the table buttons work on it.

## Amendment (2026-12-06): why a row is a grid

The first layout drew each cell as an inline block at least as wide as the
widest cell of its column, and let a row wrap when it was wider than the
editor. Measured in the browser on a note whose tables have cells of up to 566
characters (four columns, a dialog 1440px wide, an editor about 970px wide):
the columns of 40 characters summed past the line, the row wrapped between
cells, and every cell of every row sat on a line of its own at the same x, at
24px intervals. There were no columns left to read, and nothing visible
changed on a click. The row could only line up when the whole table fitted on
one line, which is the case long cells never are.

A row is one CodeMirror line, so the rows cannot size their columns together
as a `<table>` does. The amended decision gives every row the same template,
computed from the source, which aligns the columns by construction. The pipes
take tracks of their own rather than leaving the flow, because CodeMirror maps
a click to a position by scanning the line's children by their rectangles in
document order: with the pipes taken out of the flow, a click on the middle of
the third column landed in the fourth. With pipes in their tracks, 20 clicks
on the centres of the 20 cells on screen each landed in the cell clicked.

Up and Down in a cell that wraps go through its lines first and leave it from
its first or last line, as in a paragraph.

Rejected while amending: sizing the tracks from the cells' rendered widths.
It needs a measure pass after every layout and a second write of every row,
and the rows would disagree for a frame on every keystroke; a share computed
from the source is the same on every row before anything is drawn.

## Amendment (2026-12-25): one reading of a table

What the grid took for a table was not what the read view draws. A regular
expression per line found the tables and three functions cut their rows, and
where they disagreed with the reader the text changed (task cb9d19ad): a `|`
typed in the heading `costs a | b` was saved as `\|`, Tab stopped on the spaces
after the last pipe and refused what was typed there, and re-aligning
`| a \\| b |` wrote its two cells back as one.

The tables and their cells now come from the editor's syntax tree
(`tables.ts`), for the grid, the guard, Tab and the table commands alike, and
the editor's parser reads a table by the read view's rule (`gfmTable.ts`)
rather than by its library's, which took the whole table for a heading when a
`---` followed it and for a paragraph when spaces followed the delimiter row.
`tables.agreement.test.ts` holds the two readings together over the shared
corpus and over the cases that separated them.

The guard asks the parser too. An edit that touches no pipe can still move a
cell's edge: a backslash typed at the end of a cell escapes the pipe that
closes it, and the first or last cell of a row written without its outer pipes
takes its separator with it once it is empty. The row as it would be saved is
parsed under its header, and when its other cells are not the ones they were
the cell gets the space or the outer pipe that keeps it apart, or the edit is
refused. The same test makes six kinds of edit at every offset of every cell of
the corpus and reads each result with the read view's parser.

## Alternatives rejected

**A widget with an editable cell inside it** (a nested CodeMirror or an input
per cell). Every consumer of the selection would need to learn a second editor:
annotations, chips, the toolbar, the browser suite's page object, undo across
the boundary. That is the cost ADR-0055 refused for the contentEditable
projection, paid per cell.

**A rendered `<table>` that writes back on blur**, as Obsidian does. Writing
back is serializing, and a serializer re-pads, re-escapes and re-aligns: the
corruption this editor was built to end.

**Keep the click-to-reveal widget.** It is byte-safe and it is the status quo;
it is rejected because the rendered view stops being rendered for the length of
every table edit, which is the complaint this record answers.
