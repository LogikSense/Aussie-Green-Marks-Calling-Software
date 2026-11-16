/**
 * The single HTTP layer.
 *
 * Every request in the application goes through here. Previously `fetch` with
 * hand-assembled headers appeared in nineteen components, none of which looked
 * at the status code — so when the access token expired at the sixty-minute
 * mark, screens simply rendered empty instead of refreshing or redirecting.
 *
 * What this handles that individual call sites cannot:
 *
 *   - **Refresh on 401, once.** Concurrent requests that all get a 401 wait on
 *     a single refresh rather than firing one each and invalidating the token
 *     family (the backend treats a replayed refresh token as a compromise and
 *     revokes the whole session).
 *   - **Session end.** When refresh fails, subscribers are told once, so the
 *     app can redirect instead of leaving a half-authenticated screen.
 *   - **Errors as values.** The API's error envelope is unwrapped into an
 *     ApiError carrying a message written for the user, so no component has to
 *     dig through `error.detail` or invent its own wording.
 *
 * Token storage: the access token is held in memory only, so it is gone when
 * the tab closes and never sits in storage where a stray script can read it at
 * rest. The refresh token needs to survive a reload, so it lives in
 * localStorage — the usual SPA trade-off. Moving both to httpOnly cookies
 * would be stronger still and requires CSRF protection on the API side.
 */

const API_BASE = (import.meta.env.VITE_API_URL || '').replace(/\/$/, '');
const REFRESH_TOKEN_KEY = 'outcalling.refresh_token';

/** Endpoints that must never trigger a refresh attempt — they *are* the auth flow. */
const AUTH_PATHS = ['/auth/login', '/auth/register', '/auth/refresh', '/auth/reset-password'];

export class ApiError extends Error {
  constructor({ status, code, message, details, reference }) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
    this.code = code;
    this.details = details || {};
    this.reference = reference;
  }

  /** Field-level messages from a validation failure, keyed by field name. */
  get fieldErrors() {
    const fields = this.details?.fields;
    if (!Array.isArray(fields)) return {};
    return Object.fromEntries(fields.map(({ field, message }) => [field, message]));
  }

  get isValidation() {
    return this.status === 422 || this.code === 'validation_failed';
  }

  get isNotConfigured() {
    return this.code === 'provider_not_configured';
  }

  get isPaymentRequired() {
    return this.status === 402;
  }
}

/** Raised when the network never delivered the request. */
export class NetworkError extends ApiError {
  constructor() {
    super({
      status: 0,
      code: 'network_unavailable',
      message: 'Could not reach the server. Check your connection and try again.',
    });
    this.name = 'NetworkError';
  }
}

// ---------------------------------------------------------------- session
let accessToken = null;
let refreshPromise = null;
const sessionEndedListeners = new Set();

export function setTokens({ accessToken: access, refreshToken }) {
  accessToken = access || null;
  if (refreshToken) {
    localStorage.setItem(REFRESH_TOKEN_KEY, refreshToken);
  }
}

export function clearTokens() {
  accessToken = null;
  localStorage.removeItem(REFRESH_TOKEN_KEY);
}

export function getRefreshToken() {
  try {
    return localStorage.getItem(REFRESH_TOKEN_KEY);
  } catch {
    // Private browsing with storage disabled: the session simply will not
    // survive a reload, which is better than throwing on every request.
    return null;
  }
}

export function hasStoredSession() {
  return Boolean(getRefreshToken());
}

/** Notified once when the session cannot be recovered. */
export function onSessionEnded(listener) {
  sessionEndedListeners.add(listener);
  return () => sessionEndedListeners.delete(listener);
}

function endSession() {
  clearTokens();
  sessionEndedListeners.forEach((listener) => listener());
}

// ---------------------------------------------------------------- refresh
async function refreshSession() {
  const refreshToken = getRefreshToken();
  if (!refreshToken) {
    endSession();
    return null;
  }

  // Single-flight: every caller that hits a 401 awaits the same refresh.
  if (!refreshPromise) {
    refreshPromise = (async () => {
      try {
        const response = await fetch(`${API_BASE}/api/v1/auth/refresh`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ refresh_token: refreshToken }),
        });
        if (!response.ok) {
          endSession();
          return null;
        }
        const session = await response.json();
        setTokens({
          accessToken: session.access_token,
          refreshToken: session.refresh_token,
        });
        return session;
      } catch {
        endSession();
        return null;
      } finally {
        // Cleared in a microtask so waiters resolve against this attempt
        // rather than starting a second one.
        queueMicrotask(() => {
          refreshPromise = null;
        });
      }
    })();
  }

  return refreshPromise;
}

// ---------------------------------------------------------------- requests
function buildUrl(path, query) {
  const url = `${API_BASE}/api/v1${path}`;
  if (!query) return url;

  const params = new URLSearchParams();
  Object.entries(query).forEach(([key, value]) => {
    if (value === undefined || value === null || value === '') return;
    if (Array.isArray(value)) {
      value.forEach((item) => params.append(key, String(item)));
    } else {
      params.append(key, String(value));
    }
  });
  const queryString = params.toString();
  return queryString ? `${url}?${queryString}` : url;
}

async function toApiError(response) {
  let payload = null;
  try {
    payload = await response.json();
  } catch {
    payload = null;
  }

  const envelope = payload?.error;
  return new ApiError({
    status: response.status,
    code: envelope?.code || 'error',
    message:
      envelope?.message ||
      // A body we cannot parse is a server or proxy failure; say so plainly
      // rather than surfacing raw HTML.
      (response.status >= 500
        ? 'Something went wrong on our side. Try again in a moment.'
        : 'That request could not be completed.'),
    details: envelope?.details,
    reference: envelope?.reference,
  });
}

async function send(method, path, { body, query, signal, isRetry = false, formData } = {}) {
  const headers = {};
  if (accessToken) headers.Authorization = `Bearer ${accessToken}`;
  if (body !== undefined && !formData) headers['Content-Type'] = 'application/json';

  let response;
  try {
    response = await fetch(buildUrl(path, query), {
      method,
      headers,
      body: formData || (body !== undefined ? JSON.stringify(body) : undefined),
      signal,
    });
  } catch (error) {
    if (error?.name === 'AbortError') throw error;
    throw new NetworkError();
  }

  const isAuthEndpoint = AUTH_PATHS.some((authPath) => path.startsWith(authPath));

  if (response.status === 401 && !isRetry && !isAuthEndpoint) {
    const session = await refreshSession();
    if (session) {
      return send(method, path, { body, query, signal, formData, isRetry: true });
    }
    throw await toApiError(response);
  }

  if (!response.ok) {
    throw await toApiError(response);
  }

  if (response.status === 204 || response.headers.get('content-length') === '0') {
    return null;
  }

  const contentType = response.headers.get('content-type') || '';
  return contentType.includes('application/json') ? response.json() : response.text();
}

/** An API path for an element that does not use the API client, such as audio. */
export function resolveApiUrl(url) {
  if (!url) return '';
  if (/^[a-z][a-z0-9+.-]*:/i.test(url)) return url;
  if (url.startsWith('/')) return `${API_BASE}${url}`;
  return url;
}

export const api = {
  get: (path, options) => send('GET', path, options),
  post: (path, body, options) => send('POST', path, { ...options, body }),
  put: (path, body, options) => send('PUT', path, { ...options, body }),
  patch: (path, body, options) => send('PATCH', path, { ...options, body }),
  delete: (path, options) => send('DELETE', path, options),
  upload: (path, formData, options) => send('POST', path, { ...options, formData }),
};
