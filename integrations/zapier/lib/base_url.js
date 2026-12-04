'use strict';

// The Mycelium origin a connection talks to. https only: the access token
// travels in a header to this host, and a plain-http origin would put it on
// the wire in clear. Only the origin is kept, so a pasted URL with a path
// ("https://host/app/") cannot redirect the API calls somewhere else.

const DEFAULT = 'https://mycelium.xeno.garden';

const baseUrl = (raw) => {
  const value = (raw || DEFAULT).trim();
  let url;
  try {
    url = new URL(value);
  } catch (_ignored) {
    throw new Error(`Mycelium URL is not a URL: ${value}`);
  }
  if (url.protocol !== 'https:') {
    throw new Error(`Mycelium URL must start with https:// (got ${value})`);
  }
  if (url.username || url.password) {
    throw new Error('Mycelium URL must not carry a user name or password');
  }
  return url.origin;
};

module.exports = { DEFAULT, baseUrl };
