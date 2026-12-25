import { useRef, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { Link } from 'react-router-dom'
import { api, errMessage, workspaceHeader } from '../api/client'
import { useMyWorkspace } from '../auth/useMyWorkspace'
import { useAdminMode, useWorkspaceRole } from '../auth/useSession'
import { canWriteWorkspace } from '../lib/workspaceChoice'
import { fmtDateTime } from '../lib/tz'
import { errCode, type Possession } from '../shared'

// Who holds the task, and the owner's way to free it (task 32f751d7).
//
// Taking back FREES the task and does not take it: a browser tab closes
// without releasing, so holding it here would trade one stuck task for
// another. It interrupts a worker that may still be running, so it is a
// labelled button and never a retry of the state control.
//
// The page acts as a member until its person raises the role chip, while the
// server lets only an owner take a task back. An owner acting as a member was
// therefore refused in their own workspace, and read nothing: the refusal was
// written at the foot of the page. The button now says that it acts as the
// owner and asks for that role in its own request alone. The server clamps
// what is asked to the membership, so it opens nothing to anybody else.

type Ended = { leaseId: string; text: string }

export function TaskHold({
  taskId,
  possession,
  onChanged,
}: {
  taskId: string
  possession: Possession | null
  onChanged: () => Promise<void>
}) {
  const { t } = useTranslation()
  const { ws } = useMyWorkspace()
  const requested = useWorkspaceRole()
  const admin = useAdminMode()
  const status = useRef<HTMLParagraphElement>(null)
  const [busy, setBusy] = useState(false)
  const [refused, setRefused] = useState<string | null>(null)
  const [ended, setEnded] = useState<Ended | null>(null)

  const lease = possession?.lease ?? null
  // What ended is said until somebody else holds the task.
  const over = ended && (!lease || lease.id === ended.leaseId) ? ended : null
  const held = !over && possession?.kind === 'held' ? possession.lease : null
  const acts = admin || canWriteWorkspace(ws?.my_role ?? 'member', requested)
  const mayAct = acts || ws?.my_role === 'owner'

  async function takeBack() {
    if (!held) return
    setBusy(true)
    setRefused(null)
    const { error } = await api.POST('/tasks/{task_id}/leases/preempt', {
      params: {
        header: acts ? workspaceHeader() : { ...workspaceHeader(), 'x-workspace-role': 'owner' },
        path: { task_id: taskId },
      },
    })
    setBusy(false)
    const gone = errCode(error) === 'task.lease.not_held'
    if (error && !gone) {
      setRefused(
        errCode(error) === 'rbac.role_insufficient' ? t('tasks.heldOwnerOnly') : errMessage(error),
      )
      return
    }
    setEnded({
      leaseId: held.id,
      text: t(gone ? 'tasks.heldAlreadyEnded' : 'tasks.heldTakenBack', {
        holder: held.holder_label,
      }),
    })
    // The pressed button is gone: the focus goes to the answer.
    status.current?.focus()
    await onChanged()
  }

  const lapsed = !over && possession?.kind === 'stale' ? possession.lease : null
  return (
    <div className={over || held || lapsed ? 'taskdetail__held' : undefined}>
      {/* Mounted before it has anything to say, so that a change is announced. */}
      <p role="status" ref={status} tabIndex={-1} className="taskdetail__heldtext">
        {over?.text}
        {held &&
          (held.idle_since
            ? t('tasks.heldIdle', {
                holder: held.holder_label,
                since: fmtDateTime(held.idle_since),
              })
            : t('tasks.heldBy', {
                holder: held.holder_label,
                until: fmtDateTime(held.expires_at),
              }))}
        {lapsed &&
          t('tasks.heldLapsedTitle', {
            holder: lapsed.holder_label,
            until: fmtDateTime(lapsed.expires_at),
          })}
      </p>
      {held && (
        <div className="taskdetail__heldacts">
          {held.holder_session_id ? (
            <Link to={`/sessions?session=${held.holder_session_id}`}>{t('tasks.heldSession')}</Link>
          ) : (
            <span className="hint">{t('tasks.heldNoSession')}</span>
          )}
          {mayAct ? (
            <button
              type="button"
              className="btn--sm"
              disabled={busy}
              onClick={() => void takeBack()}
            >
              {t(acts ? 'tasks.heldTakeBack' : 'tasks.heldTakeBackAsOwner')}
            </button>
          ) : (
            ws && <span className="hint">{t('tasks.heldOwnerOnly')}</span>
          )}
          {refused && (
            <p className="err" role="alert">
              {refused}
            </p>
          )}
        </div>
      )}
    </div>
  )
}
