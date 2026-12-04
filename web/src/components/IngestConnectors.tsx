import { useEffect, useState, type FormEvent } from 'react'
import { useTranslation } from 'react-i18next'
import { api, errMessage, workspaceHeader } from '../api/client'
import type { components } from '../shared'
import { ingestEndpointUrl } from '../lib/ingest'
import { IngestOAuthGrants } from './IngestOAuthGrants'

// Settings -> Connections -> Inbound connectors (docs/adr/0086).
//
// A connector is how an external system (a Zapier zap, a script) sends notes
// and tasks into this workspace with a key of its own. It writes as the person
// who creates it. The key is shown once, at create and at rotate; the list only
// ever shows its non-secret prefix.

type Connector = components['schemas']['IngestConnectorOut']
type ConnectorCreated = components['schemas']['IngestConnectorCreateOut']
type Kind = components['schemas']['IngestKind']
type Tag = components['schemas']['TagOut']

const KINDS: Kind[] = ['note', 'task']

function thrownMessage(e: unknown): string {
  return e instanceof Error ? e.message : String(e)
}

export function IngestConnectors() {
  const { t } = useTranslation()
  const [rows, setRows] = useState<Connector[]>([])
  const [projects, setProjects] = useState<Tag[]>([])
  const [loading, setLoading] = useState(true)
  const [err, setErr] = useState<string | null>(null)
  const [tick, setTick] = useState(0)

  const [showForm, setShowForm] = useState(false)
  const [name, setName] = useState('')
  const [source, setSource] = useState('zapier')
  const [kinds, setKinds] = useState<Kind[]>(['note'])
  const [project, setProject] = useState('')

  // Held in state only after a create or a rotate; never persisted.
  const [created, setCreated] = useState<ConnectorCreated | null>(null)
  const [copied, setCopied] = useState<string | null>(null)
  const endpoint = ingestEndpointUrl(window.location.origin)

  useEffect(() => {
    let active = true
    void (async () => {
      const h = workspaceHeader()
      try {
        const [list, tags] = await Promise.all([
          api.GET('/ingest-connectors', { params: { header: h } }),
          api.GET('/tags', { params: { header: h, query: { kind: 'project' } } }),
        ])
        if (!active) return
        if (list.error) {
          setErr(errMessage(list.error))
        } else {
          setRows(list.data ?? [])
        }
        if (!tags.error) setProjects(tags.data ?? [])
      } catch (e) {
        // A request that never got an answer (network down, server gone)
        // rejects instead of returning an error body: say so, do not spin.
        if (active) setErr(thrownMessage(e))
      } finally {
        if (active) setLoading(false)
      }
    })()
    return () => {
      active = false
    }
  }, [tick])

  function reload() {
    setErr(null)
    setTick((n) => n + 1)
  }

  function toggleKind(k: Kind) {
    setKinds((cur) => (cur.includes(k) ? cur.filter((x) => x !== k) : [...cur, k]))
  }

  function projectName(id: string | null | undefined): string {
    if (!id) return t('ingestConnectors.noProject')
    return projects.find((p) => p.id === id)?.name ?? id
  }

  async function onCreate(e: FormEvent) {
    e.preventDefault()
    setErr(null)
    const body: components['schemas']['IngestConnectorCreateIn'] = {
      name,
      source,
      accepted_kinds: kinds,
      default_project_tag_id: project || null,
    }
    const res = await settle(
      api.POST('/ingest-connectors', { params: { header: workspaceHeader() }, body }),
    )
    if (!res) return
    const { data, error } = res
    if (error) {
      setErr(errMessage(error))
      return
    }
    setCreated(data ?? null)
    setShowForm(false)
    setName('')
    setKinds(['note'])
    setProject('')
    reload()
  }

  async function onRotate(id: string) {
    if (!window.confirm(t('ingestConnectors.rotateConfirm'))) return
    setErr(null)
    const res = await settle(
      api.POST('/ingest-connectors/{connector_id}/rotate', {
        params: { header: workspaceHeader(), path: { connector_id: id } },
      }),
    )
    if (!res) return
    const { data, error } = res
    if (error) {
      setErr(errMessage(error))
      return
    }
    setCreated(data ?? null)
    reload()
  }

  async function onRevoke(id: string) {
    if (!window.confirm(t('ingestConnectors.revokeConfirm'))) return
    setErr(null)
    const res = await settle(
      api.POST('/ingest-connectors/{connector_id}/revoke', {
        params: { header: workspaceHeader(), path: { connector_id: id } },
      }),
    )
    if (!res) return
    const { error } = res
    if (error) {
      setErr(errMessage(error))
      return
    }
    reload()
  }

  /** Awaits a request; one that never got an answer is shown, not thrown. */
  async function settle<T>(p: Promise<T>): Promise<T | null> {
    try {
      return await p
    } catch (e) {
      setErr(thrownMessage(e))
      return null
    }
  }

  async function copy(label: string, text: string) {
    try {
      await navigator.clipboard.writeText(text)
      setCopied(label)
      window.setTimeout(() => setCopied(null), 2000)
    } catch {
      // No clipboard: the value is on the screen to be copied by hand.
    }
  }

  return (
    <section className="card card--wide">
      <h2>{t('ingestConnectors.title')}</h2>
      <p>{t('ingestConnectors.intro')}</p>
      <div className="row aiconnector__row">
        <code className="aiconnector__url" aria-label={t('ingestConnectors.endpointLabel')}>
          {endpoint}
        </code>
        <button
          type="button"
          className="btn--ghost btn--sm"
          onClick={() => void copy('endpoint', endpoint)}
        >
          {copied === 'endpoint' ? t('aiAssistants.copied') : t('aiAssistants.copy')}
        </button>
      </div>
      <p className="hint">{t('ingestConnectors.howTo')}</p>
      {err && <p className="err">{err}</p>}
      {loading && <p>{t('home.loading')}</p>}

      {created && (
        <div className="field">
          <p className="err">{t('ingestConnectors.secretWarning')}</p>
          <textarea
            readOnly
            aria-label={t('ingestConnectors.keyLabel')}
            value={created.raw}
            rows={2}
            onFocus={(e) => e.currentTarget.select()}
            className="ingest__key"
          />
          <div className="row">
            <button type="button" className="btn--sm" onClick={() => void copy('key', created.raw)}>
              {copied === 'key' ? t('aiAssistants.copied') : t('ingestConnectors.copyKey')}
            </button>
            <button type="button" className="btn--sm btn--ghost" onClick={() => setCreated(null)}>
              {t('ingestConnectors.dismiss')}
            </button>
          </div>
        </div>
      )}

      {!loading && rows.length === 0 && !created && (
        <p className="muted">{t('ingestConnectors.empty')}</p>
      )}

      {rows.length > 0 && (
        <ul className="list">
          {rows.map((c) => (
            <li key={c.id}>
              <strong>{c.name}</strong> <span className="muted">({c.source})</span>{' '}
              <code>{c.prefix}</code>{' '}
              <span className="muted">
                {c.accepted_kinds.map((k) => t(`ingestConnectors.kind.${k}`)).join(', ')} →{' '}
                {projectName(c.default_project_tag_id)}
              </span>{' '}
              <span>
                {t('ingestConnectors.expiresAt')}: {new Date(c.expires_at).toLocaleDateString()}
              </span>{' '}
              {c.last_used_at && (
                <span className="muted">
                  | {t('ingestConnectors.lastUsedAt')}: {new Date(c.last_used_at).toLocaleString()}
                </span>
              )}{' '}
              {c.revoked_at ? (
                <em>({t('ingestConnectors.revoked')})</em>
              ) : (
                <>
                  <button type="button" className="btn--sm" onClick={() => void onRotate(c.id)}>
                    {t('ingestConnectors.rotate')}
                  </button>{' '}
                  <button
                    type="button"
                    className="btn--sm btn--danger"
                    onClick={() => void onRevoke(c.id)}
                  >
                    {t('ingestConnectors.revoke')}
                  </button>
                  <IngestOAuthGrants connectorId={c.id} />
                </>
              )}
            </li>
          ))}
        </ul>
      )}

      {!showForm && (
        <button type="button" className="btn--sm" onClick={() => setShowForm(true)}>
          {t('ingestConnectors.create')}
        </button>
      )}

      {showForm && (
        <form onSubmit={(e) => void onCreate(e)}>
          <label>
            {t('ingestConnectors.name')}
            <input required maxLength={120} value={name} onChange={(e) => setName(e.target.value)} />
          </label>
          <label>
            {t('ingestConnectors.source')}
            <input
              required
              maxLength={64}
              value={source}
              onChange={(e) => setSource(e.target.value)}
            />
          </label>
          <fieldset className="field">
            <legend>{t('ingestConnectors.kinds')}</legend>
            {KINDS.map((k) => (
              <label key={k} className="row">
                <input type="checkbox" checked={kinds.includes(k)} onChange={() => toggleKind(k)} />
                {t(`ingestConnectors.kind.${k}`)}
              </label>
            ))}
          </fieldset>
          <label>
            {t('ingestConnectors.defaultProject')}
            <select value={project} onChange={(e) => setProject(e.target.value)}>
              <option value="">{t('ingestConnectors.noProject')}</option>
              {projects.map((p) => (
                <option key={p.id} value={p.id}>
                  {p.name}
                </option>
              ))}
            </select>
          </label>
          <p className="hint">{t('ingestConnectors.defaultProjectHint')}</p>
          <button type="submit" className="btn--sm" disabled={kinds.length === 0}>
            {t('ingestConnectors.confirmCreate')}
          </button>{' '}
          <button type="button" className="btn--sm btn--ghost" onClick={() => setShowForm(false)}>
            {t('ingestConnectors.cancel')}
          </button>
        </form>
      )}
    </section>
  )
}
