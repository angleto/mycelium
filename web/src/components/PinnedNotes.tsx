import { useTranslation } from 'react-i18next'
import { useNotePins } from '../api/pins'
import { PinnedBox } from './PinnedBox'
import { NoteShortRow } from './RecentNotes'
import type { components } from '../shared'

type Note = components['schemas']['NoteListOut']

// The notes the person has pinned (migration 0033), above the recent ones:
// the way back to what they keep at hand, one tap from the top of /notes on
// every device. PinnedTasks does the same on /tasks, through the same frame
// (PinnedBox), so the two read alike.
//
// Nothing at all when there is nothing pinned: an empty box with a heading
// would be one more thing between the person and the list, for a feature
// they have not used yet. Not collapsible either: a pin IS the request to
// keep a note in sight, and a closed panel would undo it.
//
// Which pins show follows the breadth chosen in the frame's header (only
// the focus, its whole client, or every client), and the pins it hides are
// counted there, so none drops out of sight unannounced. The page's own
// filters do not apply, and archived notes are listed like any other: the
// person pinned it, so it stays until they take it off, and the pin control
// on each row is how they do that. A row the page has already loaded is
// drawn from the page's copy, which is the fresher one (a title just
// renamed shows here at once); the rest come from the pinned list itself.
export function PinnedNotes({ notes }: { notes: Note[] }) {
  const { t } = useTranslation()
  const { ids, rows: pinned } = useNotePins()
  const fresh = new Map(notes.map((x) => [x.id, x]))
  const stored = new Map(pinned.map((x) => [x.id, x]))
  const rows = ids
    .map((id) => fresh.get(id) ?? stored.get(id))
    .filter((x): x is Note => x !== undefined)
  return (
    <PinnedBox
      titleId="pinnednotes-title"
      title={t('notes.pinnedTitle')}
      rows={rows}
      renderRow={(n) => <NoteShortRow key={n.id} note={n} />}
    />
  )
}
