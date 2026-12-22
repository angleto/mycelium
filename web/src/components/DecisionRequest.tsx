import { useState, type FormEvent, type ReactNode } from 'react'
import { useTranslation } from 'react-i18next'
import type { TFunction } from 'i18next'

import { api, errCode, errMessage, errParam, workspaceHeader, type ApiError } from '../api/client'
import { fetchDecision, useDecision, type Decision } from '../lib/useDecision'
import type { components } from '../shared'
import { DecisionAsker, DecisionTask } from './DecisionWords'
import { Said, Worded, Written } from './Said'
import { WaitWhy } from './Waits'

// A question to a person is a record, answered once, from the person's own
// session (docs/adr/0122). This is the one place the SPA shows one and
// answers it: the decisions page, an act proposed over MCP on Oggi, and an
// escalation on its task all render this component, so a request reads and
// answers the same way wherever the person meets it.
//
// What the person reads is what the server wrote: the context, the
// question, each option by its label with what follows from it, and the
// recommended one with why. A label is the answer, so it is the button's
// name; nothing here numbers or letters the options. An option that runs an
// act shows the act's arguments in words, and the ones the act lets the
// person change are inputs prefilled with what was proposed.
//
// The answer goes by the option's key with the digest of the text shown,
// so a request revised after it was read is refused rather than answered
// blind. Each refusal is branched on by its code and said in the
// catalogue's words; where the request may have moved on (revised,
// answered elsewhere, expired, withdrawn, its act's objects or terms
// changed) the component reads it again and shows what is true now.
//
// An act's terms (a client's rate) go back as they were read: the server
// refuses them once they changed, and says what did.

type Option = components['schemas']['OptionOut']
type Field = components['schemas']['FieldOut']

/** Loads request ``id`` and renders it for answering. A request that is
 *  not this person's renders ``absent`` instead (nothing by default). */
export function DecisionById({
  id,
  absent = null,
  onAnswered,
}: {
  id: string
  absent?: ReactNode
  onAnswered?: (d: Decision) => void
}) {
  const { t } = useTranslation()
  const read = useDecision(id)
  if (read.state === 'loading') return <p className="hint">{t('common.loading')}</p>
  if (read.state === 'absent') return <>{absent}</>
  if (read.state === 'failed') return <p className="error">{read.error}</p>
  return <DecisionRequest decision={read.decision} onAnswered={onAnswered} />
}

function statusText(t: TFunction, s: Decision['status']): string {
  switch (s) {
    case 'open':
      return t('decisionRequest.status.open')
    case 'answered':
      return t('decisionRequest.status.answered')
    case 'withdrawn':
      return t('decisionRequest.status.withdrawn')
    case 'expired':
      return t('decisionRequest.status.expired')
  }
}

function viaText(t: TFunction, via: string | undefined | null): string {
  switch (via) {
    case 'option':
      return t('decisionRequest.via.option')
    case 'other':
      return t('decisionRequest.via.other')
    case 'move':
      return t('decisionRequest.via.move')
    default:
      return t('decisionRequest.via.unknown')
  }
}

function channelText(t: TFunction, channel: string | undefined | null): string {
  switch (channel) {
    case 'person_session':
      return t('decisionRequest.channel.person_session')
    default:
      return t('decisionRequest.channel.unknown')
  }
}

