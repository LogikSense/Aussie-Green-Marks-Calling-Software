import React, { StrictMode, useState } from 'react';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('../api/endpoints', () => ({
  settings: {
    webhookEvents: vi.fn(),
    webhookDeliveries: vi.fn(),
    redeliverWebhook: vi.fn(),
    testWebhook: vi.fn(),
  },
}));

import { settings as settingsApi } from '../api/endpoints';
import { WebhookDeliveries, WebhookEventPicker } from '../components/settings/WebhooksPanel';

const CATALOGUE = [
  { event: 'call.completed', description: 'A call ended.' },
  { event: 'contact.created', description: 'A contact was added.' },
];

function Picker({ initial = null }) {
  const [value, setValue] = useState(initial);
  return (
    <StrictMode>
      <WebhookEventPicker value={value} onChange={setValue} />
      <output data-testid="value">{JSON.stringify(value)}</output>
    </StrictMode>
  );
}

beforeEach(() => {
  vi.clearAllMocks();
  settingsApi.webhookEvents.mockResolvedValue(CATALOGUE);
});

describe('choosing events', () => {
  it('lists the server catalogue, everything ticked until a choice is made', async () => {
    render(<Picker />);
    const boxes = await screen.findAllByRole('checkbox');
    expect(boxes).toHaveLength(2);
    expect(boxes.every((box) => box.checked)).toBe(true);
    expect(screen.getByText('A contact was added.')).toBeInTheDocument();
  });

  it('unticking one turns "everything" into an explicit list without it', async () => {
    render(<Picker />);
    const boxes = await screen.findAllByRole('checkbox');
    await userEvent.click(boxes[1]);
    expect(JSON.parse(screen.getByTestId('value').textContent)).toEqual(['call.completed']);
  });
});

describe('the delivery log', () => {
  const page = (items) => ({ items, total: items.length, limit: 20, offset: 0 });

  it('shows each attempt, its answer, and offers to send a failed one again', async () => {
    settingsApi.webhookDeliveries.mockResolvedValue(
      page([
        { id: 1, event: 'call.completed', status: 'failed', attempts: 8, last_status_code: 503, last_error: 'The endpoint answered 503.', created_at: '2026-09-21T10:00:00Z' },
        { id: 2, event: 'contact.created', status: 'pending', attempts: 0, last_status_code: null, last_error: null, created_at: '2026-09-21T10:01:00Z' },
      ]),
    );
    settingsApi.redeliverWebhook.mockResolvedValue({ id: 1, status: 'pending' });
    render(
      <StrictMode>
        <WebhookDeliveries canEdit />
      </StrictMode>,
    );

    expect(await screen.findByText('The endpoint answered 503.')).toBeInTheDocument();
    expect(screen.getByText(/8 attempts · last answer 503/)).toBeInTheDocument();
    expect(screen.getAllByRole('button', { name: /Send .* again/ })).toHaveLength(1);

    await userEvent.click(screen.getByRole('button', { name: 'Send call.completed again' }));
    await waitFor(() => expect(settingsApi.redeliverWebhook).toHaveBeenCalledWith(1));
  });

  it('reports what a test event got back', async () => {
    settingsApi.webhookDeliveries.mockResolvedValue(page([]));
    settingsApi.testWebhook.mockResolvedValue({ delivered: false, status_code: 404, error: 'The endpoint answered 404.', delivery_id: 9 });
    render(
      <StrictMode>
        <WebhookDeliveries canEdit />
      </StrictMode>,
    );

    await userEvent.click(await screen.findByRole('button', { name: /Send a test event/ }));
    expect(await screen.findByText('The endpoint answered 404.')).toBeInTheDocument();
  });

  it('offers no controls to someone who cannot edit', async () => {
    settingsApi.webhookDeliveries.mockResolvedValue(page([]));
    render(
      <StrictMode>
        <WebhookDeliveries canEdit={false} />
      </StrictMode>,
    );
    await screen.findByText('Nothing has been sent yet.');
    expect(screen.queryByRole('button', { name: /Send a test event/ })).not.toBeInTheDocument();
  });
});
