import { useCallback, useEffect, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { Link } from 'react-router-dom'
import { type MethodDiff, methodsApi } from '../lib/methods'

// What a release of a person's methods changes against the one they have, and
// the button that approves it. Approving names what is on this screen: the
// digest of the release and the activation it was compared with.
export function MethodReleaseDiff({
  releaseId,
  onApproved,
}: {
  releaseId: string
  onApproved: () => void
}) {
  const { t } = useTranslation()
  const [shown, setShown] = useState<MethodDiff | null>(null)
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState<string | null>(null)

  const load = useCallback(
    async (cursor?: string) => {
      const next = await methodsApi.diff(releaseId, cursor)
      // The findings come with the first page and with no other.
      setShown((had) => (cursor && had ? { ...had, ...next, findings: had.findings, files: [...had.files, ...next.files] } : next))
    },
    [releaseId],
  )

  useEffect(() => {
    let live = true
    void (async () => {
      try {
        const first = await methodsApi.diff(releaseId)
        if (live) setShown(first)
      } catch (e) {
        if (live) setErr(e instanceof Error ? e.message : String(e))
      }
    })()
    return () => {
      live = false
    }
  }, [releaseId])

  async function run(work: () => Promise<void>) {
    setBusy(true)
    setErr(null)
    try {
      await work()
    } catch (e) {
      setErr(e instanceof Error ? e.message : String(e))
    } finally {
      setBusy(false)
    }
  }

  if (!shown) {
    return err ? (
      <p className="err" role="alert">
        {err}
      </p>
    ) : (
      <p className="hint">{t('common.loading')}</p>
    )
  }
  const active = shown.against?.id === shown.release.id
  return (
    <div className="methods__diff">
      <p>
        {shown.against
          ? t('methods.diff.against', { version: shown.against.version })
          : t('methods.diff.first')}{' '}
        {t('methods.diff.counts', {
          count: shown.files_changed,
          executables: shown.executables_changed,
        })}
      </p>

      {shown.context_budget && (
        <section className="methods__budget" aria-label={t('methods.diff.budgetTitle')}>
          <h4>{t('methods.diff.budgetTitle')}</h4>
          <p>
            {t('methods.diff.budgetStartup', {
              baseline: shown.context_budget.baseline?.startup_total_chars ?? 0,
              candidate: shown.context_budget.candidate.startup_total_chars,
              delta:
                shown.context_budget.startup_delta_chars >= 0
                  ? `+${shown.context_budget.startup_delta_chars}`
                  : `${shown.context_budget.startup_delta_chars}`,
              ceiling: shown.context_budget.startup_ceiling_chars,
              server: shown.context_budget.server_startup_chars,
            })}
          </p>
          <p>
            {t('methods.diff.budgetEvent', {
              event: shown.context_budget.candidate.worst_event.event,
              baseline: shown.context_budget.baseline?.worst_event.max_chars ?? 0,
              candidate: shown.context_budget.candidate.worst_event.max_chars,
              delta:
                shown.context_budget.worst_event_delta_chars >= 0
                  ? `+${shown.context_budget.worst_event_delta_chars}`
                  : `${shown.context_budget.worst_event_delta_chars}`,
              ceiling: shown.context_budget.event_ceiling_chars,
            })}
          </p>
          <p className="muted">
            {t('methods.diff.budgetTrigger', {
              tags:
                shown.context_budget.candidate.worst_event.tags.join(', ') || 'none',
            })}
          </p>
          {shown.context_budget.exceeds_ceiling && (
            <p className="err" role="alert">
              {t('methods.diff.budgetExceeded')}
            </p>
          )}
        </section>
      )}

      {shown.secret_examples > 0 && (
        <>
          <h4>
            {t('methods.secrets.title', {
              count: shown.secret_examples,
              fresh: shown.secret_examples_new,
            })}
          </h4>
          <p className="muted">{t('methods.secrets.help')}</p>
          <ul className="ext__list" aria-label={t('methods.secrets.list')}>
            {shown.findings.map((f, i) => (
              <li key={`${f.path}:${f.line ?? ''}:${i}`}>
                {f.new && <strong>{t('methods.secrets.new')}</strong>}
                <code>{f.line === null ? f.path : `${f.path}:${f.line}`}</code>
                <span className="muted">
                  {f.kind ? t(`methods.secrets.kind.${f.kind}`) : t('methods.secrets.nothing')}
                </span>
                {f.text && <code>{f.text}</code>}
              </li>
            ))}
          </ul>
        </>
      )}
      <p className="hint">{t('methods.secrets.unseen')}</p>

      {shown.units && shown.units.length > 0 && (
        <section className="methods__units" aria-label={t('methods.diff.unitsTitle')}>
          <h4>{t('methods.diff.unitsTitle', { count: shown.units.length })}</h4>
          <ul className="methods__unitlist">
            {shown.units.map((u) => (
              <li key={u.id} className="methods__unititem">
                <div className="methods__unithead">
                  <span className="muted">{t(`methods.diff.change.${u.change}`)}</span>
                  <strong>{u.name}</strong>
                  {u.group && <span className="muted">{u.group}</span>}
                </div>
                {u.before_text && (
                  <pre className="methods__unittext methods__unittext--before">
                    {u.before_text}
                  </pre>
                )}
                {u.after_text && (
                  <pre className="methods__unittext methods__unittext--after">
                    {u.after_text}
                  </pre>
                )}
              </li>
            ))}
          </ul>
        </section>
      )}

      <ul className="ext__list" aria-label={t('methods.diff.files')}>
        {shown.files.map((f) => (
          <li key={f.path}>
            <span className="muted">{t(`methods.diff.change.${f.change}`)}</span>
            <code>{f.path}</code>
            {f.executable && <strong>{t('methods.diff.executable')}</strong>}
            {f.note_id && (
              <Link to={`/notes/${f.note_id}`}>
                {t('methods.diff.fromNote', { count: (f.parts ?? []).length })}
              </Link>
            )}
          </li>
        ))}
      </ul>
      {shown.next_cursor && (
        <button
          type="button"
          className="btn--ghost"
          disabled={busy}
          onClick={() => void run(() => load(shown.next_cursor ?? undefined))}
        >
          {t('methods.diff.more')}
        </button>
      )}

      <p className="ext__checksum">
        {t('methods.digest')} {shown.release.manifest_sha256}
      </p>
      {!active && !shown.release.emptied_at && (
        <button
          type="button"
          disabled={busy || shown.next_cursor !== null}
          title={shown.next_cursor ? t('methods.approveAfterAll') : undefined}
          onClick={() =>
            void run(async () => {
              await methodsApi.activate(shown)
              onApproved()
            })
          }
        >
          {t('methods.approve')}
        </button>
      )}
      {err && (
        <p className="err" role="alert">
          {err}
        </p>
      )}
    </div>
  )
}
