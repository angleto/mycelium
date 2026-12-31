import { useCallback, useEffect, useRef, useState } from 'react'
import { Navigate, useLocation, useNavigate, useParams } from 'react-router-dom'
import { useTranslation } from 'react-i18next'
import { ModalShell } from './ModalShell'
import { useCurrentLocation } from '../lib/currentAddress'
import { copyToClipboard } from '../lib/clipboard'
import { NoteDetailRoute } from '../routes/NoteDetailRoute'
import { TaskDetailRoute } from '../routes/TaskDetailRoute'
import {
  openTargets,
  searchWith,
  searchWithoutAll,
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

const COPY_FLASH_MS = 1500
const COPY_FAIL_FLASH_MS = 5000

/** The modal head badge ("task 82de5531") doubling as the copy-ID control,
 *  so the detail header inside the dialog does not need a second copy button. */
function EntityIdBadge({ target }: { target: OpenTarget }) {
  const { t } = useTranslation()
  const [state, setState] = useState<'idle' | 'done' | 'failed'>('idle')
  const timer = useRef<number | undefined>(undefined)
  useEffect(() => () => window.clearTimeout(timer.current), [])

  const label = target.kind === 'task' ? t('tasks.copyId') : t('notes.copyId')
  const copiedLabel = target.kind === 'task' ? t('tasks.idCopied') : t('notes.idCopied')
  const text = `${t(`eref.${target.kind}`)} ${target.id.slice(0, 8)}`
  const flash =
    state === 'done' ? copiedLabel : state === 'failed' ? t('common.copyFailed') : null

  const onCopy = async () => {
    const ok = await copyToClipboard(target.id, t('common.copyManual'))
    setState(ok ? 'done' : 'failed')
    window.clearTimeout(timer.current)
    timer.current = window.setTimeout(() => setState('idle'), ok ? COPY_FLASH_MS : COPY_FAIL_FLASH_MS)
  }

  return (
    <button
      type="button"
      className="btn--ghost btn--sm entity-dialog__idbadge"
      title={flash ?? target.id}
      aria-label={label}
      onClick={() => void onCopy()}
    >
      <span>{flash ?? text}</span>
      <span className="entity-dialog__idicon" aria-hidden="true">
        {state === 'done' ? '✓' : state === 'failed' ? '✕' : '⧉'}
      </span>
      <span className="sr-only" role="status" aria-live="polite">
        {flash ?? ''}
      </span>
    </button>
  )
}

function EntityDialogItem({
  target,
  onClose,
  onCloseAll,
  onLeave,
}: {
  target: OpenTarget
  onClose: () => void
  onCloseAll?: () => void
  onLeave: (to: string) => void
}) {
  const [headSlot, setHeadSlot] = useState<HTMLDivElement | null>(null)
  return (
    <ModalShell
      // The kind and the code, not a title: the title is the screen's
      // first field, editable, and a copy of it up here would be the
      // text of whatever link opened it, or stale after a rename.
      // Clickable to copy the full ID.
      title={<EntityIdBadge target={target} />}
      headExtra={<div className="entity-dialog__headslot" ref={setHeadSlot} />}
      panelClassName="modal__panel--detail entity-dialog"
      onClose={onClose}
      onCloseAll={onCloseAll}
    >
      <div className="modal__body entity-dialog__body">
        {target.kind === 'task' ? (
          <TaskDetailRoute id={target.id} onLeave={onLeave} inDialog headSlot={headSlot} />
        ) : (
          <NoteDetailRoute id={target.id} onLeave={onLeave} inDialog headSlot={headSlot} />
        )}
      </div>
    </ModalShell>
  )
}

export function EntityDialogs() {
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

  const closeAll = useCallback(() => {
    const loc = here()
    navigate(
      { pathname: loc.pathname, search: searchWithoutAll(loc.search), hash: loc.hash },
      { replace: true },
    )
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
        <EntityDialogItem
          key={`${i}:${target.kind}:${target.id}`}
          target={target}
          onClose={close}
          onCloseAll={targets.length > 1 ? closeAll : undefined}
          onLeave={leave}
        />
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
