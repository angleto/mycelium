import { useEffect, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { api, errMessage, workspaceHeader } from '../api/client'
import { fmtDateTime } from '../lib/tz'
import type { components } from '../shared'

// The record of a task's checks (docs/adr/0103): every move that took the
// task out of a checking station, with who checked it, which model, whose
// work it was, what was run and with which exit code, why a failed check
// failed, what it cost, and whether the work it closed came back. Read-only:
// a check is recorded by the move that ends it, never written from here.

type Check = components['schemas']['CheckOut']

export function TaskChecks({ taskId, version }: { taskId: string; version: number }) {
  const { t } = useTranslation()
  const [rows, setRows] = useState<Check[] | null>(null)
  const [err, setErr] = useState<string | null>(null)

  // ``version`` reloads the record when the task moves: a move out of the
  // station is what writes a row.
  useEffect(() => {
    let live = true
    void api
      .GET('/tasks/checks', {
        params: { header: workspaceHeader(), query: { task_id: taskId } },
      })
      .then(({ data, error }) => {
        if (!live) return
        if (error) setErr(errMessage(error))
        else {
          setErr(null)
          setRows(data ?? [])
        }
      })
    return () => {
      live = false
    }
  }, [taskId, version])

  if (err) return <p className="error">{err}</p>
  if (rows === null || rows.length === 0) return null
  return (
    <section className="taskchecks">
      <h2>{t('checks.title')}</h2>
      <p className="hint">{t('checks.hint')}</p>
      <table className="table">
        <thead>
          <tr>
            <th>{t('checks.when')}</th>
            <th>{t('checks.outcome')}</th>
            <th>{t('checks.checker')}</th>
            <th>{t('checks.authors')}</th>
            <th>{t('checks.evidence')}</th>
            <th>{t('checks.cost')}</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((c) => (
            <tr key={c.id} data-testid="check-row">
              <td>
                {fmtDateTime(c.recorded_at)}
                <div className="hint">{t('checks.round', { round: c.work_round })}</div>
              </td>
              <td>
                {t(`checks.outcomes.${c.outcome}`, { defaultValue: c.outcome })}
                {c.cause && (
                  <div className="hint">
                    {t(`checks.causes.${c.cause}`, { defaultValue: c.cause })}
                  </div>
                )}
                {c.reopened_at && (
                  <div className="badge badge--warn" data-testid="check-reopened">
                    {t('checks.reopened', { when: fmtDateTime(c.reopened_at) })}
                  </div>
                )}
              </td>
              <td>
                {t(`checks.class.${c.checker_class}`, {
                  defaultValue: c.checker_class,
                })}
                {(c.model || c.provider) && (
                  <div className="hint">{[c.provider, c.model].filter(Boolean).join(' / ')}</div>
                )}
              </td>
              <td>
                {c.author_models.length > 0
                  ? c.author_models.join(', ')
                  : t('checks.authorsCount', {
                      count: c.author_worker_ids.length,
                    })}
              </td>
              <td>
                {c.sha && <code>{c.sha.slice(0, 12)}</code>}
                {c.commands.length > 0 && (
                  <ul className="taskchecks__commands">
                    {c.commands.map((cmd, i) => (
                      <li key={i}>
                        <code>{String(cmd.command ?? '')}</code>{' '}
                        <span className={Number(cmd.exit_code) === 0 ? 'ok' : 'error'}>
                          {t('checks.exit', { code: cmd.exit_code })}
                        </span>
                        {cmd.checked_count != null && (
                          <>
                            {' '}
                            <span className={cmd.checked_count === 0 ? 'error' : undefined}>
                              {t('checks.checked', { count: cmd.checked_count })}
                            </span>
                          </>
                        )}
                      </li>
                    ))}
                  </ul>
                )}
              </td>
              <td>
                {[
                  c.cost_tokens != null ? t('checks.tokens', { n: c.cost_tokens }) : null,
                  c.cost_credits != null ? t('checks.credits', { n: c.cost_credits }) : null,
                  c.held_seconds != null
                    ? t('checks.held', {
                        minutes: Math.round(c.held_seconds / 60),
                      })
                    : null,
                ]
                  .filter(Boolean)
                  .join(' · ')}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </section>
  )
}
