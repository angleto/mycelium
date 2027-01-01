import { type FormEvent, useCallback, useEffect, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { Link } from 'react-router-dom'
import { api, workspaceHeader } from '../api/client'
import { ConfirmDialog } from '../components/ConfirmDialog'
import { DeviceRequest } from '../components/DeviceRequest'
import { MethodReleaseDiff } from '../components/MethodReleaseDiff'
import {
  type ActiveMethods,
  type AgentSetupInfo,
  METHODS_KIT_CLIENT,
  type MethodMachine,
  type MethodNoteRole,
  type MethodRelease,
  type MethodsBudget,
  type MethodSourceView,
  methodsApi,
} from '../lib/methods'
import { fmtDateTime } from '../lib/tz'

type ProjectOpt = { id: string; name: string }
const HOSTS = ['claude_code', 'agy', 'codex', 'gemini_cli'] as const

// Settings -> Methods: 3 cohesive sections for zero-git handbooks:
// 1. Source & limits (project binding, explicit note roles, drift, build, budget)
// 2. Active release, candidates & history (compiled-unit diff + human approval)
// 3. Machines & kit (server kit setup + connected machines)
export function SettingsMethodsRoute() {
  const { t } = useTranslation()
  const [active, setActive] = useState<ActiveMethods | null>(null)
  const [releases, setReleases] = useState<MethodRelease[] | null>(null)
  const [cursor, setCursor] = useState<string | null>(null)
  const [machines, setMachines] = useState<MethodMachine[] | null>(null)
  const [source, setSource] = useState<MethodSourceView | null>(null)
  const [projects, setProjects] = useState<ProjectOpt[]>([])
  const [budget, setBudget] = useState<MethodsBudget | null>(null)
  const [startupCeiling, setStartupCeiling] = useState('')
  const [eventCeiling, setEventCeiling] = useState('')
  const [startupText, setStartupText] = useState('')
  const [selectedHost, setSelectedHost] = useState<string>('claude_code')
  const [setup, setSetup] = useState<AgentSetupInfo | null>(null)
  const [open, setOpen] = useState<string | null>(null)
  const [asked, setAsked] = useState<{ act: 'stop' } | { act: 'revoke'; of: MethodMachine } | null>(
    null,
  )
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)

  const load = useCallback(async () => {
    try {
      const [now, made, known, src, bdg, pj] = await Promise.all([
        methodsApi.active(),
        methodsApi.releases(),
        methodsApi.machines(),
        methodsApi.source().catch(() => null),
        methodsApi.budget().catch(() => null),
        api.GET('/projects', { params: { header: workspaceHeader() } }).catch(() => null),
      ])
      setActive(now)
      setReleases(made.items)
      setCursor(made.next_cursor)
      setMachines(known.machines)
      if (src) setSource(src)
      if (bdg) {
        setBudget(bdg)
        setStartupCeiling(String(bdg.startup_ceiling_chars))
        setEventCeiling(String(bdg.event_ceiling_chars))
        setStartupText(bdg.user_startup_override ?? '')
      }
      if (pj && pj.data) {
        setProjects(
          pj.data
            .map((p) => ({ id: p.id, name: p.name }))
            .sort((a, b) => a.name.localeCompare(b.name)),
        )
      }
    } catch (e) {
      setErr(e instanceof Error ? e.message : String(e))
    }
  }, [])

  useEffect(() => {
    void (async () => {
      await load()
    })()
  }, [load])

  useEffect(() => {
    let live = true
    void (async () => {
      try {
        const info = await methodsApi.agentSetup(selectedHost)
        if (live) setSetup(info)
      } catch {
        if (live) setSetup(null)
      }
    })()
    return () => {
      live = false
    }
  }, [selectedHost])

  async function run(work: () => Promise<unknown>, done?: string) {
    setBusy(true)
    setErr(null)
    setNotice(null)
    try {
      await work()
      setAsked(null)
      if (done) setNotice(done)
      await load()
    } catch (e) {
      setErr(e instanceof Error ? e.message : String(e))
    } finally {
      setBusy(false)
    }
  }

  async function more() {
    if (!cursor) return
    setBusy(true)
    try {
      const next = await methodsApi.releases(cursor)
      setReleases((had) => [...(had ?? []), ...next.items])
      setCursor(next.next_cursor)
    } catch (e) {
      setErr(e instanceof Error ? e.message : String(e))
    } finally {
      setBusy(false)
    }
  }

  async function onBuild() {
    setBusy(true)
    setErr(null)
    setNotice(null)
    try {
      const created = await methodsApi.build()
      setNotice(t('methods.source.built', { version: created.version }))
      await load()
      setOpen(created.id)
    } catch (e) {
      setErr(e instanceof Error ? e.message : String(e))
    } finally {
      setBusy(false)
    }
  }

  async function onSaveBudget(e: FormEvent) {
    e.preventDefault()
    const s = Number(startupCeiling)
    const ev = Number(eventCeiling)
    if (!Number.isFinite(s) || !Number.isFinite(ev)) return
    await run(async () => {
      await methodsApi.setBudget(s, ev)
      await methodsApi.setStartupText(startupText.trim() ? startupText : null)
    }, t('methods.budget.saved'))
  }

  const inUse = active?.release ?? null
  return (
    <>
      <section className="card">
        <h2>{t('methods.source.title')}</h2>
        <p className="muted">{t('methods.intro')}</p>
        {source?.personal_workspace && (
          <p className="err" role="alert">
            {t('methods.source.personalBlocked')}
          </p>
        )}
        <div className="methods__sourcebar">
          <label className="methods__sourcefield">
            <span>{t('methods.source.project')}</span>
            <select
              value={source?.project_id ?? ''}
              disabled={busy || Boolean(source?.personal_workspace)}
              onChange={(e) => {
                const pid = e.target.value
                if (pid) {
                  void run(() => methodsApi.setSource(pid), t('methods.source.projectSaved'))
                }
              }}
            >
              <option value="">{t('methods.source.chooseProject')}</option>
              {projects.map((p) => (
                <option key={p.id} value={p.id}>
                  {p.name}
                </option>
              ))}
            </select>
          </label>
          <button
            type="button"
            disabled={
              busy ||
              Boolean(source?.personal_workspace) ||
              !source?.project_id ||
              !source?.notes.some((n) => n.role !== null)
            }
            onClick={() => void onBuild()}
          >
            {t('methods.source.build')}
          </button>
        </div>

        {source?.project_id && (
          <>
            <p className="methods__drift">
              {source.notes_changed > 0
                ? t('methods.source.driftChanged', { count: source.notes_changed })
                : t('methods.source.driftClean')}
            </p>
            {source.notes.length === 0 ? (
              <p className="hint">{t('methods.source.noNotes')}</p>
            ) : (
              <ul className="ext__list methods__notelist">
                {source.notes.map((n) => (
                  <li key={n.note_id} className="methods__noterow">
                    <Link to={`/notes/${n.note_id}`}>{n.title}</Link>
                    {n.changed && <strong>{t('methods.source.changed')}</strong>}
                    <select
                      aria-label={t('methods.source.roleFor', { title: n.title })}
                      value={n.role ?? ''}
                      disabled={busy}
                      onChange={(e) => {
                        const val = e.target.value as MethodNoteRole | ''
                        void run(() =>
                          methodsApi.setSourceNoteRole(n.note_id, val === '' ? null : val),
                        )
                      }}
                    >
                      <option value="">{t('methods.source.role.none')}</option>
                      <option value="rules">{t('methods.source.role.rules')}</option>
                      <option value="stack">{t('methods.source.role.stack')}</option>
                      <option value="config">{t('methods.source.role.config')}</option>
                    </select>
                  </li>
                ))}
              </ul>
            )}
          </>
        )}

        {budget && (
          <details className="methods__limits">
            <summary>{t('methods.budget.title')}</summary>
            <form className="methods__budgetform" onSubmit={(e) => void onSaveBudget(e)}>
              <div className="row">
                <label>
                  <span>{t('methods.budget.startupCeiling')}</span>
                  <input
                    type="number"
                    min={200}
                    max={500000}
                    value={startupCeiling}
                    onChange={(e) => setStartupCeiling(e.target.value)}
                  />
                </label>
                <label>
                  <span>{t('methods.budget.eventCeiling')}</span>
                  <input
                    type="number"
                    min={200}
                    max={500000}
                    value={eventCeiling}
                    onChange={(e) => setEventCeiling(e.target.value)}
                  />
                </label>
              </div>
              <label>
                <span>{t('methods.budget.startupText')}</span>
                <textarea
                  rows={3}
                  value={startupText}
                  onChange={(e) => setStartupText(e.target.value)}
                />
              </label>
              <button type="submit" disabled={busy}>
                {t('methods.budget.save')}
              </button>
            </form>
          </details>
        )}

        {notice && (
          <p className="ok" role="status">
            {notice}
          </p>
        )}
        {err && (
          <p className="err" role="alert">
            {err}
          </p>
        )}
      </section>

      <section className="card">
        <h2>{t('methods.title')}</h2>
        {active === null && !err && <p className="hint">{t('common.loading')}</p>}
        {active !== null &&
          (inUse ? (
            <>
              <p>
                {t('methods.inUse', {
                  version: inUse.version,
                  since: active.since ? fmtDateTime(active.since) : '',
                })}
              </p>
              <p className="hint">{t('methods.appliesOnSync')}</p>
              <p className="ext__checksum">
                {t('methods.digest')} {inUse.manifest_sha256}
              </p>
              <button type="button" disabled={busy} onClick={() => setAsked({ act: 'stop' })}>
                {t('methods.stop')}
              </button>
            </>
          ) : (
            <p>{t(`methods.none.${active.why_none ?? 'never_activated'}`)}</p>
          ))}

        <h3>{t('methods.releases.title')}</h3>
        <p className="muted">{t('methods.releases.help')}</p>
        {releases?.length === 0 && <p className="hint">{t('methods.releases.empty')}</p>}
        <ul className="ext__list">
          {releases?.map((r) => (
            <li key={r.id}>
              <span>{r.version}</span>
              <span className="muted">
                {fmtDateTime(r.created_at)}, {t('methods.releases.files', { count: r.files })}
              </span>
              {r.id === inUse?.id && <strong>{t('methods.releases.inUse')}</strong>}
              {r.emptied_why ? (
                <span className="muted">{t(`methods.releases.emptied.${r.emptied_why}`)}</span>
              ) : (
                <button
                  type="button"
                  className="btn--ghost"
                  aria-expanded={open === r.id}
                  onClick={() => setOpen(open === r.id ? null : r.id)}
                >
                  {open === r.id ? t('methods.releases.close') : t('methods.releases.read')}
                </button>
              )}
              {open === r.id && (
                <MethodReleaseDiff
                  key={active?.activation_id ?? 'none'}
                  releaseId={r.id}
                  onApproved={() => {
                    setOpen(null)
                    setNotice(t('methods.approved', { version: r.version }))
                    void load()
                  }}
                />
              )}
            </li>
          ))}
        </ul>
        {cursor && (
          <button type="button" className="btn--ghost" disabled={busy} onClick={() => void more()}>
            {t('methods.releases.more')}
          </button>
        )}
      </section>

      <section className="card">
        <h2>{t('methods.machines.title')}</h2>
        <p className="muted">{t('methods.machines.help')}</p>
        <div className="methods__kitbox">
          <label className="methods__sourcefield">
            <span>{t('methods.kit.host')}</span>
            <select value={selectedHost} onChange={(e) => setSelectedHost(e.target.value)}>
              {HOSTS.map((h) => (
                <option key={h} value={h}>
                  {h}
                </option>
              ))}
            </select>
          </label>
          {setup && (
            <p className="hint">
              {t('methods.kit.version', {
                version: setup.kit_version ?? setup.server_version ?? '—',
                status: setup.digest_status ?? '—',
              })}
            </p>
          )}
          {setup?.install_commands && setup.install_commands.length > 0 && (
            <pre className="methods__unittext">{setup.install_commands.join('\n')}</pre>
          )}
        </div>

        {machines?.length === 0 && <p className="hint">{t('methods.machines.empty')}</p>}
        <ul className="ext__list">
          {machines?.map((m) => (
            <li key={m.id}>
              <span>{m.machine}</span>
              <span className="muted">
                {m.last_asked_at
                  ? t('methods.machines.asked', { when: fmtDateTime(m.last_asked_at) })
                  : t('methods.machines.neverAsked')}
              </span>
              {m.last_asked_at && (
                <span className="muted">
                  {m.last_served_sha256 === null
                    ? t('methods.machines.gotNone')
                    : m.last_served_sha256 === inUse?.manifest_sha256
                      ? t('methods.machines.gotThis')
                      : t('methods.machines.gotOther')}
                </span>
              )}
              <span className="muted">
                {t('methods.machines.until', { when: fmtDateTime(m.expires_at) })}
              </span>
              <button
                type="button"
                disabled={busy}
                onClick={() => setAsked({ act: 'revoke', of: m })}
              >
                {t('methods.machines.revoke')}
              </button>
            </li>
          ))}
        </ul>
        <h3>{t('methods.machines.connect')}</h3>
        <DeviceRequest
          client={METHODS_KIT_CLIENT}
          start={t('methods.machines.start')}
          asking={t('methods.machines.asking')}
          startAgain={t('methods.machines.startAgain')}
          approved={t('methods.machines.approved')}
          denied={t('methods.machines.denied')}
          approve={t('methods.machines.approve')}
          onApproved={() => void load()}
          grant={() => <p className="muted">{t('methods.machines.grant')}</p>}
        />
      </section>

      {asked?.act === 'stop' && active?.activation_id && (
        <ConfirmDialog
          title={t('methods.stopTitle')}
          intro={t('methods.stopIntro')}
          confirmLabel={t('methods.stop')}
          danger
          busy={busy}
          error={err}
          onConfirm={() =>
            void run(() => methodsApi.stop(active.activation_id ?? ''), t('methods.stopped'))
          }
          onClose={() => setAsked(null)}
        />
      )}
      {asked?.act === 'revoke' && (
        <ConfirmDialog
          title={t('methods.machines.revokeTitle', { machine: asked.of.machine })}
          intro={t('methods.machines.revokeIntro')}
          confirmLabel={t('methods.machines.revoke')}
          danger
          busy={busy}
          error={err}
          onConfirm={() => void run(() => methodsApi.revoke(asked.of.id))}
          onClose={() => setAsked(null)}
        />
      )}
    </>
  )
}
