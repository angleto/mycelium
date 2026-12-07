import { useEffect, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { api, errMessage, workspaceHeader } from '../api/client'
import type { components } from '../shared'

// How many defects escape the check, per configuration of the check
// (docs/adr/0103): of the work each configuration closed, the share that
// was reopened afterwards. A configuration is who checked, with which model
// and provider, and whether that model is one the work was written with.
// A reopen is the only escape counted; a defect fixed under another task
// does not show here.

type Rate = components['schemas']['EscapeRateOut']

export function EscapeRates() {
  const { t } = useTranslation()
  const [rows, setRows] = useState<Rate[] | null>(null)
  const [err, setErr] = useState<string | null>(null)

  useEffect(() => {
    let live = true
    void api
      .GET('/tasks/escape-rates', {
        params: { header: workspaceHeader(), query: {} },
      })
      .then(({ data, error }) => {
        if (!live) return
        if (error) setErr(errMessage(error))
        else setRows(data ?? [])
      })
    return () => {
      live = false
    }
  }, [])

  return (
    <section className="escaperates">
      <h2>{t('escapes.title')}</h2>
      <p className="hint">{t('escapes.hint')}</p>
      {err && <p className="error">{err}</p>}
      {rows !== null && rows.length === 0 && <p className="hint">{t('escapes.none')}</p>}
      {rows !== null && rows.length > 0 && (
        <table className="table">
          <thead>
            <tr>
              <th>{t('escapes.checker')}</th>
              <th>{t('escapes.model')}</th>
              <th>{t('escapes.sameModel')}</th>
              <th>{t('escapes.closed')}</th>
              <th>{t('escapes.reopened')}</th>
              <th>{t('escapes.rate')}</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((r, i) => (
              <tr key={i} data-testid="escape-row">
                <td>
                  {t(`checks.class.${r.checker_class}`, {
                    defaultValue: r.checker_class,
                  })}
                </td>
                <td>{[r.provider, r.model].filter(Boolean).join(' / ') || '–'}</td>
                <td>
                  {r.same_model == null
                    ? t('escapes.undeclared')
                    : r.same_model
                      ? t('escapes.yes')
                      : t('escapes.no')}
                </td>
                <td>{r.closed}</td>
                <td>{r.reopened}</td>
                <td>{r.rate == null ? '–' : `${Math.round(r.rate * 1000) / 10}%`}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </section>
  )
}