// A refusal in the catalogue's words, and whether the request may have
// moved on, so that it is read again. A code this table does not know is
// shown as the server worded it, in the person's language.
function refusal(t: TFunction, error: unknown): { text: string; reread: boolean } {
  switch (errCode(error)) {
    case 'decision.digest_mismatch':
      return { text: t('decisionRequest.error.digestMismatch'), reread: true }
    case 'decision.already_answered':
      return {
        text: t('decisionRequest.error.alreadyAnswered', {
          answer: errParam(error, 'answer') ?? '',
          channel: channelText(t, errParam(error, 'channel')),
        }),
        reread: true,
      }
    case 'decision.expired':
      return { text: t('decisionRequest.error.expired'), reread: true }
    case 'decision.closed':
      return { text: t('decisionRequest.error.closed'), reread: true }
    case 'decision.arguments_changed':
      return { text: t('decisionRequest.error.argumentsChanged'), reread: true }
    case 'decision.target_changed':
      return { text: t('decisionRequest.error.targetChanged'), reread: true }
    case 'decision.terms_changed':
      return {
        text: t('decisionRequest.error.termsChanged', { changes: errParam(error, 'changes') ?? '' }),
        reread: true,
      }
    case 'decision.not_found':
      return { text: t('decisionRequest.missing'), reread: false }
    case 'decision.person_only':
      return { text: t('decisionRequest.error.personOnly'), reread: false }
    case 'decision.other_not_admitted':
      return { text: t('decisionRequest.error.otherNotAdmitted'), reread: true }
    case 'decision.other_invalid':
      return {
        text: t('decisionRequest.error.otherInvalid', {
          limit: (error as ApiError).params?.limit ?? '',
        }),
        reread: false,
      }
    case 'decision.label_unknown':
    case 'decision.params_not_asked':
    case 'decision.answer_one':
      return { text: t('decisionRequest.error.notAnOption'), reread: true }
    default:
      return { text: errMessage(error), reread: false }
  }
}

function useWhen() {
  const { i18n } = useTranslation()
  return (iso: string) =>
    new Date(iso).toLocaleString(i18n.language, {
      day: 'numeric',
      month: 'short',
      hour: '2-digit',
      minute: '2-digit',
    })
}

function FieldValue({ f }: { f: Field }) {
  const { t } = useTranslation()
  if (f.objects.length === 0) return <Said pieces={f.said} />
  return (
    <ul>
      {f.objects.map((o) => {
        const wait = o.wait
        return (
          <li key={o.id}>
            {wait ? (
              <>
                <Worded
                  say={(m) => t(`waits.sentence.${wait.type}`, m)}
                  theirs={{ successor: wait.successor_title, predecessor: wait.predecessor_title }}
                />{' '}
                <WaitWhy wait={wait} />
              </>
            ) : o.said.length > 0 ? (
              <Said pieces={o.said} />
            ) : (
              <em>{t('decisionRequest.gone')}</em>
            )}{' '}
            <span className="hint">{o.id.slice(0, 8)}</span>
          </li>
        )
      })}
    </ul>
  )
}

/** The control of an argument the person may change. A closed set is
 *  picked by what each value does, not typed. */
function FieldInput({
  id,
  f,
  value,
  disabled,
  onEdit,
}: {
  id: string
  f: Field
  value: string
  disabled: boolean
  onEdit: (value: string) => void
}) {
  if (f.choices.length === 0) {
    return <input id={id} value={value} disabled={disabled} onChange={(e) => onEdit(e.target.value)} />
  }
  return (
    <select id={id} value={value} disabled={disabled} onChange={(e) => onEdit(e.target.value)}>
      {f.raw === null && <option value="">{f.value ?? ''}</option>}
      {f.choices.map((c) => (
        <option key={c.value} value={c.value}>
          {c.label}
        </option>
      ))}
    </select>
  )
}

