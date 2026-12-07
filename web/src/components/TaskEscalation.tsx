import { useEffect, useState, type FormEvent } from 'react'
import { useTranslation } from 'react-i18next'
import { api, errMessage, workspaceHeader } from '../api/client'
import { fmtDateTime } from '../lib/tz'
import type { components } from '../shared'

// A task that returned to a person as a decision (docs/adr/0104): why it
// came back, what the agent proposes, what the server measured, and the
// send-backs and spend counted against the workflow's threshold and the
// task's budget. The resolution and the budget are a person's: the server
// refuses both to an agent, so the page offers them and the server decides.

type State = components['schemas']['EscalationStateOut']
type Budget = components['schemas']['TaskBudgetOut']

function amount(v: number | string | null | undefined): string {
  return v === null || v === undefined ? '' : String(v)
}

function numberOrNull(v: string): number | null {
  const s = v.trim()
  return s === '' ? null : Number(s)
}

export function TaskEscalation({
  taskId,
  version,
  onChanged,
}: {
  taskId: string
  version: number
  onChanged: () => void
}) {
  const { t } = useTranslation()
  const [st, setSt] = useState<State | null>(null)
  const [err, setErr] = useState<string | null>(null)
  const [resolution, setResolution] = useState('')
  const [budget, setBudget] = useState({ tokens: '', credits: '', seconds: '' })
  const [busy, setBusy] = useState(false)
  const [tick, setTick] = useState(0)

  // ``version`` reloads when the task moves: a send-back or an ended
  // possession is what opens an escalation.
  useEffect(() => {
    let live = true
    void api
      .GET('/tasks/escalations', {
        params: { header: workspaceHeader(), query: { task_id: taskId } },
      })
      .then(({ data, error }) => {
        if (!live) return
        if (error) setErr(errMessage(error))
        else if (data) {
          setErr(null)
          setSt(data)
          setBudget({
            tokens: amount(data.budget.tokens),
            credits: amount(data.budget.credits),
            seconds: amount(data.budget.seconds),
          })
        }
      })
    return () => {
      live = false
    }
  }, [taskId, version, tick])

  async function onResolve(e: FormEvent) {
    e.preventDefault()
    setBusy(true)
    const { error } = await api.POST('/tasks/escalation/resolve', {
      params: { header: workspaceHeader() },
      body: { task_id: taskId, resolution: resolution.trim() },
    })
    setBusy(false)
    if (error) {
      setErr(errMessage(error))
      return
    }
    setResolution('')
    setTick((n) => n + 1)
    onChanged()
  }

  async function onBudget(e: FormEvent) {
    e.preventDefault()
    setBusy(true)
    const credits = budget.credits.trim()
    const { error } = await api.POST('/tasks/budget', {
      params: { header: workspaceHeader() },
      body: {
        task_id: taskId,
        tokens: numberOrNull(budget.tokens),
        credits: credits === '' ? null : credits,
        seconds: numberOrNull(budget.seconds),
      },
    })
    setBusy(false)
    if (error) {
      setErr(errMessage(error))
      return
    }
    setTick((n) => n + 1)
    onChanged()
  }

  if (st === null) return err ? <p className="error">{err}</p> : null
  const open = st.waiting ? st.escalations.find((x) => x.resolved_at === null) : undefined
  const past = st.escalations.filter((x) => x.resolved_at !== null)
  const spend = (b: Budget) =>
    [
      b.tokens != null ? t('escalation.tokens', { n: b.tokens }) : null,
      b.credits != null ? t('escalation.credits', { n: b.credits }) : null,
      b.seconds != null ? t('escalation.minutes', { n: Math.round(b.seconds / 60) }) : null,
    ]
      .filter(Boolean)
      .join(' · ') || t('escalation.nothing')

  return (
    <section className="taskescalation">
      <h2>{t('escalation.title')}</h2>
      {err && <p className="error">{err}</p>}
      {open && (
        <div className="card" data-testid="escalation-open">
          <p>
            <span className="badge badge--warn">{t('escalation.waiting')}</span>{' '}
            {t(`escalation.reasons.${open.reason}`, { defaultValue: open.reason })}
          </p>
          <p className="hint">{fmtDateTime(open.raised_at)}</p>
          {open.proposal && (
            <>
              <h3>{t('escalation.proposal')}</h3>
              <p data-testid="escalation-proposal">{open.proposal}</p>
            </>
          )}
          <form onSubmit={(e) => void onResolve(e)}>
            <label>
              {t('escalation.resolution')}
              <textarea
                rows={2}
                value={resolution}
                placeholder={t('escalation.resolutionHint')}
                onChange={(e) => setResolution(e.target.value)}
              />
            </label>
            <button type="submit" disabled={busy || resolution.trim() === ''}>
              {t('escalation.resolve')}
            </button>
          </form>
        </div>
      )}
      <p data-testid="escalation-count">
        {t('escalation.count', { failures: st.failures, threshold: st.threshold })}
      </p>
      <p data-testid="escalation-spend">
        {t('escalation.spent', { spent: spend(st.spent), budget: spend(st.budget) })}
      </p>
      <form className="row" onSubmit={(e) => void onBudget(e)}>
        <label>
          {t('escalation.budgetTokens')}
          <input
            inputMode="numeric"
            value={budget.tokens}
            onChange={(e) => setBudget({ ...budget, tokens: e.target.value })}
          />
        </label>
        <label>
          {t('escalation.budgetCredits')}
          <input
            inputMode="decimal"
            value={budget.credits}
            onChange={(e) => setBudget({ ...budget, credits: e.target.value })}
          />
        </label>
        <label>
          {t('escalation.budgetSeconds')}
          <input
            inputMode="numeric"
            value={budget.seconds}
            onChange={(e) => setBudget({ ...budget, seconds: e.target.value })}
          />
        </label>
        <button type="submit" className="btn--sm" disabled={busy}>
          {t('escalation.setBudget')}
        </button>
      </form>
      <p className="hint">{t('escalation.budgetHint')}</p>
      {past.length > 0 && (
        <ul>
          {past.map((x) => (
            <li key={x.id} data-testid="escalation-past">
              {fmtDateTime(x.raised_at)} ·{' '}
              {t(`escalation.reasons.${x.reason}`, { defaultValue: x.reason })} · {x.resolution}
            </li>
          ))}
        </ul>
      )}
    </section>
  )
}

