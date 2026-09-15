import React, {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useState,
} from 'react';
import {
  clearTokens,
  getRefreshToken,
  hasStoredSession,
  onSessionEnded,
  setTokens,
} from '../api/client';
import { auth as authApi } from '../api/endpoints';

/**
 * Session state for the application.
 *
 * The refresh token is now kept and used. Previously it was discarded at login,
 * so every session died silently after sixty minutes: requests began returning
 * 401 and screens rendered empty because nothing inspected the status.
 */

const AuthContext = createContext(null);

/** Ordered, so a check is "at least this role" rather than a list of equals. */
const ROLE_RANK = { agent: 10, supervisor: 20, admin: 30 };

export function AuthProvider({ children }) {
  const [user, setUser] = useState(null);
  const [status, setStatus] = useState(hasStoredSession() ? 'loading' : 'signed-out');

  const applySession = useCallback((session) => {
    setTokens({
      accessToken: session.access_token,
      refreshToken: session.refresh_token,
    });
    setUser(session.user);
    setStatus('signed-in');
    return session.user;
  }, []);

  const signOutLocally = useCallback(() => {
    clearTokens();
    setUser(null);
    setStatus('signed-out');
  }, []);

  // The client tells us once when a refresh has failed, so the app can move to
  // the sign-in screen instead of sitting on a dead session.
  useEffect(() => onSessionEnded(signOutLocally), [signOutLocally]);

  // Restore a session on load. The access token lives in memory only, so a
  // reload always starts by exchanging the stored refresh token.
  useEffect(() => {
    let cancelled = false;
    const refreshToken = getRefreshToken();
    if (!refreshToken) return undefined;

    (async () => {
      try {
        const session = await authApi.refresh(refreshToken);
        if (!cancelled) applySession(session);
      } catch {
        if (!cancelled) signOutLocally();
      }
    })();

    return () => {
      cancelled = true;
    };
  }, [applySession, signOutLocally]);

  const login = useCallback(
    async (email, password) => applySession(await authApi.login(email, password)),
    [applySession],
  );

  const register = useCallback(
    async (payload) => applySession(await authApi.register(payload)),
    [applySession],
  );

  const logout = useCallback(async () => {
    const refreshToken = getRefreshToken();
    // Revoke server-side so the token cannot be reused, but never let a failed
    // revoke keep somebody signed in on this device.
    if (refreshToken) {
      try {
        await authApi.logout(refreshToken);
      } catch {
        /* proceed */
      }
    }
    signOutLocally();
  }, [signOutLocally]);

  const refreshUser = useCallback(async () => {
    const current = await authApi.me();
    setUser(current);
    return current;
  }, []);

  const value = useMemo(
    () => ({
      user,
      status,
      isAuthenticated: status === 'signed-in',
      isLoading: status === 'loading',
      login,
      register,
      logout,
      refreshUser,
      /** True when the signed-in user holds `role` or anything above it. */
      hasRole: (role) => (ROLE_RANK[user?.role] || 0) >= (ROLE_RANK[role] || 0),
    }),
    [user, status, login, register, logout, refreshUser],
  );

  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>;
}

export function useAuth() {
  const context = useContext(AuthContext);
  if (!context) throw new Error('useAuth must be used inside AuthProvider');
  return context;
}
