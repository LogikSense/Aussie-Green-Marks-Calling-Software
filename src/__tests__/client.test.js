import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

/**
 * The HTTP client's session handling.
 *
 * This is the riskiest logic in the frontend and the reason the previous
 * application's sessions died silently at sixty minutes. The behaviours below
 * are the ones that are easy to get subtly wrong and impossible to notice by
 * clicking around — particularly the single-flight refresh, since the backend
 * treats a replayed refresh token as a compromise and revokes the whole
 * session family.
 */

let api;
let client;

async function loadClient() {
  // Fresh module per test: the client holds the access token in module scope.
  vi.resetModules();
  const module = await import('../api/client');
  api = module.api;
  client = module;
  return module;
}

function jsonResponse(body, { status = 200 } = {}) {
  return {
    ok: status >= 200 && status < 300,
    status,
    headers: new Headers({ 'content-type': 'application/json' }),
    json: async () => body,
    text: async () => JSON.stringify(body),
  };
}

function errorResponse(status, code, message) {
  return jsonResponse({ error: { code, message } }, { status });
}

beforeEach(async () => {
  localStorage.clear();
  await loadClient();
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe('authentication headers', () => {
  it('sends the access token once it is set', async () => {
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse({ items: [] }));
    vi.stubGlobal('fetch', fetchMock);

    client.setTokens({ accessToken: 'access-1', refreshToken: 'refresh-1' });
    await api.get('/contacts');

    const [, options] = fetchMock.mock.calls[0];
    expect(options.headers.Authorization).toBe('Bearer access-1');
  });

  it('sends no authorization header when signed out', async () => {
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse({}));
    vi.stubGlobal('fetch', fetchMock);

    await api.get('/health');

    const [, options] = fetchMock.mock.calls[0];
    expect(options.headers.Authorization).toBeUndefined();
  });

  it('builds query strings, omitting empty values', async () => {
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse({}));
    vi.stubGlobal('fetch', fetchMock);

    await api.get('/contacts', {
      query: { limit: 25, offset: 0, search: '', missing: null, tags: ['a', 'b'] },
    });

    const [url] = fetchMock.mock.calls[0];
    expect(url).toContain('limit=25');
    expect(url).toContain('offset=0');
    expect(url).toContain('tags=a&tags=b');
    expect(url).not.toContain('search=');
    expect(url).not.toContain('missing');
  });
});

describe('refreshing an expired session', () => {
  it('refreshes on a 401 and retries the original request', async () => {
    const fetchMock = vi
      .fn()
      // The original request, with an expired token.
      .mockResolvedValueOnce(errorResponse(401, 'unauthenticated', 'Sign in to continue.'))
      // The refresh.
      .mockResolvedValueOnce(
        jsonResponse({ access_token: 'access-2', refresh_token: 'refresh-2' }),
      )
      // The retry.
      .mockResolvedValueOnce(jsonResponse({ items: ['contact'] }));
    vi.stubGlobal('fetch', fetchMock);

    client.setTokens({ accessToken: 'expired', refreshToken: 'refresh-1' });
    const result = await api.get('/contacts');

    expect(result).toEqual({ items: ['contact'] });
    expect(fetchMock).toHaveBeenCalledTimes(3);

    // The retry carries the new token, not the expired one.
    const [, retryOptions] = fetchMock.mock.calls[2];
    expect(retryOptions.headers.Authorization).toBe('Bearer access-2');

    // And the rotated refresh token is stored for next time.
    expect(client.getRefreshToken()).toBe('refresh-2');
  });

  it('refreshes only once for concurrent 401s', async () => {
    // The backend revokes the whole token family if a rotated refresh token is
    // presented again, so firing one refresh per in-flight request would sign
    // the user out rather than recover them.
    let refreshCalls = 0;

    // Distinguishes a first attempt (expired token) from a retry (fresh one),
    // so the retries are genuinely exercised rather than short-circuited.
    const fetchMock = vi.fn(async (url, options) => {
      if (String(url).includes('/auth/refresh')) {
        refreshCalls += 1;
        await new Promise((resolve) => setTimeout(resolve, 10));
        return jsonResponse({ access_token: 'access-2', refresh_token: 'refresh-2' });
      }
      if (options.headers.Authorization === 'Bearer expired') {
        return errorResponse(401, 'unauthenticated', 'Sign in to continue.');
      }
      return jsonResponse({ path: String(url) });
    });
    vi.stubGlobal('fetch', fetchMock);

    client.setTokens({ accessToken: 'expired', refreshToken: 'refresh-1' });

    const results = await Promise.all([
      api.get('/contacts'),
      api.get('/calls'),
      api.get('/campaigns'),
    ]);

    expect(results).toHaveLength(3);
    expect(refreshCalls).toBe(1);
  });

  it('gives up and ends the session when the refresh is rejected', async () => {
    const onEnded = vi.fn();
    client.onSessionEnded(onEnded);

    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(errorResponse(401, 'unauthenticated', 'Sign in to continue.'))
      .mockResolvedValueOnce(errorResponse(401, 'unauthenticated', 'Session expired.'));
    vi.stubGlobal('fetch', fetchMock);

    client.setTokens({ accessToken: 'expired', refreshToken: 'stale' });

    await expect(api.get('/contacts')).rejects.toMatchObject({ status: 401 });
    expect(onEnded).toHaveBeenCalledTimes(1);
    expect(client.getRefreshToken()).toBeNull();
  });

  it('does not attempt a refresh for the auth endpoints themselves', async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValue(errorResponse(401, 'unauthenticated', 'That email or password is not correct.'));
    vi.stubGlobal('fetch', fetchMock);

    client.setTokens({ accessToken: null, refreshToken: 'refresh-1' });

    await expect(api.post('/auth/login', { email: 'a@b.co', password: 'x' })).rejects.toThrow();
    // A wrong password must surface as a wrong password, not trigger a refresh.
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it('does not retry more than once', async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(errorResponse(401, 'unauthenticated', 'expired'))
      .mockResolvedValueOnce(
        jsonResponse({ access_token: 'access-2', refresh_token: 'refresh-2' }),
      )
      // The retry is also rejected: this must stop, not loop.
      .mockResolvedValueOnce(errorResponse(401, 'unauthenticated', 'still expired'));
    vi.stubGlobal('fetch', fetchMock);

    client.setTokens({ accessToken: 'expired', refreshToken: 'refresh-1' });

    await expect(api.get('/contacts')).rejects.toMatchObject({ status: 401 });
    expect(fetchMock).toHaveBeenCalledTimes(3);
  });
});