// The workflow's threshold: the send-backs from a checking station that
// bring a task back to a person. An admin's setting; the server refuses it
// to anyone else.
export function EscalationThreshold({
  workflowId,
  failures,
  onSaved,
}: {
  workflowId: string
  failures: number
  onSaved: () => void
}) {
  const { t } = useTranslation()
  // What the person typed, until it is saved; the workflow's own value
  // otherwise, so a reload after saving shows what the server kept.
  const [draft, setDraft] = useState<string | null>(null)
  const [err, setErr] = useState<string | null>(null)
  const value = draft ?? String(failures)

  async function onSave(e: FormEvent) {
    e.preventDefault()
    const { error } = await api.POST('/tasks/escalation-threshold', {
      params: { header: workspaceHeader() },
      body: { workflow_id: workflowId, failures: Number(value) },
    })
    if (error) {
      setErr(errMessage(error))
      return
    }
    setErr(null)
    setDraft(null)
    onSaved()
  }

  return (
    <form className="row" onSubmit={(e) => void onSave(e)}>
      <label>
        {t('escalation.threshold')}
        <input
          type="number"
          min={1}
          max={100}
          value={value}
          onChange={(e) => setDraft(e.target.value)}
        />
      </label>
      <button type="submit" className="btn--ghost btn--sm" disabled={String(failures) === value}>
        {t('escalation.saveThreshold')}
      </button>
      {err && <span className="error">{err}</span>}
    </form>
  )
}
