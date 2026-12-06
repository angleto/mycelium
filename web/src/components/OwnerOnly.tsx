import type { ReactNode } from 'react'
import { useTranslation } from 'react-i18next'
import { useReadsEconomics } from '../auth/useReadsEconomics'

/** A page of the owner's (billing, invoices: docs/adr/0100). Anyone else
 * gets a page that says so instead of the page's requests, which the
 * server would refuse one by one. Nothing renders while the membership
 * loads, so an owner never sees the refusal flash. */
export function OwnerOnly({ children }: { children: ReactNode }) {
  const { t } = useTranslation()
  const reads = useReadsEconomics()
  if (reads === null) return null
  if (!reads)
    return (
      <section className="card" aria-labelledby="owner-only-title">
        <h1 id="owner-only-title">{t('economics.ownerOnlyTitle')}</h1>
        <p className="hint">{t('economics.ownerOnlyBody')}</p>
      </section>
    )
  return <>{children}</>
}
