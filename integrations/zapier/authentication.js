'use strict';

// OAuth v2 against a Mycelium ingest connector (docs/adr/0091).
//
// The person picks the connector on Mycelium's consent page; the token this
// produces can only deliver to that connector (scope `ingest:deliver`).
// The client is confidential: CLIENT_ID and CLIENT_SECRET come from the
// integration's environment (`zapier env:set`), never from the repository,
// and are sent in the form body (client_secret_post).
//
// Refresh tokens ROTATE: every refresh answers a new refresh_token and the
// old one is spent. Presenting a spent one outside the server's short grace
// window revokes the whole grant, so refreshAccessToken must always hand the
// new refresh_token back to Zapier, never the one it was called with.

const { baseUrl } = require('./lib/base_url');

const SCOPE = 'ingest:deliver';

const authorizeUrl = (z, bundle) => {
  const base = baseUrl(bundle.inputData.base_url);
  // Zapier appends redirect_uri and state itself; they are set here too so
  // the URL is complete when read in a test. With enablePkce Zapier also
  // appends code_challenge and code_challenge_method=S256.
  const params = new URLSearchParams({
    response_type: 'code',
    client_id: process.env.CLIENT_ID,
    scope: SCOPE,
    state: bundle.inputData.state,
    redirect_uri: bundle.inputData.redirect_uri,
  });
  return `${base}/api/oauth/authorize?${params.toString()}`;
};

const tokenRequest = async (z, bundle, form) => {
  const base = baseUrl(bundle.inputData.base_url || bundle.authData.base_url);
  const response = await z.request({
    url: `${base}/api/oauth/token`,
    method: 'POST',
    headers: {
      'content-type': 'application/x-www-form-urlencoded',
      accept: 'application/json',
    },
    body: new URLSearchParams({
      ...form,
      client_id: process.env.CLIENT_ID,
      client_secret: process.env.CLIENT_SECRET,
    }).toString(),
    // The token endpoint speaks OAuth's error format, read below.
    skipThrowForStatus: true,
  });
  if (response.status !== 200) {
    let detail = response.content;
    try {
      const body = JSON.parse(response.content);
      detail = [body.error, body.error_description].filter(Boolean).join(': ');
    } catch (_ignored) {
      // Not JSON (a proxy page): the raw body is the best detail there is.
    }
    // A refresh the server refused (revoked grant, spent refresh token) means
    // the person has to reconnect: an ExpiredAuthError says exactly that.
    if (form.grant_type === 'refresh_token' && response.status === 400) {
      throw new z.errors.ExpiredAuthError(`Mycelium refused the refresh: ${detail}`);
    }
    throw new z.errors.Error(
      `Mycelium token endpoint answered ${response.status}: ${detail}`,
      'TokenError',
      response.status,
    );
  }
  const body = response.json;
  return {
    access_token: body.access_token,
    refresh_token: body.refresh_token,
  };
};

const getAccessToken = (z, bundle) => {
  const form = {
    grant_type: 'authorization_code',
    code: bundle.inputData.code,
    redirect_uri: bundle.inputData.redirect_uri,
  };
  // With enablePkce, Zapier generates the verifier and, per its docs, takes
  // care of the exchange. Whether it also adds code_verifier to THIS request
  // or exposes it in inputData is not documented precisely; forwarding it
  // when present covers the second case and is harmless in the first. The
  // server requires PKCE, so a missing verifier fails loudly at /token
  // (invalid_request), not silently.
  if (bundle.inputData.code_verifier) {
    form.code_verifier = bundle.inputData.code_verifier;
  }
  return tokenRequest(z, bundle, form);
};

const refreshAccessToken = (z, bundle) =>
  tokenRequest(z, bundle, {
    grant_type: 'refresh_token',
    refresh_token: bundle.authData.refresh_token,
  });

// The connection test. There is no read endpoint for an ingest token, and the
// only endpoint it can call writes. An empty delivery is refused by the server
// before anything is written (422 on validation: `external_ref` is required),
// AFTER authentication: so 422 proves the token is valid and the request had
// no side effect, while 401 proves it is not. Rejected alternatives: a real
// delivery (writes a note on every connection test), and testing nothing
// (Zapier would mark a connection with a revoked grant as working).
const test = async (z, bundle) => {
  const base = baseUrl(bundle.authData.base_url);
  const response = await z.request({
    url: `${base}/api/v1/ingest`,
    method: 'POST',
    headers: { 'content-type': 'application/json', accept: 'application/json' },
    body: JSON.stringify({}),
    skipThrowForStatus: true,
  });
  if (response.status === 401) {
    throw new z.errors.RefreshAuthError();
  }
  if (response.status !== 422) {
    throw new z.errors.Error(
      `Unexpected answer from Mycelium's ingest endpoint: ${response.status}`,
      'ConnectionTestError',
      response.status,
    );
  }
  return { base_url: base };
};

module.exports = {
  type: 'oauth2',
  fields: [
    {
      key: 'base_url',
      label: 'Mycelium URL',
      required: true,
      type: 'string',
      default: 'https://mycelium.xeno.garden',
      helpText: 'The address of your Mycelium, https only, e.g. `https://mycelium.xeno.garden`.',
    },
  ],
  oauth2Config: {
    authorizeUrl,
    getAccessToken,
    refreshAccessToken,
    scope: SCOPE,
    autoRefresh: true,
    enablePkce: true,
  },
  test,
  connectionLabel: (z, bundle) => baseUrl(bundle.authData.base_url),
};
