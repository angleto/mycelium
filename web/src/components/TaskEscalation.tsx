import { useEffect, useState, type FormEvent } from 'react'
import { useTranslation } from 'react-i18next'
import { Link } from 'react-router-dom'
import { api, errMessage, workspaceHeader } from '../api/client'
import { useReadsEconomics } from '../auth/useReadsEconomics'
import { DecisionById, QuestionText } from './DecisionRequest'
import { decideWontfix, revokeDecision } from '../lib/decisions'
import { fmtDateTime } from '../lib/tz'
import type { components } from '../shared'

// A task that returned to a person as a decision (docs/adr/0104): why it
// came back, the question it asks a person (docs/adr/0122), what the server
// measured, and the send-backs and spend counted against the workflow's
// threshold and the task's budget. The answer and the budget are a
// person's: the server refuses both to an agent, so the page offers them
// and the server decides.
// The budget is the owner's to read and to set (docs/adr/0109): anyone else
// sees the time spent and no budget form.
// An escalation is one reason and several may be open: each is decided on
// its own. A round only the person may close is no escalation: the server
// reads it from the moves (``round_is_a_persons``) and the page says so.

type State = components['schemas']['EscalationStateOut']
type Budget = components['schemas']['TaskBudgetOut']
type Spent = components['schemas']['TaskSpendOut']
type Escalation = components['schemas']['EscalationOut']
type Decision = components['schemas']['mycelium_core__operations__person_decisions__DecisionOut']
type Waiting = components['schemas']['WaitingTaskOut']

// The open escalation's question (docs/adr/0122). It is addressed to one
// person: the server lets only them read the whole request, and answers
// anyone else 404, so that read is what says whether the viewer answers it
// here or reads it as it stands.
function OpenEscalation({ esc, onResolved }: { esc: Escalation; onResolved: () => void }) {
  const { t } = useTranslation()
  const q = esc.question
  return (
    <div className="card" data-testid="escalation-open" data-reason={esc.reason}>
      <p>
        <span className="badge badge--warn">{t('escalation.waiting')}</span>{' '}
        {t(`escalation.reasons.${esc.reason}`, { defaultValue: esc.reason })}
      </p>
      <p className="hint">{fmtDateTime(esc.raised_at)}</p>
      <DecisionById id={q.decision_id} onAnswered={onResolved} absent={<AskedOfAnother q={q} />} />
    </div>
  )
}

