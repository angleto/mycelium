import { api, errMessage, workspaceHeader } from '../api/client'
import type { components } from '../shared'

// A person's methods: the release their sessions and machines receive, the
// ones waiting to be read, and the machines that ask (settings/methods).

export type ActiveMethods = components['schemas']['ActiveOut']
export type MethodRelease = components['schemas']['ReleaseOut']
export type MethodDiff = components['schemas']['DiffOut']
export type MethodMachine = components['schemas']['MachineOut']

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

export const methodsApi = {
  active: () => read(api.GET('/methods/active', { params: params() })),
  releases: (cursor?: string) =>
    read(api.GET('/methods/releases', { params: { ...params(), query: { cursor } } })),
  diff: (releaseId: string, cursor?: string) =>
    read(
      api.GET('/methods/releases/{release_id}/diff', {
        params: { ...params(), path: { release_id: releaseId }, query: { cursor } },
      }),
    ),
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
    read(
      api.POST('/methods/stop', { params: params(), body: { activation_id: activationId } }),
    ),
  machines: () => read(api.GET('/methods/machines', { params: params() })),
  revoke: (machineId: string) =>
    read(
      api.POST('/methods/machines/revoke', { params: params(), body: { machine_id: machineId } }),
    ),
}
