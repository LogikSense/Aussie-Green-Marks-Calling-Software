import React from 'react';
import { MemoryRouter } from 'react-router-dom';
import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('../api/endpoints', () => ({
  automations: { events: vi.fn(), list: vi.fn(), create: vi.fn(), update: vi.fn(), remove: vi.fn(), runs: vi.fn() },
  campaigns: { list: vi.fn() },
  contacts: { statuses: vi.fn() },
}));
vi.mock('../auth/AuthProvider', async () => {
  const actual = await vi.importActual('../auth/AuthProvider');
  return { ...actual, useAuth: () => ({ user: { id: 1 }, hasRole: () => true }) };
});

import { automations as automationsApi, campaigns as campaignsApi, contacts as contactsApi } from '../api/endpoints';
import AutomationsPage from '../pages/AutomationsPage';

const CATALOGUE = [
  {
    event: 'call.completed',
    description: 'A call ended and its outcome is known.',
    fields: [{ path: 'outcome', type: 'enum' }, { path: 'duration_seconds', type: 'number' }],
    actions: ['add_to_campaign', 'set_contact_status', 'add_to_do_not_call', 'send_webhook'],
  },
  {
    event: 'wallet.low',
    description: 'The balance fell to the threshold.',
    fields: [{ path: 'balance', type: 'string' }],
    actions: ['send_webhook'],
  },
];
const page = (items) => ({ items, total: items.length, limit: 25, offset: 0 });

beforeEach(() => {
  vi.clearAllMocks();
  automationsApi.events.mockResolvedValue(CATALOGUE);
  automationsApi.runs.mockResolvedValue(page([]));
  campaignsApi.list.mockResolvedValue(page([{ id: 7, name: 'Follow-up', status: 'paused' }]));
  contactsApi.statuses.mockResolvedValue(['new']);
});

function open() {
  return render(
    <MemoryRouter>
      <AutomationsPage />
    </MemoryRouter>,
  );
}

describe('rules', () => {
  it('reads each rule back as one sentence', async () => {
    automationsApi.list.mockResolvedValue(
      page([
        {
          id: 1, name: 'Voicemail → follow-up', enabled: true, event: 'call.completed',
          conditions: [{ field: 'outcome', op: 'in', value: ['voicemail', 'no_answer'] }],
          action: 'add_to_campaign', action_params: { campaign_id: 7 }, run_count: 3, last_run_at: '2026-09-21T10:00:00Z',
        },
      ]),
    );
    open();
    expect(await screen.findByText(/When a call ended and its outcome is known, if outcome is one of voicemail, no_answer, add the contact to a campaign\./)).toBeInTheDocument();
  });

  it('offers only the fields and actions the chosen event carries, and sends typed conditions', async () => {
    automationsApi.list.mockResolvedValue(page([]));
    automationsApi.create.mockResolvedValue({ id: 2 });
    open();
    await userEvent.click(await screen.findByRole('button', { name: /New rule/ }));

    const actions = await screen.findByLabelText('Action');
    expect(within(actions).getAllByRole('option')).toHaveLength(4);
    await userEvent.selectOptions(screen.getByLabelText('Event'), 'wallet.low');
    await waitFor(() => expect(within(screen.getByLabelText('Action')).getAllByRole('option')).toHaveLength(1));

    await userEvent.selectOptions(screen.getByLabelText('Event'), 'call.completed');
    await userEvent.type(screen.getByLabelText(/^Name/), 'Long calls');
    await userEvent.click(screen.getByRole('button', { name: /Add a condition/ }));
    await userEvent.selectOptions(screen.getByLabelText('Field'), 'duration_seconds');
    await userEvent.selectOptions(screen.getByLabelText('Operator'), 'gte');
    await userEvent.type(screen.getByLabelText('Value'), '120');
    await userEvent.selectOptions(screen.getByLabelText('Action'), 'add_to_campaign');
    await userEvent.selectOptions(await screen.findByLabelText('Campaign'), '7');
    await userEvent.click(screen.getByRole('button', { name: 'Create rule' }));

    await waitFor(() => expect(automationsApi.create).toHaveBeenCalled());
    const sent = automationsApi.create.mock.calls[0][0];
    expect(sent.conditions).toEqual([{ field: 'duration_seconds', op: 'gte', value: 120 }]);
    expect(sent.action_params).toEqual({ campaign_id: 7 });
  });

  it('shows the run log with the reason a rule did not fire', async () => {
    automationsApi.list.mockResolvedValue(page([]));
    automationsApi.runs.mockResolvedValue(
      page([{ id: 1, rule_id: 1, event: 'call.completed', event_id: 'e1', outcome: 'skipped', detail: "outcome is 'busy', not 'voicemail'", created_at: '2026-09-21T10:00:00Z' }]),
    );
    open();
    const detail = await screen.findByText(/outcome is 'busy'/);
    // The badge beside the reason, not the filter option of the same name.
    expect(within(detail.closest('td')).getByText('Conditions not met')).toBeInTheDocument();
  });
});
