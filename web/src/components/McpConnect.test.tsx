// Verification of task 7272ab25 (written by a verifier, not the author): the
// snippet the page renders and copies is the configuration the stdio server
// reads (command, arguments, MYCELIUM_MCP_AGENT_TOKEN, MYCELIUM_MCP_URL), and
// the raw token goes nowhere but the page, the clipboard on request, and the
// snippet: no console line, no storage.
//
// Reformulated on 2026-12-11 (decision 2bd90419 on task 6568cd4d): the
// stdio process is a client of the server, so the snippet passes the
// server's MCP registry address beside the token, and still nothing else.

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import i18n from '../i18n'

const RAW = 'mycelium_at_SECRETVALUE0123456789'
const authFetch = vi.fn(async (path: string, init?: RequestInit) => {
  if (init?.method === 'POST') {
    return new Response(
      JSON.stringify({
        id: 't1',
        name: 'Claude Desktop',
        scope: 'mcp',
        prefix: 'mycelium_at_SECR',
        expires_at: null,
        last_used_at: null,
        revoked_at: null,
        created_at: '2026-12-11T00:00:00Z',
        raw: RAW,
      }),
      { status: 201 },
    )
  }
  void path
  return new Response('[]', { status: 200 })
})

vi.mock('../api/client', async (orig) => {
  const real = await orig<typeof import('../api/client')>()
  return { ...real, authFetch }
})

const { McpConnect } = await import('./McpConnect')

;(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true

let host: HTMLDivElement
let root: Root
const writeText = vi.fn(() => Promise.resolve())

beforeEach(async () => {
  await i18n.changeLanguage('en')
  Object.defineProperty(navigator, 'clipboard', { value: { writeText }, configurable: true })
  host = document.createElement('div')
  document.body.appendChild(host)
  root = createRoot(host)
})

afterEach(() => {
  act(() => root.unmount())
  host.remove()
  vi.restoreAllMocks()
})

async function flush() {
  await act(async () => {
    await new Promise((r) => setTimeout(r, 0))
  })
}

describe('McpConnect snippet (task 7272ab25)', () => {
  it('renders and copies the stdio configuration the server reads, and logs no token', async () => {
    const logs = [
      vi.spyOn(console, 'log'),
      vi.spyOn(console, 'info'),
      vi.spyOn(console, 'warn'),
      vi.spyOn(console, 'error'),
      vi.spyOn(console, 'debug'),
    ]
    await act(async () => root.render(<McpConnect />))
    await flush()
    const generate = [...host.querySelectorAll('button')].find((b) =>
      /generate/i.test(b.textContent ?? ''),
    )
    expect(generate).toBeTruthy()
    await act(async () => generate!.click())
    const form = host.querySelector('form')!
    await act(async () => {
      form.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }))
    })
    await flush()

    const pre = host.querySelector('pre')
    expect(pre).toBeTruthy()
    const config = JSON.parse(pre!.textContent ?? '{}') as {
      mcpServers: Record<string, { command: string; args: string[]; env: Record<string, string> }>
    }
    const servers = Object.values(config.mcpServers)
    expect(servers).toHaveLength(1)
    const [server] = servers
    expect(server.command).toBe('uv')
    expect(server.args.slice(-3)).toEqual(['python', '-m', 'mycelium_mcp.main'])
    expect(Object.keys(server.env)).toEqual(['MYCELIUM_MCP_AGENT_TOKEN', 'MYCELIUM_MCP_URL'])
    expect(server.env.MYCELIUM_MCP_URL).toBe(`${window.location.origin}/mcp/registry`)
    expect(server.env.MYCELIUM_MCP_AGENT_TOKEN).toBe(RAW)
    // The server key carries no secret beyond the public prefix.
    expect(Object.keys(config.mcpServers)[0]).not.toContain('SECRETVALUE')

    const copySnippet = [...host.querySelectorAll('button')].find((b) =>
      /snippet|config/i.test(b.textContent ?? ''),
    )
    expect(copySnippet).toBeTruthy()
    await act(async () => copySnippet!.click())
    expect(writeText).toHaveBeenCalledTimes(1)
    expect(writeText.mock.calls[0]).toEqual([pre!.textContent])

    for (const spy of logs) {
      for (const call of spy.mock.calls) expect(JSON.stringify(call)).not.toContain(RAW)
    }
    expect(JSON.stringify({ ...localStorage })).not.toContain(RAW)
    expect(JSON.stringify({ ...sessionStorage })).not.toContain(RAW)

    // Dismissed, the token leaves the page.
    const dismiss = [...host.querySelectorAll('button')].find((b) =>
      /dismiss|close|done/i.test(b.textContent ?? ''),
    )
    expect(dismiss).toBeTruthy()
    await act(async () => dismiss!.click())
    expect(host.innerHTML).not.toContain(RAW)
  })
})
