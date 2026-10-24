import { useCallback, useEffect, useRef, useState } from 'react';

/**
 * Data fetching.
 *
 * Small on purpose. Every screen previously repeated the same twenty lines of
 * `useState` + `useEffect` + `fetch` + `try/catch`, and each one handled
 * loading, errors and cleanup slightly differently — several not at all, which
 * is why a failed request showed an empty table rather than a message.
 *
 * Three behaviours worth naming:
 *
 *   - **In-flight requests are aborted** when the component unmounts or the
 *     inputs change, so a slow response cannot overwrite a newer one.
 *   - **Refetching keeps the previous data on screen** instead of flashing a
 *     spinner, which matters for a polled list that updates every few seconds.
 *   - **Polling pauses when the tab is hidden.** The old dashboard polled every
 *     thirty seconds forever, including in background tabs nobody was looking
 *     at, multiplied by every tab a user had open.
 */

export function useQuery(fetcher, { deps = [], enabled = true, pollMs = 0 } = {}) {
  const [state, setState] = useState({ data: null, error: null, isLoading: enabled });
  const controllerRef = useRef(null);
  const fetcherRef = useRef(fetcher);
  fetcherRef.current = fetcher;

  const run = useCallback(
    async ({ quiet = false } = {}) => {
      controllerRef.current?.abort();
      const controller = new AbortController();
      controllerRef.current = controller;

      if (!quiet) setState((prev) => ({ ...prev, isLoading: true, error: null }));

      try {
        const data = await fetcherRef.current({ signal: controller.signal });
        if (!controller.signal.aborted) {
          setState({ data, error: null, isLoading: false });
        }
        return data;
      } catch (error) {
        if (error?.name === 'AbortError' || controller.signal.aborted) return undefined;
        setState((prev) => ({ data: prev.data, error, isLoading: false }));
        return undefined;
      }
    },
    [],
  );

  useEffect(() => {
    if (!enabled) {
      setState({ data: null, error: null, isLoading: false });
      return undefined;
    }
    run();
    return () => controllerRef.current?.abort();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [enabled, run, ...deps]);

  useEffect(() => {
    if (!enabled || !pollMs) return undefined;

    let timer = null;
    const tick = () => {
      // A hidden tab is not being read; polling it spends the user's battery
      // and our rate limit for nothing.
      if (document.visibilityState === 'visible') run({ quiet: true });
    };

    const start = () => {
      timer = setInterval(tick, pollMs);
    };
    const stop = () => {
      if (timer) clearInterval(timer);
      timer = null;
    };

    const onVisibilityChange = () => {
      if (document.visibilityState === 'visible') {
        run({ quiet: true });
        if (!timer) start();
      } else {
        stop();
      }
    };

    if (document.visibilityState === 'visible') start();
    document.addEventListener('visibilitychange', onVisibilityChange);
    return () => {
      stop();
      document.removeEventListener('visibilitychange', onVisibilityChange);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [enabled, pollMs, run, ...deps]);

  return {
    ...state,
    refetch: run,
    /** True only on the very first load, so a poll does not blank the screen. */
    isInitialLoad: state.isLoading && state.data === null,
  };
}

/**
 * An action that changes something.
 *
 * Tracks its own pending and error state so a button can disable itself and
 * show what went wrong, instead of every page reinventing `const [saving,
 * setSaving] = useState(false)`.
 */
export function useMutation(action, { onSuccess, onError } = {}) {
  // `data` holds the last successful result, so a caller that needs to render
  // what the action returned — a search result, a rotation's explanation —
  // does not have to shadow it in its own useState.
  const [state, setState] = useState({ isPending: false, error: null, data: null });
  // Set on *every* mount, not just declared true once. StrictMode mounts,
  // unmounts and remounts each effect in development; a ref that is only
  // cleared by the cleanup stays false after that remount, and every state
  // update guarded by it is silently skipped — leaving a button spinning for
  // ever and its error invisible.
  const mountedRef = useRef(true);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  const mutate = useCallback(
    async (...args) => {
      setState((previous) => ({ ...previous, isPending: true, error: null }));
      try {
        const result = await action(...args);
        if (mountedRef.current) setState({ isPending: false, error: null, data: result });
        onSuccess?.(result);
        return result;
      } catch (error) {
        if (mountedRef.current) {
          setState((previous) => ({ ...previous, isPending: false, error }));
        }
        onError?.(error);
        // Rethrown so a caller that needs to branch can, while a caller that
        // only needs the error state can ignore it.
        throw error;
      }
    },
    [action, onSuccess, onError],
  );

  return {
    mutate,
    data: state.data,
    isPending: state.isPending,
    error: state.error,
    reset: () => setState({ isPending: false, error: null, data: null }),
  };
}

/** Offset pagination state, shared by every list screen. */
export function usePagination(initialLimit = 25) {
  const [limit, setLimit] = useState(initialLimit);
  const [offset, setOffset] = useState(0);

  return {
    limit,
    offset,
    setLimit: (value) => {
      setLimit(value);
      setOffset(0);
    },
    next: () => setOffset((current) => current + limit),
    previous: () => setOffset((current) => Math.max(0, current - limit)),
    reset: () => setOffset(0),
  };
}

/** Delays a fast-changing value — used so typing in a search box does not
 *  issue a request per keystroke. */
export function useDebounced(value, delayMs = 300) {
  const [debounced, setDebounced] = useState(value);

  useEffect(() => {
    const timer = setTimeout(() => setDebounced(value), delayMs);
    return () => clearTimeout(timer);
  }, [value, delayMs]);

  return debounced;
}
