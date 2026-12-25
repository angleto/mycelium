// Every non-2xx answer of the typed client carries an error body
// (second verification of task 774fed68, corrected for the whole SPA):
// openapi-fetch 0.17 leaves ``error`` falsy for an empty refusal, so every
// ``if (error)`` took a bare 502 for a success. Against a double of fetch,
// so openapi-fetch parses each answer as in the browser.

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { clearSession, setSession } from '../auth/session'
import i18n from '../i18n'

const fetchMock = vi.hoisted(() => {
  const fn = vi.fn<(...args: unknown[]) => Promise<Response>>()
  globalThis.fetch = fn as unknown as typeof globalThis.fetch
  return fn
})

const { api, errCode, errMessage, errParam, UNWORDED_CODE } = await import('./client')

let answer: () => Response
beforeEach(async () => {
  await i18n.changeLanguage('en')
  setSession({ token: 't', workspaceId: 'ws-1' })
  fetchMock.mockImplementation(async () => answer())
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

describe('the typed client gives every refusal an error body', () => {
  it('a 502 with an empty body', async () => {
    answer = () => new Response('', { status: 502 })
    const { error, response } = await archive()
    expect(error).toBeTruthy()
    expect(response.status).toBe(502)
    expect(errCode(error)).toBe(UNWORDED_CODE)
    expect(errParam(error, 'status')).toBe('502')
    expect(errMessage(error)).toBe(i18n.t('error.unworded', { status: '502' }))
  })

  it('a 504 with Content-Length: 0, keeping its status and other headers', async () => {
    answer = () =>
      new Response(null, {
        status: 504,
        headers: { 'Content-Length': '0', 'X-Correlation-Id': 'corr-1' },
      })
    const { error, response } = await archive()
    expect(error).toBeTruthy()
    expect(response.status).toBe(504)
    expect(response.headers.get('X-Correlation-Id')).toBe('corr-1')
    expect(errParam(error, 'status')).toBe('504')
    expect((error as { correlation_id?: string }).correlation_id).toBe('corr-1')
  })

  it('a 503 with an HTML body (what a proxy answers)', async () => {
    answer = () =>
      new Response('<html>Service Unavailable</html>', {
        status: 503,
        headers: { 'Content-Type': 'text/html' },
      })
    const { error } = await archive()
    expect(errCode(error)).toBe(UNWORDED_CODE)
    expect(errParam(error, 'status')).toBe('503')
  })

  it('in Italian too', async () => {
    await i18n.changeLanguage('it')
    answer = () => new Response('', { status: 502 })
    const { error } = await archive()
    expect(errMessage(error)).toBe('Il server ha risposto HTTP 502 senza dire perché.')
  })

  it("leaves the server's own envelope untouched", async () => {
    answer = () =>
      new Response(JSON.stringify({ code: 'concurrency.stale_version', detail: 'stale' }), {
        status: 409,
        headers: { 'Content-Type': 'application/json' },
      })
    const { error } = await archive()
    expect(errCode(error)).toBe('concurrency.stale_version')
    expect(errMessage(error)).toBe('stale')
  })

  it("leaves FastAPI's validation envelope untouched", async () => {
    answer = () =>
      new Response(JSON.stringify({ detail: [{ loc: ['body', 'x'], msg: 'bad' }] }), {
        status: 422,
        headers: { 'Content-Type': 'application/json' },
      })
    const { error } = await archive()
    expect(errCode(error)).toBeUndefined()
    expect(errMessage(error)).toBe('x: bad')
  })

  it('a 204 with no body stays a success', async () => {
    answer = () => new Response(null, { status: 204 })
    const { data, error, response } = await archive()
    expect(error).toBeUndefined()
    expect(data).toBeUndefined()
    expect(response.status).toBe(204)
  })
})
