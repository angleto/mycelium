'use strict';

const nock = require('nock');
const zapier = require('zapier-platform-core');

const App = require('../index');
const { buildBody } = require('../lib/ingest_body');

const appTester = zapier.createAppTester(App);
const BASE = 'https://mycelium.example';

beforeAll(() => {
  nock.disableNetConnect();
});
afterAll(() => {
  nock.enableNetConnect();
});
beforeEach(() => {
  process.env.CLIENT_ID = 'mycelium_cc_test';
  process.env.CLIENT_SECRET = 'test-secret';
});
afterEach(() => {
  nock.cleanAll();
});

describe('authentication', () => {
  test('authorize URL names the scope, the client and the redirect', async () => {
    const url = await appTester(App.authentication.oauth2Config.authorizeUrl, {
      inputData: {
        base_url: `${BASE}/some/path`,
        state: 'st4te',
        redirect_uri: 'https://zapier.com/dashboard/auth/oauth/return/App1CLIAPI/',
      },
    });
    const parsed = new URL(url);
    expect(parsed.origin + parsed.pathname).toBe(`${BASE}/api/oauth/authorize`);
    expect(parsed.searchParams.get('response_type')).toBe('code');
    expect(parsed.searchParams.get('scope')).toBe('ingest:deliver');
    expect(parsed.searchParams.get('client_id')).toBe('mycelium_cc_test');
    expect(parsed.searchParams.get('state')).toBe('st4te');
    expect(parsed.searchParams.get('redirect_uri')).toBe(
      'https://zapier.com/dashboard/auth/oauth/return/App1CLIAPI/',
    );
  });

  test('PKCE and refresh are switched on in the OAuth config', () => {
    // The challenge itself is added by Zapier's backend, not by core, so
    // the config flag is the part of it this code owns.
    expect(App.authentication.oauth2Config.enablePkce).toBe(true);
    expect(App.authentication.oauth2Config.autoRefresh).toBe(true);
    expect(App.authentication.oauth2Config.scope).toBe('ingest:deliver');
  });

  test('an http base URL is refused', async () => {
    await expect(
      appTester(App.authentication.oauth2Config.authorizeUrl, {
        inputData: { base_url: 'http://mycelium.example', state: 's', redirect_uri: 'r' },
      }),
    ).rejects.toThrow(/https/);
  });

  test('code exchange posts the confidential client and the verifier', async () => {
    let seen;
    nock(BASE)
      .post('/api/oauth/token', (body) => {
        seen = body;
        return true;
      })
      .reply(200, {
        access_token: 'mycelium_cat_a1',
        refresh_token: 'mycelium_crt_r1',
        token_type: 'Bearer',
        expires_in: 3600,
        scope: 'ingest:deliver',
      });
    const result = await appTester(App.authentication.oauth2Config.getAccessToken, {
      inputData: {
        base_url: BASE,
        code: 'c0de',
        redirect_uri: 'https://zapier.com/dashboard/auth/oauth/return/App1CLIAPI/',
        code_verifier: 'v'.repeat(43),
      },
    });
    expect(seen).toEqual({
      grant_type: 'authorization_code',
      code: 'c0de',
      redirect_uri: 'https://zapier.com/dashboard/auth/oauth/return/App1CLIAPI/',
      code_verifier: 'v'.repeat(43),
      client_id: 'mycelium_cc_test',
      client_secret: 'test-secret',
    });
    expect(result).toEqual({ access_token: 'mycelium_cat_a1', refresh_token: 'mycelium_crt_r1' });
  });

  test('a refused exchange surfaces the OAuth error', async () => {
    nock(BASE)
      .post('/api/oauth/token')
      .reply(400, { error: 'invalid_grant', error_description: 'code unknown or expired' });
    await expect(
      appTester(App.authentication.oauth2Config.getAccessToken, {
        inputData: { base_url: BASE, code: 'x', redirect_uri: 'r' },
      }),
    ).rejects.toThrow(/invalid_grant: code unknown or expired/);
  });

  test('refresh hands back the ROTATED refresh token, not the old one', async () => {
    let seen;
    nock(BASE)
      .post('/api/oauth/token', (body) => {
        seen = body;
        return true;
      })
      .reply(200, {
        access_token: 'mycelium_cat_a2',
        refresh_token: 'mycelium_crt_r2',
        expires_in: 3600,
      });
    const result = await appTester(App.authentication.oauth2Config.refreshAccessToken, {
      authData: {
        base_url: BASE,
        access_token: 'mycelium_cat_a1',
        refresh_token: 'mycelium_crt_r1',
      },
    });
    expect(seen).toEqual({
      grant_type: 'refresh_token',
      refresh_token: 'mycelium_crt_r1',
      client_id: 'mycelium_cc_test',
      client_secret: 'test-secret',
    });
    expect(result).toEqual({ access_token: 'mycelium_cat_a2', refresh_token: 'mycelium_crt_r2' });
  });

  test('a refused refresh asks the person to reconnect', async () => {
    nock(BASE)
      .post('/api/oauth/token')
      .reply(400, { error: 'invalid_grant', error_description: 'grant revoked' });
    await expect(
      appTester(App.authentication.oauth2Config.refreshAccessToken, {
        authData: { base_url: BASE, refresh_token: 'mycelium_crt_spent' },
      }),
    ).rejects.toMatchObject({ name: 'ExpiredAuthError' });
  });

  test('connection test: 422 on an empty delivery means the token works', async () => {
    let auth;
    nock(BASE)
      .post('/api/v1/ingest', {})
      .reply(function () {
        auth = this.req.headers.authorization;
        return [422, { detail: [{ loc: ['body', 'kind'], msg: 'Field required' }] }];
      });
    const result = await appTester(App.authentication.test, {
      authData: { base_url: BASE, access_token: 'mycelium_cat_a1' },
    });
    expect(auth).toBe('Bearer mycelium_cat_a1');
    expect(result).toEqual({ base_url: BASE });
  });

  test('connection test: 401 is a stale token', async () => {
    nock(BASE).post('/api/v1/ingest').reply(401, { code: 'auth.token_invalid' });
    await expect(
      appTester(App.authentication.test, {
        authData: { base_url: BASE, access_token: 'mycelium_cat_dead' },
      }),
    ).rejects.toMatchObject({ name: 'RefreshAuthError' });
  });
});

