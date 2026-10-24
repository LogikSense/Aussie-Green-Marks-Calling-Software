import React from 'react';
import { MemoryRouter } from 'react-router-dom';
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { beforeEach, describe, expect, it, vi } from 'vitest';

/**
 * Call processes, as the client asked for them: a new kind of AI call set up
 * in the portal — script, purpose, what it must find out — with no
 * development and no visit to Vapi.
 */

vi.mock('../api/endpoints', () => ({
  processes: {
    list: vi.fn(),
    get: vi.fn(),
    variables: vi.fn(),
    create: vi.fn(),
    update: vi.fn(),
    sync: vi.fn(),
    remove: vi.fn(),
  },
  settings: { get: vi.fn(), engines: vi.fn() },
  voices: { list: vi.fn(), models: vi.fn() },
}));

vi.mock('../auth/AuthProvider', async () => {
  const actual = await vi.importActual('../auth/AuthProvider');
  return { ...actual, useAuth: () => ({ hasRole: () => true, user: { id: 1 } }) };
});

import { processes as processesApi, settings as settingsApi } from '../api/endpoints';
import ProcessesPage, { fieldKey } from '../pages/ProcessesPage';

const SCRIPT = 'You are calling about an overdue invoice. Be brief, polite and clear.';

const saved = (overrides = {}) => ({
  id: 4,
  name: 'Payment reminder',
  purpose: 'Get a date they will pay.',
  first_message: null,
  script: SCRIPT,
  voice_settings: null,
  handoff_settings: null,
  capture_fields: [{ key: 'promised_to_pay', label: 'Promised to pay', type: 'yes_no', options: [], description: null }],
  vapi_status: 'synced',
  vapi_sync_error: null,
  campaign_count: 2,
  number_count: 1,
  is_default: true,
  ...overrides,
});

function renderPage() {
  return render(
    <MemoryRouter>
      <ProcessesPage />
    </MemoryRouter>,
  );
}

beforeEach(() => {
  vi.clearAllMocks();
  processesApi.list.mockResolvedValue([]);
  processesApi.variables.mockResolvedValue([
    { name: 'first_name', description: "The contact's first name." },
    { name: 'invoice_number', description: 'From your imported contact data.' },
  ]);
  settingsApi.get.mockResolvedValue({ available_voice_providers: ['vapi', 'signalwire'], voice_catalogue_available: false });
  settingsApi.engines.mockResolvedValue([
    { provider: 'vapi', supports_custom_voices: true, supports_warm_handoff: true },
    { provider: 'signalwire', supports_custom_voices: false, supports_warm_handoff: false },
  ]);
});

describe('field keys', () => {
  it('turns a label into the key rules and reports address', () => {
    expect(fieldKey('Promised to pay?')).toBe('promised_to_pay');
    expect(fieldKey('  2nd contact date ')).toBe('f_2nd_contact_date');
  });
});