function ActFields({
  option,
  edits,
  disabled,
  onEdit,
}: {
  option: Option
  edits: Record<string, string>
  disabled: boolean
  onEdit: (name: string, value: string) => void
}) {
  const { t } = useTranslation()
  const act = option.act
  if (!act) return null
  return (
    <div className="decisionrequest__act">
      <p className="hint">{t('decisionRequest.act', { summary: act.summary })}</p>
      {act.fields.length === 0 ? (
        <p className="hint">{t('decisionRequest.noArguments')}</p>
      ) : (
        <dl className="decisionrequest__fields">
          {act.fields.map((f) =>
            f.editable ? (
              <div key={f.name} className="decisionrequest__field">
                <dt>
                  <label htmlFor={`${option.key}-${f.name}`}>{f.label}</label>
                </dt>
                <dd>
                  <FieldInput
                    id={`${option.key}-${f.name}`}
                    f={f}
                    value={edits[f.name] ?? f.raw ?? ''}
                    disabled={disabled}
                    onEdit={(v) => onEdit(f.name, v)}
                  />
                </dd>
              </div>
            ) : (
              <div key={f.name} className="decisionrequest__field">
                <dt>{f.label}</dt>
                <dd>
                  <FieldValue f={f} />
                </dd>
              </div>
            ),
          )}
        </dl>
      )}
    </div>
  )
}

type OptionText = { key: string; label: string; consequence: string; kind: 'answer' | 'act' }

/** The request's text as the person reads it: the context, the question,
 *  and each option by its label with its consequence, the recommended one
 *  marked with why. ``control`` draws what goes with each option: the
 *  button that answers with it, or nothing for a reader who does not. */
export function QuestionText<O extends OptionText>({
  id,
  context,
  question,
  options,
  recommended,
  recommendation,
  control,
  records = false,
  children,
}: {
  id: string
  context: string
  question: string
  options: O[]
  recommended: string
  recommendation: string
  control: (o: O, recommended: boolean) => ReactNode
  /** Say on each option that carries no act that picking it records the
   *  answer and changes nothing: an agent's option can promise what only an
   *  act does (docs/adr/0129). */
  records?: boolean
  children?: ReactNode
}) {
  const { t } = useTranslation()
  return (
    <>
      <p className="decisionrequest__context">
        <Written text={context} />
      </p>
      <h3 id={`decision-${id}`} className="decisionrequest__question">
        <Written text={question} />
      </h3>
      {children}
      <ul className="decisionrequest__options" aria-label={t('decisionRequest.options')}>
        {options.map((o) => {
          const isRecommended = o.label === recommended
          return (
            <li
              key={o.key}
              className={
                isRecommended
                  ? 'decisionrequest__option decisionrequest__option--recommended'
                  : 'decisionrequest__option'
              }
            >
              {control(o, isRecommended)}
              {isRecommended && (
                <span className="decisionrequest__recommended">{t('decisionRequest.recommended')}</span>
              )}
              <p className="decisionrequest__consequence">
                <Written text={o.consequence} />
              </p>
              {records && o.kind === 'answer' && (
                <p className="hint">{t('decisionRequest.recordsOnly')}</p>
              )}
              {isRecommended && recommendation && (
                <p className="hint">
                  <Worded
                    say={(m) => t('decisionRequest.recommendation', m)}
                    theirs={{ why: recommendation }}
                  />
                </p>
              )}
            </li>
          )
        })}
      </ul>
    </>
  )
}

// The editable arguments the person changed, and only those: a field left
// as proposed is not sent, so the act runs with the value it was proposed
// with rather than with its text rendering. A field emptied is no value.
function changedParams(option: Option, edits: Record<string, string>): Record<string, unknown> | null {
  const out: Record<string, unknown> = {}
  for (const f of option.act?.fields ?? []) {
    if (!f.editable || !(f.name in edits)) continue
    const v = edits[f.name].trim()
    if (v === (f.raw ?? '')) continue
    out[f.name] = v === '' ? null : v
  }
  return Object.keys(out).length > 0 ? out : null
}