describe('deliver_note', () => {
  test('body omits empty optionals and task-only fields on a note', () => {
    expect(
      buildBody({
        external_ref: 'plaud:2026-12-03T09:31:22Z',
        title: 'Call',
        text: '',
        project_tag_id: '  ',
        importance: '',
      }),
    ).toEqual({ kind: 'note', external_ref: 'plaud:2026-12-03T09:31:22Z', title: 'Call' });
  });

  test('task fields are sent, numbers as numbers', () => {
    expect(
      buildBody({ external_ref: 'r', kind: 'task', due_date: '2026-12-10', importance: '2', urgency: 3 }),
    ).toEqual({ kind: 'task', external_ref: 'r', due_date: '2026-12-10', importance: 2, urgency: 3 });
  });

  test('tags are sent as trimmed unique names, from a list or a comma string', () => {
    expect(buildBody({ external_ref: 'r', tags: [' call ', '', 'inbox', 'call'] }).tags).toEqual([
      'call',
      'inbox',
    ]);
    expect(buildBody({ external_ref: 'r', tags: 'call, inbox' }).tags).toEqual(['call', 'inbox']);
    expect(buildBody({ external_ref: 'r', tags: [] })).not.toHaveProperty('tags');
    expect(buildBody({ external_ref: 'r', tags: ' ' })).not.toHaveProperty('tags');
  });

  test('note_kind is sent when chosen', () => {
    expect(buildBody({ external_ref: 'r', note_kind: 'voice' }).note_kind).toBe('voice');
    expect(buildBody({ external_ref: 'r', note_kind: '' })).not.toHaveProperty('note_kind');
  });

  test('delivers with the bearer and returns the server answer', async () => {
    let seenBody;
    let seenAuth;
    const answer = {
      item_id: 'i',
      kind: 'note',
      external_ref: 'plaud:x',
      target_id: 't',
      outcome: 'created',
      project_tag_id: null,
    };
    nock(BASE)
      .post('/api/v1/ingest', (body) => {
        seenBody = body;
        return true;
      })
      .reply(function () {
        seenAuth = this.req.headers.authorization;
        return [200, answer];
      });
    const result = await appTester(App.creates.deliver_note.operation.perform, {
      authData: { base_url: BASE, access_token: 'mycelium_cat_a1' },
      inputData: { external_ref: 'plaud:x', title: 'T', text: 'body' },
    });
    expect(seenAuth).toBe('Bearer mycelium_cat_a1');
    expect(seenBody).toEqual({ kind: 'note', external_ref: 'plaud:x', title: 'T', text: 'body' });
    expect(result).toEqual(answer);
  });

  test('a 401 asks core to refresh', async () => {
    nock(BASE).post('/api/v1/ingest').reply(401, { code: 'auth.token_invalid', detail: 'x' });
    await expect(
      appTester(App.creates.deliver_note.operation.perform, {
        authData: { base_url: BASE, access_token: 'mycelium_cat_old' },
        inputData: { external_ref: 'r' },
      }),
    ).rejects.toMatchObject({ name: 'RefreshAuthError' });
  });

  test('a domain error surfaces its code, detail and correlation id', async () => {
    nock(BASE).post('/api/v1/ingest').reply(422, {
      code: 'ingest.kind_not_accepted',
      detail: 'This connector does not accept tasks',
      correlation_id: 'c0rr',
    });
    await expect(
      appTester(App.creates.deliver_note.operation.perform, {
        authData: { base_url: BASE, access_token: 'mycelium_cat_a1' },
        inputData: { external_ref: 'r', kind: 'task' },
      }),
    ).rejects.toThrow(
      'Mycelium refused the request (ingest.kind_not_accepted): This connector does not accept tasks [correlation c0rr]',
    );
  });
});

describe('app definition', () => {
  test('validates against the platform schema', () => {
    // zapier-platform-schema comes with core at the same version.
    const { validateAppDefinition } = require('zapier-platform-schema');
    // Functions are replaced by a stub: the schema checks the shape of the
    // definition, and a function is accepted where a function belongs.
    const results = validateAppDefinition(JSON.parse(JSON.stringify(App, (k, v) =>
      typeof v === 'function' ? { source: 'return null;' } : v)));
    expect(results.errors).toEqual([]);
  });
});
