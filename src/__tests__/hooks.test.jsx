import React, { StrictMode } from 'react';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it, vi } from 'vitest';

import { useMutation, useQuery } from '../hooks/useApi';

/**
 * The data hooks, rendered the way the application actually renders them.
 *
 * Everything here runs inside `StrictMode`, because `main.jsx` does. React 18
 * mounts, unmounts and remounts every effect in development under StrictMode,
 * and a hook that only tears state down in its cleanup is left in the torn-down
 * state afterwards. That produced a sign-in button that span for ever and never
 * showed the error the server had already returned — invisible to any test that
 * rendered without StrictMode.
 */

function MutationHarness({ action, onSuccess }) {
  const { mutate, isPending, error, data } = useMutation(action, { onSuccess });

  return (
    <div>
      <button type="button" onClick={() => mutate().catch(() => {})}>
        {isPending ? 'Working' : 'Go'}
      </button>
      {error && <p role="alert">{error.message}</p>}
      {data && <p data-testid="result">{JSON.stringify(data)}</p>}
    </div>
  );
}

describe('useMutation under StrictMode', () => {
  it('stops pending and shows the error when the action fails', async () => {
    // The exact regression: a 401 from sign-in left the button spinning.
    const action = vi.fn().mockRejectedValue(
      Object.assign(new Error('rejected'), {
        message: 'That email or password is not correct.',
      }),
    );

    render(
      <StrictMode>
        <MutationHarness action={action} />
      </StrictMode>,
    );

    await userEvent.click(screen.getByRole('button'));

    await waitFor(() =>
      expect(screen.getByRole('alert')).toHaveTextContent(
        'That email or password is not correct.',
      ),
    );
    expect(screen.getByRole('button')).toHaveTextContent('Go');
  });

  it('stops pending and exposes the result when the action succeeds', async () => {
    const action = vi.fn().mockResolvedValue({ id: 7 });
    const onSuccess = vi.fn();

    render(
      <StrictMode>
        <MutationHarness action={action} onSuccess={onSuccess} />
      </StrictMode>,
    );

    await userEvent.click(screen.getByRole('button'));

    await waitFor(() => expect(screen.getByTestId('result')).toHaveTextContent('"id":7'));
    expect(screen.getByRole('button')).toHaveTextContent('Go');
    expect(onSuccess).toHaveBeenCalledWith({ id: 7 });
  });

  it('shows pending while the action is in flight', async () => {
    let release;
    const action = vi.fn(() => new Promise((resolve) => {
      release = () => resolve({ ok: true });
    }));

    render(
      <StrictMode>
        <MutationHarness action={action} />
      </StrictMode>,
    );

    await userEvent.click(screen.getByRole('button'));
    await waitFor(() => expect(screen.getByRole('button')).toHaveTextContent('Working'));

    release();
    await waitFor(() => expect(screen.getByRole('button')).toHaveTextContent('Go'));
  });

  it('recovers after a failure, so a second attempt can succeed', async () => {
    const action = vi
      .fn()
      .mockRejectedValueOnce(Object.assign(new Error('x'), { message: 'Wrong password.' }))
      .mockResolvedValueOnce({ id: 1 });

    render(
      <StrictMode>
        <MutationHarness action={action} />
      </StrictMode>,
    );

    await userEvent.click(screen.getByRole('button'));
    await waitFor(() => expect(screen.getByRole('alert')).toBeInTheDocument());

    await userEvent.click(screen.getByRole('button'));
    await waitFor(() => expect(screen.getByTestId('result')).toBeInTheDocument());
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  });
});

function QueryHarness({ fetcher }) {
  const { data, error, isLoading } = useQuery(fetcher);

  if (isLoading) return <p>Loading</p>;
  if (error) return <p role="alert">{error.message}</p>;
  return <p data-testid="value">{data?.value}</p>;
}

describe('useQuery under StrictMode', () => {
  it('settles on data rather than loading for ever', async () => {
    const fetcher = vi.fn().mockResolvedValue({ value: 'loaded' });

    render(
      <StrictMode>
        <QueryHarness fetcher={fetcher} />
      </StrictMode>,
    );

    await waitFor(() => expect(screen.getByTestId('value')).toHaveTextContent('loaded'));
  });

  it('settles on an error rather than an empty screen', async () => {
    const fetcher = vi
      .fn()
      .mockRejectedValue(Object.assign(new Error('x'), { message: 'Could not load.' }));

    render(
      <StrictMode>
        <QueryHarness fetcher={fetcher} />
      </StrictMode>,
    );

    await waitFor(() =>
      expect(screen.getByRole('alert')).toHaveTextContent('Could not load.'),
    );
  });

  it('discards an aborted first attempt without reporting it as an error', async () => {
    // StrictMode's remount aborts the first request. That abort must not
    // surface as a failure to the user.
    const fetcher = vi.fn(({ signal }) =>
      new Promise((resolve, reject) => {
        signal.addEventListener('abort', () => {
          const abortError = new Error('aborted');
          abortError.name = 'AbortError';
          reject(abortError);
        });
        setTimeout(() => resolve({ value: 'loaded' }), 5);
      }),
    );

    render(
      <StrictMode>
        <QueryHarness fetcher={fetcher} />
      </StrictMode>,
    );

    await waitFor(() => expect(screen.getByTestId('value')).toHaveTextContent('loaded'));
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  });
});