export function DecisionRequest({
  decision,
  onAnswered,
  onReread,
}: {
  decision: Decision
  onAnswered?: (d: Decision) => void
  /** A refusal brought back a newer version, still open: a parent that
   *  draws the request too (Oggi's row) reads it again. Not told of one no
   *  longer open, whose row would go and take the refusal's words along. */
  onReread?: () => void
}) {
  const { t } = useTranslation()
  const when = useWhen()
  // The request as last read: the parent's until a refusal or an answer
  // brings back a newer one, which is then the one shown.
  const [fresh, setD] = useState<Decision | null>(null)
  const d = fresh !== null && fresh.id === decision.id ? fresh : decision
  const [edits, setEdits] = useState<Record<string, Record<string, string>>>({})
  const [other, setOther] = useState('')
  const [busy, setBusy] = useState(false)
  const [notice, setNotice] = useState<string | null>(null)

  async function send(
    body:
      | { key: string; params: Record<string, unknown> | null; terms?: Record<string, string> }
      | { other: string },
  ) {
    setBusy(true)
    setNotice(null)
    const { data, error } = await api.POST('/decisions/answer', {
      params: { header: workspaceHeader() },
      body: { decision_id: d.id, digest: d.digest, ...body },
    })
    if (error) {
      const r = refusal(t, error)
      setNotice(r.text)
      if (r.reread) {
        const fresh = await fetchDecision(d.id)
        if (fresh.state === 'ready') {
          setD(fresh.decision)
          setEdits({})
          if (fresh.decision.status === 'open') onReread?.()
        }
      }
      setBusy(false)
      return
    }
    setBusy(false)
    setD(data)
    onAnswered?.(data)
  }

  function onOther(e: FormEvent) {
    e.preventDefault()
    const words = other.trim()
    if (words) void send({ other: words })
  }

  const open = d.status === 'open'
  return (
    <article className="decisionrequest" aria-labelledby={`decision-${d.id}`}>
      <QuestionText
        id={d.id}
        context={d.context}
        question={d.question}
        options={d.options}
        recommended={d.recommended}
        recommendation={d.recommendation}
        records={d.subject === 'escalation'}
        control={(o, isRecommended) => (
          <>
            {open ? (
              <button
                type="button"
                className={isRecommended ? 'btn btn--primary' : 'btn'}
                disabled={busy}
                onClick={() =>
                  void send({
                    key: o.key,
                    params: changedParams(o, edits[o.key] ?? {}),
                    terms: o.act?.terms,
                  })
                }
              >
                {o.label}
              </button>
            ) : (
              <strong>{o.label}</strong>
            )}
            <ActFields
              option={o}
              edits={edits[o.key] ?? {}}
              disabled={!open || busy}
              onEdit={(name, value) =>
                setEdits((all) => ({ ...all, [o.key]: { ...(all[o.key] ?? {}), [name]: value } }))
              }
            />
          </>
        )}
      >
        <p className="hint">
          <span className="chip">{statusText(t, d.status)}</span>{' '}
          <DecisionAsker d={d} />
          {d.expires_at && <> · {t('decisionRequest.expires', { when: when(d.expires_at) })}</>}
        </p>
        {d.task && (
          <p>
            <DecisionTask d={d} />
          </p>
        )}
        {d.answer && (
          <p className="decisionrequest__answer" data-testid="decision-answer">
            <Worded
              say={(m) =>
                t('decisionRequest.answered', {
                  ...m,
                  via: viaText(t, d.answer?.via),
                  channel: channelText(t, d.answer?.channel),
                })
              }
              theirs={{ answer: d.answer.label ?? '' }}
            />
          </p>
        )}
        {notice && (
          <p className="error" role="alert">
            {notice}
          </p>
        )}
      </QuestionText>
      {open && d.admits_other && (
        <form className="decisionrequest__other" onSubmit={onOther}>
          <label>
            {t('decisionRequest.other')}
            <textarea
              rows={2}
              value={other}
              disabled={busy}
              placeholder={t('decisionRequest.otherHint')}
              onChange={(e) => setOther(e.target.value)}
            />
          </label>
          <button type="submit" className="btn" disabled={busy || other.trim() === ''}>
            {t('decisionRequest.otherSubmit')}
          </button>
        </form>
      )}
    </article>
  )
}
