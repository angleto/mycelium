import { useEffect, useState, type FormEvent } from 'react'
import { useTranslation } from 'react-i18next'
import { api, errMessage, workspaceHeader } from '../api/client'
import type { components } from '../shared'

// Settings -> Connections -> Workspace webhooks (docs/adr/0089).
//
// An owner points an automation tool (Zapier, n8n, IFTTT) or any HTTPS
// receiver at the task and note events of the workspace, optionally of some
// projects only. The signing secret is shown once; the URL is never shown
// again beyond scheme and host, because it can carry a key.

type Endpoint = components['schemas']['WebhookEndpointOut']
type EndpointCreated = components['schemas']['WebhookEndpointCreateOut']
type Tag = components['schemas']['TagOut']

function thrownMessage(e: unknown): string {
  return e instanceof Error ? e.message : String(e)
}

export function WorkspaceWebhooks() {
  const { t } = useTranslation()
  const [rows, setRows] = useState<Endpoint[]>([])
  const [eventTypes, setEventTypes] = useState<string[]>([])
  const [projects, setProjects] = useState<Tag[]>([])
  const [loading, setLoading] = useState(true)
  const [err, setErr] = useState<string | null>(null)
  const [tick, setTick] = useState(0)

  const [showForm, setShowForm] = useState(false)
  const [name, setName] = useState('')
  const [url, setUrl] = useState('')
  const [events, setEvents] = useState<string[]>([])
  const [onlyProjects, setOnlyProjects] = useState<string[]>([])

  const [created, setCreated] = useState<EndpointCreated | null>(null)
  const [copied, setCopied] = useState(false)

  useEffect(() => {
    let active = true
    void (async () => {
      const h = workspaceHeader()
      try {
        const [list, types, tags] = await Promise.all([
          api.GET('/webhook-endpoints', { params: { header: h } }),
          api.GET('/webhook-endpoints/event-types', { params: { header: h } }),
          api.GET('/tags', { params: { header: h, query: { kind: 'project' } } }),
        ])
        if (!active) return
        if (list.error) setErr(errMessage(list.error))
        else setRows(list.data ?? [])
        if (!types.error) setEventTypes(types.data ?? [])
        if (!tags.error) setProjects(tags.data ?? [])
      } catch (e) {
        // A request that got no answer rejects instead of returning an error.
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

  function toggle(list: string[], value: string): string[] {
    return list.includes(value) ? list.filter((x) => x !== value) : [...list, value]
  }

  function projectNames(ids: string[]): string {
    if (ids.length === 0) return t('workspaceWebhooks.allProjects')
    return ids.map((id) => projects.find((p) => p.id === id)?.name ?? id).join(', ')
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

  async function onCreate(e: FormEvent) {
    e.preventDefault()
    setErr(null)
    const res = await settle(
      api.POST('/webhook-endpoints', {
        params: { header: workspaceHeader() },
        body: { name, url, event_types: events, project_tag_ids: onlyProjects },
      }),
    )
    if (!res) return
    if (res.error) {
      setErr(errMessage(res.error))
      return
    }
    setCreated(res.data ?? null)
    setShowForm(false)
    setName('')
    setUrl('')
    setEvents([])
    setOnlyProjects([])
    reload()
  }

  async function onRotate(id: string) {
    if (!window.confirm(t('webhooks.rotateConfirm'))) return
    setErr(null)
    const res = await settle(
      api.POST('/webhook-endpoints/{endpoint_id}/rotate-secret', {
        params: { header: workspaceHeader(), path: { endpoint_id: id } },
      }),
    )
    if (!res) return
    if (res.error) {
      setErr(errMessage(res.error))
      return
    }
    setCreated(res.data ?? null)
    reload()
  }

  async function onDelete(id: string, hard: boolean) {
    if (!window.confirm(t(hard ? 'webhooks.purgeConfirm' : 'webhooks.revokeConfirm'))) return
    setErr(null)
    const res = await settle(
      api.DELETE('/webhook-endpoints/{endpoint_id}', {
        params: { header: workspaceHeader(), path: { endpoint_id: id }, query: { hard } },
      }),
    )
    if (!res) return
    if (res.error) {
      setErr(errMessage(res.error))
      return
    }
    reload()
  }

  async function copy(text: string) {
    try {
      await navigator.clipboard.writeText(text)
      setCopied(true)
      window.setTimeout(() => setCopied(false), 2000)
    } catch {
      // No clipboard: the secret is on the screen to be copied by hand.
    }
  }

  return (
    <section className="card card--wide">
      <h2>{t('workspaceWebhooks.title')}</h2>
      <p>{t('workspaceWebhooks.intro')}</p>
      <p className="hint">{t('workspaceWebhooks.howTo')}</p>
      {err && <p className="err">{err}</p>}
      {loading && <p>{t('home.loading')}</p>}

      {created && (
        <div className="field">
          <p className="err">{t('webhooks.secretWarning')}</p>
          <textarea
            readOnly
            aria-label={t('workspaceWebhooks.secretLabel')}
            value={created.secret}
            rows={2}
            onFocus={(e) => e.currentTarget.select()}
            className="ingest__key"
          />
          <div className="row">
            <button type="button" className="btn--sm" onClick={() => void copy(created.secret)}>
              {copied ? t('aiAssistants.copied') : t('webhooks.copy')}
            </button>
            <button type="button" className="btn--sm btn--ghost" onClick={() => setCreated(null)}>
              {t('webhooks.dismiss')}
            </button>
          </div>
        </div>
      )}

      {!loading && rows.length === 0 && !created && (
        <p className="muted">{t('webhooks.empty')}</p>
      )}

      {rows.length > 0 && (
        <ul className="list">
          {rows.map((e) => (
            <li key={e.id}>
              <strong>{e.name}</strong> <code>{e.url_hint}</code>{' '}
              <span className="muted">
                {e.event_types.length > 0 ? e.event_types.join(', ') : t('webhooks.allEvents')} ·{' '}
                {projectNames(e.project_tag_ids)}
              </span>{' '}
              {e.revoked_at ? (
                <>
                  <em>({t('webhooks.revoked')})</em>{' '}
                  <button
                    type="button"
                    className="btn--sm btn--danger"
                    onClick={() => void onDelete(e.id, true)}
                  >
                    {t('webhooks.delete')}
                  </button>
                </>
              ) : (
                <>
                  <button type="button" className="btn--sm" onClick={() => void onRotate(e.id)}>
                    {t('webhooks.rotate')}
                  </button>{' '}
                  <button
                    type="button"
                    className="btn--sm btn--danger"
                    onClick={() => void onDelete(e.id, false)}
                  >
                    {t('webhooks.revoke')}
                  </button>
                </>
              )}
            </li>
          ))}
        </ul>
      )}

      {!showForm && (
        <button type="button" className="btn--sm" onClick={() => setShowForm(true)}>
          {t('webhooks.add')}
        </button>
      )}

      {showForm && (
        <form onSubmit={(e) => void onCreate(e)}>
          <label>
            {t('webhooks.name')}
            <input
              required
              maxLength={120}
              value={name}
              onChange={(e) => setName(e.target.value)}
            />
          </label>
          <label>
            {t('webhooks.url')}
            <input
              required
              type="url"
              maxLength={2048}
              value={url}
              placeholder="https://hooks.zapier.com/hooks/catch/…"
              onChange={(e) => setUrl(e.target.value)}
            />
          </label>
          <fieldset className="field">
            <legend>{t('webhooks.events')}</legend>
            <p className="hint">{t('webhooks.eventsHint')}</p>
            {eventTypes.map((ev) => (
              <label key={ev} className="row">
                <input
                  type="checkbox"
                  checked={events.includes(ev)}
                  onChange={() => setEvents((cur) => toggle(cur, ev))}
                />
                <code>{ev}</code>
              </label>
            ))}
          </fieldset>
          <fieldset className="field">
            <legend>{t('workspaceWebhooks.projects')}</legend>
            <p className="hint">{t('workspaceWebhooks.projectsHint')}</p>
            {projects.map((p) => (
              <label key={p.id} className="row">
                <input
                  type="checkbox"
                  checked={onlyProjects.includes(p.id)}
                  onChange={() => setOnlyProjects((cur) => toggle(cur, p.id))}
                />
                {p.name}
              </label>
            ))}
          </fieldset>
          <button type="submit" className="btn--sm">
            {t('webhooks.confirmAdd')}
          </button>{' '}
          <button type="button" className="btn--sm btn--ghost" onClick={() => setShowForm(false)}>
            {t('webhooks.cancel')}
          </button>
        </form>
      )}
    </section>
  )
}
