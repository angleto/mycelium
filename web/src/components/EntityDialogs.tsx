import { useCallback, useEffect } from 'react'
import { Navigate, useLocation, useNavigate, useParams } from 'react-router-dom'
import { useTranslation } from 'react-i18next'
import { ModalShell } from './ModalShell'
import { useCurrentLocation } from '../lib/currentAddress'
import { NoteDetailRoute } from '../routes/NoteDetailRoute'
import { TaskDetailRoute } from '../routes/TaskDetailRoute'
import {
  openTargets,
  searchWith,
  searchWithoutTop,
  setOpener,
  targetOfPath,
  type OpenTarget,
} from '../lib/open'

// The dialogs the address asks for (lib/open.ts, ADR-0099): every
// `open=task:<id>` / `open=note:<id>` of the current location, in order, the
// last one on top. Mounted once, in AppShell, under the router.
//
// Each holds THE DETAIL SCREEN, not a rendering of it: `TaskDetailRoute` /
// `NoteDetailRoute` with the editor, the checklist, the annotations, the
// properties. A first version of the peek drew its own read-only imitation,
// and it looked like the task without being it.
//
// Opening pushes a history entry, so Back closes the dialog on top. Closing
// from the dialog (its ✕, Escape, the backdrop) goes back too when this tab
// pushed that entry, and otherwise (a pasted link, a reload) replaces the
// address without it, so closing never leaves the app.

type Pushed = { openDepth?: number }

export function EntityDialogs() {
  const { t } = useTranslation()
  const location = useLocation()
  const navigate = useNavigate()
  const targets = openTargets(location.search)

  // Every change of the address starts from the one of the moment it is made,
  // not from the one last rendered, which lacks what was written since: a
  // search typed just before the click that opens a row (task 857cb80d).
  const here = useCurrentLocation()
  useEffect(() => {
    setOpener((target: OpenTarget) => {
      const loc = here()
      const search = searchWith(loc.search, target)
      if (search === loc.search) return
      navigate(
        { pathname: loc.pathname, search, hash: loc.hash },
        { state: { openDepth: openTargets(search).length } satisfies Pushed },
      )
    })
    return () => setOpener(null)
  }, [here, navigate])

  const close = useCallback(() => {
    const loc = here()
    const depth = openTargets(loc.search).length
    if ((loc.state as Pushed | null)?.openDepth === depth) navigate(-1)
    else navigate({ pathname: loc.pathname, search: searchWithoutTop(loc.search), hash: loc.hash }, { replace: true })
  }, [here, navigate])

  // A gesture that leaves the entity (archive, delete, convert, new child):
  // the task or note it lands on takes the top dialog's place, and Back
  // still returns to the page under them; a landing on a page closes it.
  const leave = useCallback(
    (to: string) => {
      const next = targetOfPath(to.split('?')[0])
      if (!next) return close()
      const loc = here()
      const search = searchWith(searchWithoutTop(loc.search), next)
      navigate({ pathname: loc.pathname, search, hash: loc.hash }, { replace: true, state: loc.state })
    },
    [close, here, navigate],
  )

  return (
    <>
      {targets.map((target, i) => (
        <ModalShell
          key={`${i}:${target.kind}:${target.id}`}
          // The kind and the code, not a title: the title is the screen's
          // first field, editable, and a copy of it up here would be the
          // text of whatever link opened it, or stale after a rename.
          title={`${t(`eref.${target.kind}`)} ${target.id.slice(0, 8)}`}
          panelClassName="modal__panel--detail entity-dialog"
          onClose={close}
        >
          <div className="modal__body entity-dialog__body">
            {target.kind === 'task' ? (
              <TaskDetailRoute id={target.id} onLeave={leave} />
            ) : (
              <NoteDetailRoute id={target.id} onLeave={leave} />
            )}
          </div>
        </ModalShell>
      ))}
    </>
  )
}

/**
 * `/tasks/<id>` and `/notes/<id>`: the list, with the dialog open over it.
 * The address an old link, a bookmark or a new tab arrives with; inside the
 * app every open stays on the page it came from (useEntityLinks).
 */
export function OpenOver({ kind }: { kind: OpenTarget['kind'] }) {
  const { id = '' } = useParams()
  const location = useLocation()
  const search = searchWith(location.search, { kind, id: id.toLowerCase() })
  return <Navigate replace to={{ pathname: kind === 'task' ? '/tasks' : '/notes', search }} />
}