function AskedOfAnother({ q }: { q: Escalation['question'] }) {
  const { t } = useTranslation()
  return (
    <div className="decisionrequest" data-testid="escalation-question">
      <QuestionText
        id={q.decision_id}
        context={q.context}
        question={q.question}
        options={q.options}
        recommended={q.recommended}
        recommendation={q.recommendation}
        records
        control={(o) => <strong>{o.label}</strong>}
      />
      <p className="hint">{t('decisionRequest.notYours')}</p>
    </div>
  )
}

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
  const [budget, setBudget] = useState({ tokens: '', credits: '', seconds: '' })
  const [busy, setBusy] = useState(false)
  const [tick, setTick] = useState(0)
  const readsMoney = useReadsEconomics() === true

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

  function onResolved() {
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
  const open = st.escalations.filter((x) => x.resolved_at === null)
  const past = st.escalations.filter((x) => x.resolved_at !== null)
  const parts = (all: (string | null)[]) =>
    all.filter(Boolean).join(' · ') || t('escalation.nothing')
  const minutes = (s: number | null) =>
    s != null ? t('escalation.minutes', { n: Math.round(s / 60) }) : null
  const limits = (b: Budget) =>
    parts([
      b.tokens != null ? t('escalation.tokens', { n: b.tokens }) : null,
      b.credits != null ? t('escalation.credits', { n: b.credits }) : null,
      minutes(b.seconds),
    ])
  // What an agent did not declare is unknown, never zero.
  const declared = (s: Spent, kind: 'tokens' | 'credits') => {
    // Null to a reader who may not see amounts, whatever was declared.
    if (!readsMoney) return null
    const n = s[kind]
    const said = n != null ? t(`escalation.${kind}`, { n }) : null
    const missing = s[`${kind}_undeclared`]
    if (missing === 0) {
      if (!s.held) return said
      return said ? t('escalation.soFar', { amount: said }) : t(`escalation.${kind}Pending`)
    }
    const of = { missing, possessions: s.possessions }
    return said
      ? t('escalation.atLeast', { amount: said, ...of })
      : t(`escalation.${kind}Unknown`, of)
  }
  const spent = (s: Spent) =>
    parts([
      declared(s, 'tokens'),
      // Most agents have no credits to declare: said only where they matter.
      s.credits != null || st.budget.credits != null ? declared(s, 'credits') : null,
      minutes(s.seconds),
    ])
  const unchecked = (['tokens', 'credits'] as const).filter(
    (kind) => st.budget_check[kind] === 'unknown',
  )
  const undeclared = unchecked.some((kind) => st.spent[`${kind}_undeclared`] > 0)

  return (
    <section className="taskescalation">
      <h2>{t('escalation.title')}</h2>
      {err && <p className="error">{err}</p>}
      {st.round_is_a_persons && (
        <div className="card" data-testid="escalation-round">
          <p>
            <span className="badge badge--warn">{t('escalation.yoursToClose')}</span>
          </p>
          <p className="hint">{t('escalation.roundIsYours')}</p>
        </div>
      )}
      {open.map((x) => (
        <OpenEscalation key={x.id} esc={x} onResolved={onResolved} />
      ))}
      <p data-testid="escalation-count">
        {t('escalation.count', { failures: st.failures, threshold: st.threshold })}
      </p>
      <p data-testid="escalation-spend">
        {t('escalation.spent', { spent: spent(st.spent), budget: limits(st.budget) })}
      </p>
      {unchecked.length > 0 && (
        <p className="hint" data-testid="escalation-unchecked">
          {t(undeclared ? 'escalation.unchecked' : 'escalation.uncheckedYet')}
        </p>
      )}
      {readsMoney && (
      <>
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
      </>
      )}
      {past.length > 0 && (
        <ul>
          {past.map((x) => (
            <li key={x.id} data-testid="escalation-past">
              {fmtDateTime(x.raised_at)} ·{' '}
              {t(`escalation.reasons.${x.reason}`, { defaultValue: x.reason })}
              {x.question.answer && <> · {x.question.answer}</>}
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

// How long an escalation of a workflow's task stays open before its owner is
// told it is at risk, and then late (task 1aa26d26). A deadline only
// notifies: the decision stays the person's.
export function EscalationDeadlines({
  workflowId,
  atRiskHours,
  overdueHours,
  onSaved,
}: {
  workflowId: string
  atRiskHours: number
  overdueHours: number
  onSaved: () => void
}) {
  const { t } = useTranslation()
  const [atRisk, setAtRisk] = useState<string | null>(null)
  const [overdue, setOverdue] = useState<string | null>(null)
  const [err, setErr] = useState<string | null>(null)
  const atRiskValue = atRisk ?? String(atRiskHours)
  const overdueValue = overdue ?? String(overdueHours)
  const unchanged = atRiskValue === String(atRiskHours) && overdueValue === String(overdueHours)

  async function onSave(e: FormEvent) {
    e.preventDefault()
    const { error } = await api.POST('/tasks/escalation-deadlines', {
      params: { header: workspaceHeader() },
      body: {
        workflow_id: workflowId,
        at_risk_hours: Number(atRiskValue),
        overdue_hours: Number(overdueValue),
      },
    })
    if (error) {
      setErr(errMessage(error))
      return
    }
    setErr(null)
    setAtRisk(null)
    setOverdue(null)
    onSaved()
  }

  return (
    <form className="row" onSubmit={(e) => void onSave(e)}>
      <label>
        {t('escalation.atRiskHours')}
        <input
          type="number"
          min={1}
          max={720}
          value={atRiskValue}
          onChange={(e) => setAtRisk(e.target.value)}
        />
      </label>
      <label>
        {t('escalation.overdueHours')}
        <input
          type="number"
          min={2}
          max={2160}
          value={overdueValue}
          onChange={(e) => setOverdue(e.target.value)}
        />
      </label>
      <button type="submit" className="btn--ghost btn--sm" disabled={unchanged}>
        {t('escalation.saveDeadlines')}
      </button>
      {err && <span className="error">{err}</span>}
    </form>
  )
}

// A person's decision that tasks are not to be done (docs/adr/0102): the
// page offers it, lists those taken, and lets the person revoke one that is
// still live; the server refuses both to an agent. A decision is about the
// round the task was in when it was taken: a reopen retires it.
export function TaskDecisions({
  taskId,
  stateId,
  onChanged,
}: {
  taskId: string
  // Read again when the task moves: a close on the task's page can record a
  // decision (task 774fed68), and a reopen retires the ones shown.
  stateId?: string
  onChanged: () => void
}) {
  const { t } = useTranslation()
  const [rows, setRows] = useState<Decision[]>([])
  const [reason, setReason] = useState('')
  const [err, setErr] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const [tick, setTick] = useState(0)

  useEffect(() => {
    let live = true
    void api
      .GET('/tasks/decisions', {
        params: { header: workspaceHeader(), query: { task_id: taskId } },
      })
      .then(({ data, error }) => {
        if (!live) return
        if (error) setErr(errMessage(error))
        else if (data) setRows(data.decisions)
      })
    return () => {
      live = false
    }
  }, [taskId, stateId, tick])

  async function onRevoke(id: string) {
    setBusy(true)
    const got = await revokeDecision(id)
    setBusy(false)
    if (got.error) {
      setErr(got.error)
      return
    }
    setErr(null)
    setTick((n) => n + 1)
    onChanged()
  }

  async function onDecide(e: FormEvent) {
    e.preventDefault()
    setBusy(true)
    const got = await decideWontfix([taskId], reason)
    setBusy(false)
    if (got.error) {
      setErr(got.error)
      return
    }
    setErr(null)
    setReason('')
    setTick((n) => n + 1)
    onChanged()
  }

  return (
    <section className="taskdecisions">
      <h2>{t('decision.title')}</h2>
      {err && <p className="error">{err}</p>}
      {rows.length > 0 && (
        <ul>
          {rows.map((d) => (
            <li key={d.id} data-testid="decision-row">
              {fmtDateTime(d.created_at)} · {t('decision.wontfix')} · {d.reason}
              {d.revoked_at ? (
                <span className="hint">
                  {' · '}
                  {t('decision.revoked', { when: fmtDateTime(d.revoked_at) })}
                </span>
              ) : (
                <button
                  type="button"
                  className="btn--sm"
                  disabled={busy}
                  onClick={() => void onRevoke(d.id)}
                >
                  {t('decision.revoke')}
                </button>
              )}
            </li>
          ))}
        </ul>
      )}
      <form onSubmit={(e) => void onDecide(e)}>
        <label>
          {t('decision.reason')}
          <textarea
            rows={2}
            value={reason}
            placeholder={t('decision.reasonHint')}
            onChange={(e) => setReason(e.target.value)}
          />
        </label>
        <button type="submit" className="btn--sm" disabled={busy || reason.trim() === ''}>
          {t('decision.decide')}
        </button>
      </form>
      <p className="hint">{t('decision.hint')}</p>
    </section>
  )
}

// Every task waiting for the person: an escalation open on it, or a round
// only the person may close, in any state but one that closes the work.
// Read from the server each time, never kept here: oldest first, a page at
// a time, with how many there are in all.
export function WaitingForPerson({ refresh }: { refresh: number }) {
  const { t } = useTranslation()
  const [rows, setRows] = useState<Waiting[]>([])
  const [total, setTotal] = useState(0)
  const [next, setNext] = useState<string | null>(null)
  const [err, setErr] = useState<string | null>(null)

  useEffect(() => {
    let live = true
    void api
      .GET('/tasks/waiting-for-person', { params: { header: workspaceHeader() } })
      .then(({ data, error }) => {
        if (!live) return
        if (error) setErr(errMessage(error))
        else if (data) {
          setErr(null)
          setRows(data.tasks)
          setTotal(data.total)
          setNext(data.next_cursor ?? null)
        }
      })
    return () => {
      live = false
    }
  }, [refresh])

  async function more() {
    if (!next) return
    const { data, error } = await api.GET('/tasks/waiting-for-person', {
      params: { header: workspaceHeader(), query: { cursor: next } },
    })
    if (error) {
      setErr(errMessage(error))
      return
    }
    setRows((r) => [...r, ...data.tasks])
    setTotal(data.total)
    setNext(data.next_cursor ?? null)
  }

  if (rows.length === 0 && !err) return null
  return (
    <section className="waitingforperson card" data-testid="waiting-for-person">
      <h2>{t('escalation.waitingList')}</h2>
      {err && <p className="error">{err}</p>}
      <p className="hint" data-testid="waiting-count">
        {t('escalation.waitingCount', { shown: rows.length, total })}
      </p>
      <ul>
        {rows.map((w) => (
          <li key={w.task_id} data-testid="waiting-row">
            <Link to={`/tasks/${w.task_id}`}>{w.title}</Link>
            {w.is_archived && <span className="hint"> · {t('escalation.archived')}</span>}
            {' · '}
            {[
              ...w.reasons.map((r) => t(`escalation.reasons.${r}`, { defaultValue: r })),
              ...(w.round_is_a_persons ? [t('escalation.waitingRound')] : []),
            ].join(' · ')}
          </li>
        ))}
      </ul>
      {next && (
        <button type="button" className="btn--sm" onClick={() => void more()}>
          {t('escalation.waitingMore')}
        </button>
      )}
    </section>
  )
}