describe('setting up a process', () => {
  it('invites the first process when there are none', async () => {
    renderPage();
    expect(await screen.findByText('No call processes yet')).toBeInTheDocument();
  });

  it('creates a process with a script, placeholders and answers to capture', async () => {
    processesApi.create.mockResolvedValue(saved({ id: 9 }));
    renderPage();
    await userEvent.click((await screen.findAllByRole('button', { name: /New process/i }))[0]);

    const dialog = await screen.findByRole('dialog');
    await userEvent.type(within(dialog).getByPlaceholderText('Payment reminder'), 'Payment reminder');
    await userEvent.type(within(dialog).getByLabelText(/Purpose/i), 'Get a date they will pay.');
    const script = within(dialog).getByLabelText(/^Script/i);
    fireEvent.change(script, { target: { value: SCRIPT + ' Invoice ' } });
    await userEvent.click(within(dialog).getByRole('button', { name: '{{invoice_number}}' }));
    expect(script.value).toContain('{{invoice_number}}');

    await userEvent.click(within(dialog).getByRole('button', { name: /Add an answer/i }));
    await userEvent.type(within(dialog).getByLabelText('Answer 1 label'), 'Promised to pay');
    expect(within(dialog).getByText('answers.promised_to_pay')).toBeInTheDocument();

    await userEvent.click(within(dialog).getByRole('button', { name: /Add an answer/i }));
    await userEvent.type(within(dialog).getByLabelText('Answer 2 label'), 'Mood');
    await userEvent.selectOptions(within(dialog).getByLabelText('Answer 2 type'), 'choice');
    // A choice needs its options before the process can be saved.
    expect(within(dialog).getByRole('button', { name: /Create process/i })).toBeDisabled();
    fireEvent.change(within(dialog).getByLabelText('Answer 2 options'), { target: { value: 'Happy, Upset' } });

    await userEvent.click(within(dialog).getByRole('button', { name: /Create process/i }));
    await waitFor(() => expect(processesApi.create).toHaveBeenCalled());
    const sent = processesApi.create.mock.calls[0][0];
    expect(sent.name).toBe('Payment reminder');
    expect(sent.script).toContain('{{invoice_number}}');
    expect(sent.capture_fields).toEqual([
      { key: 'promised_to_pay', label: 'Promised to pay', type: 'yes_no', options: [], description: null },
      { key: 'mood', label: 'Mood', type: 'choice', options: ['Happy', 'Upset'], description: null },
    ]);
  });

  it('keeps a saved field’s key when its label changes', async () => {
    processesApi.list.mockResolvedValue([saved()]);
    processesApi.get.mockResolvedValue(saved());
    renderPage();
    await userEvent.click(await screen.findByRole('button', { name: 'Edit' }));
    const dialog = await screen.findByRole('dialog');
    const label = within(dialog).getByLabelText('Answer 1 label');
    await userEvent.clear(label);
    await userEvent.type(label, 'Agreed to pay');
    expect(within(dialog).getByText('answers.promised_to_pay')).toBeInTheDocument();
  });
});

describe('the Vapi mirror', () => {
  it('lists each process with where it is used and whether Vapi matches', async () => {
    processesApi.list.mockResolvedValue([saved(), saved({ id: 5, name: 'Survey', is_default: false, vapi_status: 'error' })]);
    renderPage();
    expect(await screen.findByText('Payment reminder')).toBeInTheDocument();
    expect(screen.getByText('Default')).toBeInTheDocument();
    expect(screen.getByText('In Vapi')).toBeInTheDocument();
    expect(screen.getByText('Vapi sync failed')).toBeInTheDocument();
    expect(screen.getAllByText(/2 campaigns · 1 number/).length).toBeGreaterThan(0);
  });

  it('says when someone changed the assistant inside Vapi, and syncs it back', async () => {
    processesApi.list.mockResolvedValue([saved()]);
    processesApi.get.mockResolvedValueOnce(saved({ vapi_status: 'changed_in_vapi' })).mockResolvedValue(saved());
    processesApi.sync.mockResolvedValue(saved());
    renderPage();
    await userEvent.click(await screen.findByRole('button', { name: 'Edit' }));
    const dialog = await screen.findByRole('dialog');

    expect(await within(dialog).findByText(/changed this assistant inside Vapi/i)).toBeInTheDocument();
    await userEvent.click(within(dialog).getByRole('button', { name: /Sync to Vapi/i }));
    await waitFor(() => expect(processesApi.sync).toHaveBeenCalledWith(4));
  });

  it('shows why a sync failed', async () => {
    processesApi.list.mockResolvedValue([saved({ vapi_status: 'error' })]);
    processesApi.get.mockResolvedValue(saved({ vapi_status: 'error', vapi_sync_error: 'The Vapi API key was rejected.' }));
    renderPage();
    await userEvent.click(await screen.findByRole('button', { name: 'Edit' }));
    expect(await screen.findByText('The Vapi API key was rejected.')).toBeInTheDocument();
  });

  it('explains when a process cannot be deleted', async () => {
    processesApi.list.mockResolvedValue([saved()]);
    processesApi.get.mockResolvedValue(saved());
    processesApi.remove.mockRejectedValue(
      Object.assign(new Error("'Payment reminder' cannot be deleted: it is the default process."), {
        message: "'Payment reminder' cannot be deleted: it is the default process.",
      }),
    );
    renderPage();
    await userEvent.click(await screen.findByRole('button', { name: 'Edit' }));
    const dialog = await screen.findByRole('dialog');
    await userEvent.click(within(dialog).getByRole('button', { name: /^Delete$/ }));
    await userEvent.click(within(dialog).getByRole('button', { name: /Delete for good/i }));
    expect(await within(dialog).findByText(/it is the default process/)).toBeInTheDocument();
  });
});
