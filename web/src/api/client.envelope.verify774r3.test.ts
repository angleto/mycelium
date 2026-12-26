// Standing verifier, task 774fed68 round 3: attacks on the envelope
// middleware of the typed client (plan point b).

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { clearSession, setSession } from '../auth/session'
import i18n from '../i18n'

const fetchMock = vi.hoisted(() => {
  const fn = vi.fn<(...args: unknown[]) => Promise<Response>>()
  globalThis.fetch = fn as unknown as typeof globalThis.fetch
  return fn
})

const { api, errCode, errParam, UNWORDED_CODE } = await import('./client')

const urlOf = (input: unknown): string =>
  typeof input === 'string' ? input : (input as Request).url

let route: (url: string) => Response
const calls: string[] = []
beforeEach(async () => {
  await i18n.changeLanguage('en')
  calls.length = 0
  setSession({ token: 't', refreshToken: 'r', workspaceId: 'ws-1' } as never)
  fetchMock.mockImplementation(async (input: unknown) => {
    const u = urlOf(input)
    calls.push(u)
    return route(u)
  })
})
afterEach(() => {
  fetchMock.mockReset()
  clearSession()
})

const archive = () =>
  api.POST('/tasks/{task_id}/archive', {
    params: { header: { 'x-workspace-id': 'ws-1' }, path: { task_id: 't-1' } },
    body: { expected_version: 1 },
  })

describe('envelope middleware, verifier attacks', () => {
  it('a 409 with no body is a refusal with its status', async () => {
    route = () => new Response(null, { status: 409 })
    const { error, response } = await archive()
    expect(response.status).toBe(409)
    expect(errCode(error)).toBe(UNWORDED_CODE)
    expect(errParam(error, 'status')).toBe('409')
  })

  it.each([['{}'], ['null'], ['[]'], ['"oops"'], ['0']])(
    'a 500 whose JSON body %s is not an envelope gets one',
    async (body) => {
      route = () =>
        new Response(body, { status: 500, headers: { 'Content-Type': 'application/json' } })
      const { error } = await archive()
      expect(errCode(error)).toBe(UNWORDED_CODE)
    },
  )

  it('an envelope served as text/plain is kept as the server worded it', async () => {
    route = () =>
      new Response(JSON.stringify({ code: 'task.x', detail: 'worded', params: {} }), {
        status: 422,
        headers: { 'Content-Type': 'text/plain' },
      })
    const { error } = await archive()
    expect(errCode(error)).toBe('task.x')
  })

  it('a 401, a successful refresh, then an empty 502 on the retry is a refusal', async () => {
    let first = true
    route = (u) => {
      if (u.endsWith('/auth/refresh'))
        return new Response(JSON.stringify({ token: 't2', refresh_token: 'r2' }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        })
      if (first) {
        first = false
        return new Response(JSON.stringify({ code: 'auth.token_invalid' }), { status: 401 })
      }
      return new Response('', { status: 502 })
    }
    const { error, response } = await archive()
    expect(calls.some((u) => u.endsWith('/auth/refresh'))).toBe(true)
    expect(response.status).toBe(502)
    expect(errCode(error)).toBe(UNWORDED_CODE)
    expect(errParam(error, 'status')).toBe('502')
  })

  it('a 401 whose refresh fails is a refusal with status 401', async () => {
    route = (u) =>
      u.endsWith('/auth/refresh') ? new Response('', { status: 400 }) : new Response(null, { status: 401 })
    const { error, response } = await archive()
    expect(response.status).toBe(401)
    expect(error).toBeTruthy()
  })
})
