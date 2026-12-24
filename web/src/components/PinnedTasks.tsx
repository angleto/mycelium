import { useTranslation } from 'react-i18next'
import { usePins } from '../api/pins'
import { PinnedBox } from './PinnedBox'
import { TaskShortRow } from './RecentTasks'
import type { components } from '../shared'

type Task = components['schemas']['TaskOut']

// The tasks the person has pinned (migration 0027), above the recent ones:
// the way back to what they are working on, one tap from the top of /tasks
// on every device. PinnedNotes does the same on /notes, through the same
// frame (PinnedBox).
//
// Nothing at all when there is nothing pinned: an empty box with a heading
// would be one more thing between the person and the list, for a feature
// they have not used yet. Not collapsible either: a pin IS the request to
// keep a task in sight, and a closed panel would undo it.
//
// Which pins show follows the breadth chosen in the frame's header (only
// the focus, its whole client, or every client), and the pins it hides are
// counted there, so none drops out of sight unannounced. The page's own
// filters do not apply, and closed and archived tasks are listed like any
// other: the person pinned it, so it stays until they take it off, and the
// pin control on each row is how they do that. A row the page has already
// loaded is drawn from the page's copy, which is the fresher one (a state
// just changed on the board shows here at once); the rest come from the
// pinned list itself.
export function PinnedTasks({ tasks }: { tasks: Task[] }) {
  const { t } = useTranslation()
  const { ids, rows: pinned } = usePins()
  const fresh = new Map(tasks.map((x) => [x.id, x]))
  const stored = new Map(pinned.map((x) => [x.id, x]))
  const rows = ids
    .map((id) => fresh.get(id) ?? stored.get(id))
    .filter((x): x is Task => x !== undefined)
  return (
    <PinnedBox
      titleId="pinnedwidget-title"
      title={t('tasks.pinnedTitle')}
      rows={rows}
      renderRow={(tk) => <TaskShortRow key={tk.id} task={tk} />}
    />
  )
}
