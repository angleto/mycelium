/** The URL an external system posts inbound-connector deliveries to
 *  (docs/adr/0086). ``/api/v1/`` is proxied to the API with its path
 *  unchanged (docker/nginx.conf), unlike the SPA's own ``/api/`` calls,
 *  whose prefix the proxy strips. */
export function ingestEndpointUrl(origin: string): string {
  return `${origin.replace(/\/+$/, '')}/api/v1/ingest`
}
