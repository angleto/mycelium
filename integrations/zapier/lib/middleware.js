'use strict';

// Requests to Mycelium carry the access token; answers are read here once.

const includeBearer = (request, z, bundle) => {
  if (bundle.authData && bundle.authData.access_token) {
    request.headers = request.headers || {};
    request.headers.Authorization = `Bearer ${bundle.authData.access_token}`;
  }
  return request;
};

// 401: the access token expired or the grant was revoked. RefreshAuthError
// makes core run refreshAccessToken and retry; if the refresh is refused the
// connection is marked expired (see authentication.js).
//
// Any other non-2xx: Mycelium's errors are JSON with a stable `code` (the
// contract) and a human `detail`; both are surfaced so a failed zap run says
// what the server said instead of "Bad Request". Requests that read their own
// status (the token endpoint, the connection test) opt out with
// skipThrowForStatus.
const handleErrors = (response, z) => {
  if (response.request.skipThrowForStatus) {
    return response;
  }
  if (response.status === 401) {
    throw new z.errors.RefreshAuthError();
  }
  if (response.status >= 400) {
    // Domain errors: {code, detail, correlation_id, params?}. Request
    // validation errors: FastAPI's {detail: [...]}, with no code.
    let code = 'unknown';
    let detail = response.content;
    let correlation = '';
    try {
      const body = JSON.parse(response.content);
      code = body.code || (Array.isArray(body.detail) ? 'validation' : code);
      detail = typeof body.detail === 'string' ? body.detail : JSON.stringify(body.detail ?? body);
      correlation = body.correlation_id ? ` [correlation ${body.correlation_id}]` : '';
    } catch (_ignored) {
      // Not JSON: keep the raw body.
    }
    throw new z.errors.Error(
      `Mycelium refused the request (${code}): ${detail}${correlation}`,
      code,
      response.status,
    );
  }
  return response;
};

module.exports = { includeBearer, handleErrors };
