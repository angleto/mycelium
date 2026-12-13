import { useEffect, useState, type FormEvent, type ReactNode } from 'react'
import { useTranslation } from 'react-i18next'
import { Link, useLocation } from 'react-router-dom'
import { api, errMessage, workspaceHeader } from '../api/client'
import { SessionItem } from '../components/SessionItem'
import { useInbox } from '../lib/useInbox'
import { act } from '../lib/annotationsApi'
import { searchWith, searchWithComment, type OpenTarget } from '../lib/open'
import { serverNow } from '../lib/polledRead'
import { relTime } from '../lib/time'
import { refreshSessions } from '../lib/useSessions'
import { refreshToday, useToday, type TodayItem } from '../lib/useToday'

// Oggi (task dae41bb8): the home, what waits for the person in the order
// they act on it. The server reads every source, groups, orders and words
// the rows (``attention.today``); this page draws them and lets each row be
// resolved where it is: a session answered or marked seen, an escalation
// decided, an act confirmed, a comment resolved, an offer claimed, a
// proposal accepted, a closed note archived. What needs more than a button
// opens as a dialog over the page (ADR-0099), and the page reads again when
// the dialog closes, so a task moved out of verify leaves the list.
//
// The words of the groups and of the rows come from the server, in the
// language the person chose there; only the buttons are this page's.

type Act = () => Promise<string | null>

export function TodayRoute() {
  const { t, i18n } = useTranslation()
  const s = useToday()
  const location = useLocation()
  const now = serverNow(s, s.nowMs)
  const page = s.page
  const sessionRows = (page?.groups ?? []).flatMap((g) => g.items).filter((i) => i.session)
  const inbox = useInbox(
    sessionRows.some((i) => i.session?.can_send),
    s.receivedAtMs,
  )

  // A dialog opened from a row may resolve it (a verify closed, a handoff
  // started): read again whenever the stack of dialogs changes.
  useEffect(() => {
    void refreshToday()
  }, [location.search])

  const shown = (page?.groups ?? []).filter((g) => g.items.length > 0 || (g.more ?? []).length > 0)

  return (
    <section className="card todaypage">
      <header className="todaypage__head">
        <h1 className="page-title">{t('today.title')}</h1>
        {page?.timer && (
          <p className="todaypage__timer">
            {page.timer.label}:{' '}
            <Link to={`/tasks/${page.timer.task_id}`}>{page.timer.task_title ?? ''}</Link>
            {' · '}
            {relTime(page.timer.started_at, i18n.language, now)}
          </p>
        )}
      </header>

      {s.failed && (
        <p className="err" role="status">
          {s.known
            ? t('today.staleRead', {
                when: relTime(new Date(s.receivedAtMs).toISOString(), i18n.language, s.nowMs),
              })
            : t('today.loadError')}
        </p>
      )}
      {!s.known && !s.failed && <p className="muted">{t('common.loading')}</p>}
      {s.known && page && shown.length === 0 && <p className="hint">{page.empty}</p>}

      {shown.map((g) => (
        <section
          key={g.key}
          className={`todaygroup todaygroup--${g.key}`}
          aria-labelledby={`today-${g.key}`}
        >
          <h2 id={`today-${g.key}`} className="todaygroup__title">
            {g.title}
          </h2>
          <ul className="todaylist">
            {g.items.map((i) =>
              i.session ? (
                <SessionItem
                  key={`session:${i.session_id}`}
                  row={i.session}
                  now={now}
                  inbox={inbox}
                  onChanged={() => void refreshToday()}
                />
              ) : (
                <Row key={rowKey(i)} item={i} now={now} search={location.search} />
              ),
            )}
          </ul>
          {(g.more ?? []).map((m) => (
            <p key={m.kind} className="todaygroup__more muted">
              {m.label}
            </p>
          ))}
        </section>
      ))}
    </section>
  )
}

function rowKey(i: TodayItem): string {
  return [i.kind, i.task_id, i.note_id, i.annotation_id, i.confirmation?.id, i.proposal?.id]
    .filter(Boolean)
    .join(':')
}

function target(i: TodayItem): OpenTarget | null {
  if (i.task_id) return { kind: 'task', id: i.task_id }
  if (i.note_id) return { kind: 'note', id: i.note_id }
  return null
}

function Row({ item: i, now, search }: { item: TodayItem; now: number; search: string }) {
  const { t, i18n } = useTranslation()
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState<string | null>(null)

  async function run(a: Act) {
    setBusy(true)
    setErr(null)
    const failed = await a()
    setBusy(false)
    if (failed) setErr(failed)
    else {
      void refreshToday()
      if (i.kind === 'sessions_idle') void refreshSessions()
    }
  }

  const to = target(i)
  const title = i.title || t('today.untitled')
  const opener: ReactNode =
    i.kind === 'sessions_idle' ? (
      <Link to="/sessions" className="todayrow__title">
        {title}
      </Link>
    ) : i.kind === 'confirmation' && i.confirmation ? (
      <Link to={`/confirmations/${i.confirmation.id}`} className="todayrow__title">
        {title}
      </Link>
    ) : i.kind === 'proposal' ? (
      <Link to="/garden/review" className="todayrow__title">
        {title}
      </Link>
    ) : to ? (
      <Link
        to={{
          search:
            i.annotation_id != null
              ? searchWithComment(search, to, i.annotation_id)
              : searchWith(search, to),
        }}
        className="todayrow__title"
      >
        {title}
      </Link>
    ) : (
      <span className="todayrow__title">{title}</span>
    )

  return (
    <li
      className={i.blocked ? 'todayrow todayrow--blocked' : 'todayrow'}
      data-kind={i.kind}
    >
      <div className="todayrow__line">
        <span className="todayrow__label">{i.label}</span>
        {opener}
        {i.since && <span className="todayrow__since muted">{relTime(i.since, i18n.language, now)}</span>}
      </div>
      {i.detail && <p className="todayrow__detail">{i.detail}</p>}
      <Actions item={i} busy={busy} run={(a) => void run(a)} />
      {err && (
        <p className="err" role="alert">
          {err}
        </p>
      )}
    </li>
  )
}