describe('errors', () => {
  it('unwraps the API error envelope into a usable message', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue(
        jsonResponse(
          {
            error: {
              code: 'insufficient_credit',
              message: 'Not enough credit. Top up to continue calling.',
            },
          },
          { status: 402 },
        ),
      ),
    );

    await expect(api.post('/calls/dial', {})).rejects.toMatchObject({
      status: 402,
      code: 'insufficient_credit',
      message: 'Not enough credit. Top up to continue calling.',
    });
  });

  it('exposes field errors from a validation failure', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue(
        jsonResponse(
          {
            error: {
              code: 'validation_failed',
              message: 'Some fields need attention.',
              details: { fields: [{ field: 'email', message: 'Invalid email' }] },
            },
          },
          { status: 422 },
        ),
      ),
    );

    try {
      await api.post('/auth/register', {});
      expect.unreachable('should have thrown');
    } catch (error) {
      expect(error.isValidation).toBe(true);
      expect(error.fieldErrors).toEqual({ email: 'Invalid email' });
    }
  });

  it('reports a network failure as its own error, not a server error', async () => {
    vi.stubGlobal('fetch', vi.fn().mockRejectedValue(new TypeError('Failed to fetch')));

    await expect(api.get('/contacts')).rejects.toMatchObject({
      status: 0,
      code: 'network_unavailable',
    });
  });

  it('does not surface a raw HTML body when a proxy fails', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue({
        ok: false,
        status: 502,
        headers: new Headers({ 'content-type': 'text/html' }),
        json: async () => {
          throw new Error('not json');
        },
        text: async () => '<html><body>502 Bad Gateway</body></html>',
      }),
    );

    await expect(api.get('/contacts')).rejects.toMatchObject({
      status: 502,
      message: 'Something went wrong on our side. Try again in a moment.',
    });
  });

  it('propagates an abort without turning it into an error state', async () => {
    const abortError = new Error('aborted');
    abortError.name = 'AbortError';
    vi.stubGlobal('fetch', vi.fn().mockRejectedValue(abortError));

    await expect(api.get('/contacts')).rejects.toMatchObject({ name: 'AbortError' });
  });
});

describe('token storage', () => {
  it('keeps the access token out of storage', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(jsonResponse({})));
    client.setTokens({ accessToken: 'access-secret', refreshToken: 'refresh-1' });

    const stored = JSON.stringify(localStorage);
    expect(stored).not.toContain('access-secret');
    expect(client.getRefreshToken()).toBe('refresh-1');
  });

  it('clears both on sign-out', async () => {
    client.setTokens({ accessToken: 'access-1', refreshToken: 'refresh-1' });
    client.clearTokens();

    expect(client.getRefreshToken()).toBeNull();
    expect(client.hasStoredSession()).toBe(false);
  });
});
