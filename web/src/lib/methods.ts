import { api, authFetch, errMessage, workspaceHeader } from '../api/client'
import type { components } from '../shared'

// A person's methods: source project binding, note roles, server build,
// active release & history, context budget, kit setup, and connected machines.

export type ActiveMethods = components['schemas']['ActiveOut']
export type MethodRelease = components['schemas']['ReleaseOut']
export type MethodMachine = components['schemas']['MachineOut']
export type MethodNoteRole = 'rules' | 'stack' | 'config'

export type UnitChange = {
  id: string
  group: string
  name: string
  change: 'added' | 'removed' | 'changed'
  before_text: string | null
  after_text: string | null
}

export type MethodDiff = components['schemas']['DiffOut'] & {
  units?: UnitChange[]
}

export type SourceNoteEntry = {
  note_id: string
  title: string
  role: MethodNoteRole | null
  part_count: number
  changed: boolean
}

export type MethodSourceView = {
  project_id: string | null
  project_name: string | null
  notes_changed: number
  personal_workspace: boolean
  notes: SourceNoteEntry[]
}

export type MethodsBudget = {
  startup_ceiling_chars: number
  event_ceiling_chars: number
  server_startup_chars: number
  user_startup_override: string | null
  active_release_exceeds_ceiling: boolean
}

export type AgentSetupInfo = {
  host: string
  server_version?: string
  kit_version?: string | null
  digest_status?: string
  install_commands?: string[]
  requires_manual_review?: boolean
  notes?: string[]
}

const params = () => ({ header: workspaceHeader() })

/** The client that asks for a machine's credential in the device ceremony. */
export const METHODS_KIT_CLIENT = 'methods_kit'

type Answer<T> = { data?: T; error?: unknown }

/** The data, or a thrown error with the server's words. */
async function read<T>(asked: Promise<Answer<T>>): Promise<T> {
  const { data, error } = await asked
  if (error || data === undefined) throw new Error(errMessage(error))
  return data
}

async function fetchJson<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await authFetch(path, {
    ...init,
    headers: {
      ...(workspaceHeader() as Record<string, string>),
      ...(init?.body ? { 'content-type': 'application/json' } : {}),
      ...(init?.headers as Record<string, string> | undefined),
    },
  })
  const text = await res.text()
  const body = text ? (JSON.parse(text) as unknown) : undefined
  if (!res.ok) {
    throw new Error(errMessage(body))
  }
  return body as T
}

export const methodsApi = {
  active: () => read(api.GET('/methods/active', { params: params() })),
  releases: (cursor?: string) =>
    read(api.GET('/methods/releases', { params: { ...params(), query: { cursor } } })),
  diff: (releaseId: string, cursor?: string) =>
    read(
      api.GET('/methods/releases/{release_id}/diff', {
        params: { ...params(), path: { release_id: releaseId }, query: { cursor } },
      }),
    ) as Promise<MethodDiff>,
  /** Names what was read: the digest of the release, and the activation the
   *  difference was shown against. The server refuses if either changed. */
  activate: (read_: MethodDiff) =>
    read(
      api.POST('/methods/activate', {
        params: params(),
        body: {
          release_id: read_.release.id,
          manifest_sha256: read_.release.manifest_sha256,
          replaces: read_.activation_id,
        },
      }),
    ),
  stop: (activationId: string) =>
    read(api.POST('/methods/stop', { params: params(), body: { activation_id: activationId } })),
  machines: () => read(api.GET('/methods/machines', { params: params() })),
  revoke: (machineId: string) =>
    read(
      api.POST('/methods/machines/revoke', { params: params(), body: { machine_id: machineId } }),
    ),
  source: () => fetchJson<MethodSourceView>('/methods/source'),
  setSource: (projectId: string) =>
    fetchJson<MethodSourceView>('/methods/source', {
      method: 'PUT',
      body: JSON.stringify({ project_id: projectId }),
    }),
  setSourceNoteRole: (noteId: string, role: MethodNoteRole | null) =>
    fetchJson<MethodSourceView>('/methods/source/note-role', {
      method: 'PUT',
      body: JSON.stringify({ note_id: noteId, role }),
    }),
  build: () =>
    fetchJson<MethodRelease>('/methods/build', {
      method: 'POST',
    }),
  budget: () => fetchJson<MethodsBudget>('/methods/budget'),
  setBudget: (startupCeilingChars: number, eventCeilingChars: number) =>
    fetchJson<MethodsBudget>('/methods/budget', {
      method: 'PUT',
      body: JSON.stringify({
        startup_ceiling_chars: startupCeilingChars,
        event_ceiling_chars: eventCeilingChars,
      }),
    }),
  setStartupText: (startupText: string | null) =>
    fetchJson<MethodsBudget>('/methods/startup-text', {
      method: 'PUT',
      body: JSON.stringify({ startup_text: startupText }),
    }),
  agentSetup: (host: string) =>
    fetchJson<AgentSetupInfo>(`/methods/agent-setup?host=${encodeURIComponent(host)}`),
}