const failure = (error: unknown): string | null => (error ? errMessage(error) : null)

function Actions({
  item: i,
  busy,
  run,
}: {
  item: TodayItem
  busy: boolean
  run: (a: Act) => void
}) {
  const { t } = useTranslation()
  const has = (a: TodayItem['actions'][number]) => i.actions.includes(a)
  const header = { header: workspaceHeader() }
  const buttons: { key: string; label: string; primary?: boolean; act: Act }[] = []

  if (i.kind === 'confirmation' && i.confirmation && has('confirm')) {
    const c = i.confirmation
    buttons.push(
      {
        key: 'confirm',
        label: t('today.act.confirm'),
        primary: true,
        act: async () =>
          failure(
            (
              await api.POST('/confirmations/confirm', {
                params: header,
                body: { confirmation_id: c.id, params_digest: c.params_digest },
              })
            ).error,
          ),
      },
      {
        key: 'decline',
        label: t('today.act.decline'),
        act: async () =>
          failure(
            (await api.POST('/confirmations/decline', { params: header, body: { confirmation_id: c.id } }))
              .error,
          ),
      },
    )
  }

  if (i.kind === 'comment' && i.comment && i.annotation_id) {
    const id = i.annotation_id
    const v = i.comment.version
    const viaApi = (verb: string) => async () => {
      const r = await act(id, verb, v)
      return r.ok ? null : (r.error ?? t('today.failed'))
    }
    if (has('resolve')) buttons.push({ key: 'resolve', label: t('today.act.resolve'), primary: true, act: viaApi('resolve') })
    if (has('accept')) buttons.push({ key: 'accept', label: t('today.act.accept'), primary: true, act: viaApi('accept') })
    if (has('decline')) buttons.push({ key: 'reject', label: t('today.act.reject'), act: viaApi('reject') })
  }

  if (i.kind === 'offer' && i.task_id && has('claim')) {
    const path = { ...header, path: { task_id: i.task_id } }
    buttons.push(
      {
        key: 'claim',
        label: t('today.act.claim'),
        primary: true,
        act: async () => failure((await api.POST('/tasks/{task_id}/claim', { params: path })).error),
      },
      {
        key: 'decline',
        label: t('today.act.decline'),
        act: async () => failure((await api.POST('/tasks/{task_id}/decline', { params: path })).error),
      },
    )
  }

  if (i.kind === 'proposal' && i.proposal && has('accept')) {
    const p = i.proposal
    const decide = (verdict: 'accept' | 'decline') => async () =>
      failure(
        (
          await api.POST('/garden/proposals/decide', {
            params: header,
            body: {
              kind: p.kind,
              id: p.id,
              verdict,
              expected_version: p.version ?? null,
              link_kind: p.kind === 'link' ? (p.link_kinds?.[0] ?? null) : null,
            },
          })
        ).error,
      )
    buttons.push(
      { key: 'accept', label: t('today.act.accept'), primary: true, act: decide('accept') },
      { key: 'decline', label: t('today.act.decline'), act: decide('decline') },
    )
  }

  if (i.kind === 'work_closed' && i.note_id && i.version != null && has('archive')) {
    const noteId = i.note_id
    const version = i.version
    buttons.push({
      key: 'archive',
      label: t('today.act.archive'),
      act: async () =>
        failure(
          (
            await api.POST('/notes/{note_id}/archive', {
              params: { ...header, path: { note_id: noteId } },
              body: { expected_version: version },
            })
          ).error,
        ),
    })
  }

  return (
    <>
      {i.kind === 'escalation' && i.task_id && i.escalation && has('decide') && (
        <Decide taskId={i.task_id} reason={i.escalation.reason} busy={busy} run={run} />
      )}
      {buttons.length > 0 && (
        <div className="todayrow__actions" role="group" aria-label={t('today.actions', { title: i.title })}>
          {buttons.map((b) => (
            <button
              key={b.key}
              type="button"
              className={b.primary ? 'btn btn--primary btn--sm' : 'btn btn--sm'}
              disabled={busy}
              onClick={() => run(b.act)}
            >
              {b.label}
            </button>
          ))}
        </div>
      )}
    </>
  )
}

// An escalation is decided by writing the resolution, as on the task: the
// server records it and the task goes back to work.
function Decide({
  taskId,
  reason,
  busy,
  run,
}: {
  taskId: string
  reason: NonNullable<TodayItem['escalation']>['reason']
  busy: boolean
  run: (a: Act) => void
}) {
  const { t } = useTranslation()
  const [resolution, setResolution] = useState('')
  function submit(e: FormEvent) {
    e.preventDefault()
    const text = resolution.trim()
    if (!text) return
    run(async () =>
      failure(
        (
          await api.POST('/tasks/escalation/resolve', {
            params: { header: workspaceHeader() },
            body: { task_id: taskId, resolution: text, reason },
          })
        ).error,
      ),
    )
  }
  return (
    <form className="todayrow__decide" onSubmit={submit}>
      <input
        type="text"
        aria-label={t('today.act.resolutionLabel')}
        placeholder={t('today.act.resolutionPlaceholder')}
        value={resolution}
        maxLength={4000}
        onChange={(e) => setResolution(e.target.value)}
      />
      <button type="submit" className="btn btn--primary btn--sm" disabled={busy || !resolution.trim()}>
        {t('today.act.decide')}
      </button>
    </form>
  )
}
