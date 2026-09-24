import React from 'react';
import { MemoryRouter } from 'react-router-dom';
import { act, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { beforeEach, describe, expect, it, vi } from 'vitest';

/**
 * Calling yourself.
 *
 * The person's device rings first and the customer only afterwards; the
 * screen must say which of those is happening, and offer hold and transfer
 * only once the customer is actually connected — both act on the customer's
 * leg at the carrier, which does not exist before then.
 */

vi.mock('../api/endpoints', () => ({
  calls: { get: vi.fn(), cancel: vi.fn(), dial: vi.fn(), human: vi.fn() },
  supervision: { setHold: vi.fn(), blindTransfer: vi.fn(), warmTransfer: vi.fn(), completeWarmTransfer: vi.fn() },
  telephony: { token: vi.fn(), callerIds: vi.fn(), testDevice: vi.fn() },
  auth: { listUsers: vi.fn() },
}));

const softphone = { on: vi.fn(), register: vi.fn().mockResolvedValue(undefined), destroy: vi.fn(), updateToken: vi.fn() };
vi.mock('@twilio/voice-sdk', () => ({ Device: vi.fn(() => softphone) }));

let currentUser;
vi.mock('../auth/AuthProvider', async () => {
  const actual = await vi.importActual('../auth/AuthProvider');
  return { ...actual, useAuth: () => ({ hasRole: () => true, user: currentUser, refreshUser: vi.fn() }) };
});

import { calls as callsApi, supervision as supervisionApi, telephony as telephonyApi } from '../api/endpoints';
import DialerPage from '../pages/DialerPage';

const NUMBERS = [
  { id: 11, phone_number: '+61345178341', assigned_to_user_id: 1 },
  { id: 12, phone_number: '+61345178342', assigned_to_user_id: null },
];

function renderDialer(route = '/dialer') {
  return render(
    <MemoryRouter initialEntries={[route]}>
      <DialerPage />
    </MemoryRouter>,
  );
}

const call = (overrides) => ({
  id: 77, to_number: '+61406511984', from_number: '+61345178341', kind: 'human', direction: 'outbound',
  status: 'ringing', provider_call_id: null, outcome: null, outcome_label: null, ...overrides,
});

beforeEach(() => {
  vi.clearAllMocks();
  currentUser = { id: 1, device: 'phone', phone_e164: '+61411222333' };
  telephonyApi.callerIds.mockResolvedValue(NUMBERS);
  telephonyApi.token.mockResolvedValue({ token: 'jwt' });
  supervisionApi.setHold.mockResolvedValue({ ok: true });
});

describe('calling yourself', () => {
  it('rings my phone first, from my own number, and says what to do', async () => {
    callsApi.human.mockResolvedValue(call());
    callsApi.get.mockResolvedValue(call());

    renderDialer();
    await userEvent.click(screen.getByRole('button', { name: /Call myself/i }));
    await userEvent.type(screen.getByLabelText(/Number to call/i), '+61406511984');
    await screen.findByLabelText(/Call from/i);
    await userEvent.click(screen.getByRole('button', { name: /^Call .* from my phone/i }));

    await waitFor(() => expect(callsApi.human).toHaveBeenCalled());
    expect(callsApi.human.mock.calls[0][0]).toEqual({
      phone: '+61406511984',
      contact_id: undefined,
      caller_id_number_id: 11,
      device: 'phone',
    });
    expect(await screen.findByText(/Your phone rings. Answer and press 1/i)).toBeInTheDocument();
    // Nothing to hold or transfer yet: the customer has not been dialled.
    expect(screen.getByRole('button', { name: /Hold/i })).toBeDisabled();
    expect(screen.getByRole('button', { name: /Transfer/i })).toBeDisabled();
  });

  it('reports the customer ringing, then connected, and only then offers hold', async () => {
    callsApi.human.mockResolvedValue(call());
    callsApi.get
      .mockResolvedValueOnce(call({ provider_call_id: 'CA-2' }))
      .mockResolvedValue(call({ provider_call_id: 'CA-2', status: 'in_progress' }));

    renderDialer('/dialer?to=%2B61406511984&contact=5');
    await screen.findByLabelText(/Call from/i);
    await userEvent.click(screen.getByRole('button', { name: /^Call .* from my phone/i }));

    expect(callsApi.human.mock.calls[0][0]).toMatchObject({ contact_id: 5, phone: undefined });
    expect(await screen.findByText(/customer is being rung/i)).toBeInTheDocument();
    // The next poll, two seconds on, reports the customer connected.
    await waitFor(() => expect(screen.getByRole('button', { name: /Hold/i })).toBeEnabled(), { timeout: 5000 });

    await userEvent.click(screen.getByRole('button', { name: /Hold/i }));
    await waitFor(() => expect(supervisionApi.setHold).toHaveBeenCalledWith(77, true));
  });

  it('shows why an unanswered call ended, in the platform’s words', async () => {
    callsApi.human.mockResolvedValue(call());
    callsApi.get.mockResolvedValue(
      call({ status: 'cancelled', outcome: 'cancelled', outcome_label: 'Your device did not answer, so the customer was not called.' }),
    );

    renderDialer('/dialer?to=%2B61406511984');
    await screen.findByLabelText(/Call from/i);
    await userEvent.click(screen.getByRole('button', { name: /^Call .* from my phone/i }));

    expect(await screen.findByText(/Your device did not answer/i)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /^Call .* from my phone/i })).toBeInTheDocument();
  });

  it('ends the call through the platform so both legs are hung up', async () => {
    callsApi.human.mockResolvedValue(call());
    callsApi.get.mockResolvedValue(call({ provider_call_id: 'CA-2', status: 'in_progress' }));
    callsApi.cancel.mockResolvedValue({ ok: true });

    renderDialer('/dialer?to=%2B61406511984');
    await screen.findByLabelText(/Call from/i);
    await userEvent.click(screen.getByRole('button', { name: /^Call .* from my phone/i }));
    await userEvent.click(await screen.findByRole('button', { name: /End/i }));

    await waitFor(() => expect(callsApi.cancel).toHaveBeenCalledWith(77));
  });

  it('says the device is not set up instead of failing at the carrier', async () => {
    currentUser = { id: 1, device: 'phone', phone_e164: null };
    renderDialer('/dialer?to=%2B61406511984');

    expect(await screen.findByText(/That device has no number saved yet/i)).toBeInTheDocument();
    await screen.findByLabelText(/Call from/i);
    expect(screen.getByRole('button', { name: /^Call .* from my phone/i })).toBeDisabled();
  });

  it('as a browser device, registers the softphone to answer rather than to dial', async () => {
    currentUser = { id: 1, device: 'browser' };
    renderDialer('/dialer?to=%2B61406511984');

    await waitFor(() => expect(softphone.register).toHaveBeenCalled());
    const events = Object.fromEntries(softphone.on.mock.calls);
    expect(events).toHaveProperty('incoming');
    // The carrier confirms registration; the mock has to say so itself.
    await act(async () => events.registered());
    expect(await screen.findByText('Ready')).toBeInTheDocument();
  });
});


describe('choosing where to be rung', () => {
  it('lets me pick this browser on the Dialer when my phone is not saved', async () => {
    currentUser = { id: 1, device: 'phone', phone_e164: null };
    callsApi.human.mockResolvedValue(call());
    callsApi.get.mockResolvedValue(call());

    renderDialer('/dialer?to=%2B61406511984');
    const ringMe = await screen.findByLabelText(/Ring me on/i);
    expect(within(ringMe).getByRole('option', { name: /My phone \(add it in Settings\)/ })).toBeDisabled();

    await userEvent.selectOptions(ringMe, 'browser');
    await screen.findByLabelText(/Call from/i);
    await userEvent.click(screen.getByRole('button', { name: /^Call .* from this browser/i }));

    await waitFor(() => expect(callsApi.human).toHaveBeenCalled());
    expect(callsApi.human.mock.calls[0][0]).toMatchObject({ device: 'browser' });
  });
});
