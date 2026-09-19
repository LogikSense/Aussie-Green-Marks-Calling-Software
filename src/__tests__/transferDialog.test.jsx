import React, { StrictMode } from 'react';
import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('../api/endpoints', () => ({
  auth: { listUsers: vi.fn() },
  campaigns: { get: vi.fn() },
  settings: { get: vi.fn() },
  supervision: { blindTransfer: vi.fn(), warmTransfer: vi.fn(), completeWarmTransfer: vi.fn() },
}));

let role = 'supervisor';
vi.mock('../auth/AuthProvider', async () => {
  const actual = await vi.importActual('../auth/AuthProvider');
  return {
    ...actual,
    useAuth: () => ({ user: { id: 1 }, hasRole: (required) => role !== 'agent' || required === 'agent' }),
  };
});

import {
  auth as authApi,
  campaigns as campaignsApi,
  settings as settingsApi,
  supervision as supervisionApi,
} from '../api/endpoints';
import TransferDialog from '../components/calls/TransferDialog';

const SALES = { label: 'Sales team', target: 'sip:sales@pbx.example.com', description: 'pricing', warm: false };
const MANAGER = { label: 'Duty manager', target: '+61406511984', description: 'angry', warm: true };

function open(props = {}) {
  return render(
    <StrictMode>
      <TransferDialog open onClose={() => {}} callId={42} campaignId={7} {...props} />
    </StrictMode>,
  );
}

beforeEach(() => {
  vi.clearAllMocks();
  role = 'supervisor';
  settingsApi.get.mockResolvedValue({ handoff_settings: { destinations: [MANAGER] } });
  campaignsApi.get.mockResolvedValue({ handoff_settings: { destinations: [SALES, MANAGER] } });
  authApi.listUsers.mockResolvedValue([{ id: 2, full_name: 'Priya', email: 'p@example.com' }]);
});

describe('presets', () => {
  it('offers the campaign and organisation hand-off destinations, without repeats', async () => {
    open();
    // The campaign's own destination (only it has "Sales team") and the one
    // both sets share, which must appear once.
    // The button is named by its own text, not by the group's title.
    await screen.findByRole('button', { name: 'Sales team' });
    await waitFor(() => expect(screen.getAllByRole('button', { name: 'Duty manager' })).toHaveLength(1));
  });

  it('a preset fills the target and, for a warm destination, the mode', async () => {
    open();
    await userEvent.click(await screen.findByRole('button', { name: 'Duty manager' }));
    expect(screen.getByLabelText('Phone number')).toHaveValue('+61406511984');
    expect(screen.getByLabelText('Transfer mode')).toHaveValue('warm');
  });
});

describe('sending the call', () => {
  it('a straight-through transfer to a SIP address sends exactly that', async () => {
    supervisionApi.blindTransfer.mockResolvedValue({ transfer_id: 1, status: 'bridged' });
    open();
    await userEvent.type(await screen.findByLabelText('SIP address'), 'sip:2001@pbx.example.com');
    await userEvent.click(screen.getByRole('button', { name: /Transfer now/ }));

    await waitFor(() =>
      expect(supervisionApi.blindTransfer).toHaveBeenCalledWith({
        call_id: 42,
        notes: undefined,
        target_sip_uri: 'sip:2001@pbb.example.com'.replace('pbb', 'pbx'),
      }),
    );
  });

  it('a warm transfer consults first, then connects or takes the caller back', async () => {
    supervisionApi.warmTransfer.mockResolvedValue({ transfer_id: 9, status: 'consulting' });
    supervisionApi.completeWarmTransfer.mockResolvedValue({ transfer_id: 9, status: 'bridged' });
    open();
    await userEvent.type(await screen.findByLabelText('SIP address'), 'sip:2001@pbx.example.com');
    await userEvent.selectOptions(screen.getByLabelText('Transfer mode'), 'warm');
    await userEvent.click(screen.getByRole('button', { name: /Call them first/ }));

    await screen.findByRole('button', { name: /Connect the caller/ });
    expect(screen.getByRole('button', { name: /take the caller back/ })).toBeInTheDocument();

    await userEvent.click(screen.getByRole('button', { name: /Connect the caller/ }));
    await waitFor(() => expect(supervisionApi.completeWarmTransfer).toHaveBeenCalledWith(9, true));
  });

  it('cannot be sent with no target', async () => {
    open();
    await screen.findByLabelText('SIP address');
    expect(screen.getByRole('button', { name: /Transfer now/ })).toBeDisabled();
  });
});

describe('who can be chosen', () => {
  it('lists colleagues for a supervisor', async () => {
    open();
    const kinds = await screen.findByLabelText('Destination kind');
    expect(within(kinds).getByRole('option', { name: 'Colleague' })).toBeInTheDocument();
    await userEvent.selectOptions(kinds, 'user');
    expect(await screen.findByRole('option', { name: 'Priya' })).toBeInTheDocument();
  });

  it('does not offer colleagues to an agent, and never asks for the team', async () => {
    role = 'agent';
    open();
    const kinds = await screen.findByLabelText('Destination kind');
    expect(within(kinds).queryByRole('option', { name: 'Colleague' })).not.toBeInTheDocument();
    expect(authApi.listUsers).not.toHaveBeenCalled();
  });
});
