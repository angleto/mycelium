import { describe, expect, it } from 'vitest'
import { ingestEndpointUrl } from './ingest'

describe('ingestEndpointUrl', () => {
  it('is the origin plus the public delivery route, whatever trailing slashes', () => {
    expect(ingestEndpointUrl('https://mycelium.example')).toBe(
      'https://mycelium.example/api/v1/ingest',
    )
    expect(ingestEndpointUrl('https://mycelium.example//')).toBe(
      'https://mycelium.example/api/v1/ingest',
    )
  })
})
