import React from 'react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { beforeEach, describe, expect, it, vi } from 'vitest';

/**
 * Screens rendered against a stubbed API.
 *
 * These exist to hold the line on the specific defects the audit found in the
 * old interface — a fabricated supervisor dashboard, a hardcoded inbox, a
 * funnel whose bars ignored its numbers, an unmeasured answer rate shown as
 * 0%, and payment claims with no payment provider behind them. Each assertion
 * below fails if any of those come back.
 *
 * They also serve as a smoke test: a page with a bad import or a bad reference
 * cannot render at all.
 */

vi.mock('../api/endpoints', () => ({
  processes: { list: vi.fn().mockResolvedValue([]), get: vi.fn(), variables: vi.fn().mockResolvedValue([]) },
  auth: { me: vi.fn(), updateMe: vi.fn(), listUsers: vi.fn() },
  contacts: { list: vi.fn(), get: vi.fn(), create: vi.fn(), import: vi.fn(), remove: vi.fn() },
  suppressions: { list: vi.fn(), add: vi.fn(), remove: vi.fn() },
  campaigns: { list: vi.fn(), get: vi.fn(), listLeads: vi.fn(), create: vi.fn() },
  calls: { list: vi.fn(), get: vi.fn(), sync: vi.fn(), cancel: vi.fn(), dial: vi.fn(), human: vi.fn() },
  numbers: { list: vi.fn(), providers: vi.fn(), available: vi.fn(), capabilities: vi.fn(), setInbound: vi.fn(), assign: vi.fn() },
  carriers: { registration: vi.fn(), states: vi.fn(), addAddress: vi.fn(), addOwner: vi.fn(), select: vi.fn(), balance: vi.fn() },
  automations: { events: vi.fn(), list: vi.fn(), create: vi.fn(), update: vi.fn(), remove: vi.fn(), runs: vi.fn() },
  billing: { wallet: vi.fn(), transactions: vi.fn() },
  settings: { get: vi.fn(), update: vi.fn(), engines: vi.fn(), webhookEvents: vi.fn(), webhookDeliveries: vi.fn(), redeliverWebhook: vi.fn(), testWebhook: vi.fn() },
  apiKeys: { list: vi.fn(), create: vi.fn(), revoke: vi.fn() },
  stats: { overview: vi.fn(), callSeries: vi.fn(), outcomes: vi.fn(), agents: vi.fn() },
  supervision: { liveCalls: vi.fn(), sessions: vi.fn(), start: vi.fn(), blindTransfer: vi.fn(), warmTransfer: vi.fn(), completeWarmTransfer: vi.fn() },
  inbox: { conversations: vi.fn(), messages: vi.fn(), send: vi.fn() },
  voices: { list: vi.fn(), models: vi.fn() },
  telephony: { token: vi.fn(), callerIds: vi.fn(), testDevice: vi.fn() },
  health: { readiness: vi.fn() },
}));

vi.mock('../auth/AuthProvider', async () => {
  const actual = await vi.importActual('../auth/AuthProvider');
  return {
    ...actual,
    useAuth: () => ({
      user: { id: 1, email: 'admin@example.com', full_name: 'Admin', role: 'admin', tenant_id: 1 },
      status: 'signed-in',
      isAuthenticated: true,
      isLoading: false,
      hasRole: () => true,
      logout: vi.fn(),
    }),
  };
});

import * as endpoints from '../api/endpoints';
import DashboardPage from '../pages/DashboardPage';
import BillingPage from '../pages/BillingPage';
import SupervisionPage from '../pages/SupervisionPage';
import InboxPage from '../pages/InboxPage';
import ContactsPage from '../pages/ContactsPage';
import CampaignsPage from '../pages/CampaignsPage';
import NumbersPage from '../pages/NumbersPage';
import SettingsPage from '../pages/SettingsPage';

function renderPage(ui, { route = '/' } = {}) {
  return render(<MemoryRouter initialEntries={[route]}>{ui}</MemoryRouter>);
}

const emptyPage = { items: [], total: 0, limit: 25, offset: 0 };

beforeEach(() => {
  vi.clearAllMocks();
});

// ======================================================= the fabricated pages
describe('supervisor dashboard', () => {
  it('shows an honest empty state when no call is in progress', async () => {
    endpoints.supervision.liveCalls.mockResolvedValue([]);
    endpoints.supervision.sessions.mockResolvedValue([]);

    renderPage(<SupervisionPage />);

    expect(await screen.findByText(/No calls in progress/i)).toBeInTheDocument();

    // The invented agents from the previous implementation must not appear.
    expect(screen.queryByText(/Sarah Jenkins/i)).not.toBeInTheDocument();
    expect(screen.queryByText(/Alex Rivera/i)).not.toBeInTheDocument();
    expect(screen.queryByText(/Solar Sales Tier 1/i)).not.toBeInTheDocument();
  });

  it('renders the calls the API actually returned', async () => {
    endpoints.supervision.liveCalls.mockResolvedValue([
      {
        call_id: 42,
        provider_call_id: 'CA1',
        agent_user_id: 7,
        contact_id: 3,
        to_number: '+61406511984',
        from_number: '+61345178340',
        status: 'in_progress',
        started_at: new Date().toISOString(),
        duration_seconds: 65,
        campaign_id: 9,
        sentiment_score: null,
        sentiment_label: null,
      },
    ]);
    endpoints.supervision.sessions.mockResolvedValue([]);

    renderPage(<SupervisionPage />);

    expect(await screen.findByText(/\+61 406 511 984/)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /Listen/i })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /Whisper/i })).toBeInTheDocument();
  });

  it('shows no sentiment when the provider reported none', async () => {
    endpoints.supervision.liveCalls.mockResolvedValue([
      {
        call_id: 42,
        to_number: '+61406511984',
        status: 'in_progress',
        duration_seconds: 30,
        sentiment_score: null,
        sentiment_label: null,
      },
    ]);
    endpoints.supervision.sessions.mockResolvedValue([]);

    renderPage(<SupervisionPage />);
    await screen.findByText(/\+61 406 511 984/);

    // The old softphone displayed "Positive (0.88)" on every call.
    expect(screen.queryByText(/0\.88/)).not.toBeInTheDocument();
    expect(screen.queryByText(/Provider sentiment/i)).not.toBeInTheDocument();
  });
});

describe('shared inbox', () => {
  it('asks the user to connect Chatwoot instead of inventing conversations', async () => {
    const notConfigured = Object.assign(new Error('Chatwoot is not connected.'), {
      isNotConfigured: true,
      message: 'Chatwoot is not connected. Add your Chatwoot URL under Settings.',
    });
    endpoints.inbox.conversations.mockRejectedValue(notConfigured);

    renderPage(<InboxPage />);

    expect(
      await screen.findByText('Chatwoot is not connected', { selector: 'p.font-medium' }),
    ).toBeInTheDocument();

    // The three hardcoded conversations must be gone.
    expect(screen.queryByText(/Marcus Vance/i)).not.toBeInTheDocument();
    expect(screen.queryByText(/Elena Rostova/i)).not.toBeInTheDocument();
    expect(screen.queryByText(/David Chen/i)).not.toBeInTheDocument();
  });
});

// ============================================================ honest figures
describe('dashboard', () => {
  const overview = (calls) => ({
    period_days: 30,
    calls,
    contacts: { total: 0, dialable: 0, unreachable: 0 },
    campaigns: { total: 0, running: 0, paused: 0, completed: 0, draft: 0 },
    spend: { credits_used: '0' },
  });

  it('shows an em dash, not 0%, when there is no answer rate to report', async () => {
    endpoints.stats.overview.mockResolvedValue(
      overview({
        total_calls: 0,
        connected_calls: 0,
        answer_rate: null,
        scored_attempts: 0,
        talk_seconds: 0,
        by_outcome: {},
      }),
    );
    endpoints.stats.callSeries.mockResolvedValue([]);
    endpoints.stats.outcomes.mockResolvedValue([]);
    endpoints.calls.list.mockResolvedValue(emptyPage);

    renderPage(<DashboardPage />);

    const label = await screen.findByText('Answer rate');
    const tile = label.closest('div');
    expect(within(tile).getByText('—')).toBeInTheDocument();
    expect(within(tile).queryByText('0%')).not.toBeInTheDocument();
    expect(screen.getByText(/Not enough calls yet/i)).toBeInTheDocument();
  });

  it('shows a real rate once there are scored attempts', async () => {
    endpoints.stats.overview.mockResolvedValue(
      overview({
        total_calls: 120,
        connected_calls: 36,
        answer_rate: 0.3,
        scored_attempts: 120,
        talk_seconds: 4200,
        by_outcome: {},
      }),
    );
    endpoints.stats.callSeries.mockResolvedValue([]);
    endpoints.stats.outcomes.mockResolvedValue([]);
    endpoints.calls.list.mockResolvedValue(emptyPage);

    renderPage(<DashboardPage />);

    expect(await screen.findByText('30%')).toBeInTheDocument();
    expect(screen.getByText(/120 scored attempts/i)).toBeInTheDocument();
  });

  it('charts show an empty state rather than a permanent placeholder', async () => {
    endpoints.stats.overview.mockResolvedValue(
      overview({
        total_calls: 0,
        connected_calls: 0,
        answer_rate: null,
        scored_attempts: 0,
        talk_seconds: 0,
        by_outcome: {},
      }),
    );
    endpoints.stats.callSeries.mockResolvedValue([]);
    endpoints.stats.outcomes.mockResolvedValue([]);
    endpoints.calls.list.mockResolvedValue(emptyPage);

    renderPage(<DashboardPage />);

    expect(await screen.findByText(/No calls in this period/i)).toBeInTheDocument();
    // The old panels said this forever, whatever the data.
    expect(screen.queryByText(/Historical data will appear here/i)).not.toBeInTheDocument();
    expect(screen.queryByText(/Waiting for campaign data/i)).not.toBeInTheDocument();
  });
});

// ================================================================== billing
describe('billing', () => {
  beforeEach(() => {
    endpoints.billing.wallet.mockResolvedValue({
      balance: '25.0000',
      currency: 'AUD',
      price_per_minute: '0.5000',
      estimated_minutes_remaining: 50,
    });
    endpoints.billing.transactions.mockResolvedValue(emptyPage);
  });

  it('makes no claim about Stripe or PCI compliance', async () => {
    renderPage(<BillingPage />);
    await screen.findByText(/How charging works/i);

    expect(screen.queryByText(/Stripe/i)).not.toBeInTheDocument();
    expect(screen.queryByText(/PCI Compliant/i)).not.toBeInTheDocument();
    expect(screen.queryByText(/AES-256/i)).not.toBeInTheDocument();
    expect(
      screen.queryByText(/financial data never touches our servers/i),
    ).not.toBeInTheDocument();
  });

  it('offers no self-service top-up, because there is no payment provider', async () => {
    renderPage(<BillingPage />);
    await screen.findByText(/How charging works/i);

    expect(screen.queryByRole('button', { name: /top up/i })).not.toBeInTheDocument();
  });

  it('shows the rate the server actually charges', async () => {
    renderPage(<BillingPage />);
    expect(await screen.findByText(/\$0\.50 \/ min/)).toBeInTheDocument();
  });
});

// ============================================================ other screens
describe('list screens render and report their state', () => {
  it('contacts: empty state invites an import', async () => {
    endpoints.contacts.list.mockResolvedValue(emptyPage);
    renderPage(<ContactsPage />);
    expect(await screen.findByText(/No contacts yet/i)).toBeInTheDocument();
  });

  it('contacts: a failed request shows the error, not an empty table', async () => {
    endpoints.contacts.list.mockRejectedValue(
      Object.assign(new Error('boom'), { message: 'Could not reach the server.' }),
    );
    renderPage(<ContactsPage />);
    expect(await screen.findByRole('alert')).toHaveTextContent(/Could not reach the server/i);
  });

  it('contacts: a contact that cannot be called says why', async () => {
    endpoints.contacts.list.mockResolvedValue({
      ...emptyPage,
      total: 1,
      items: [
        {
          id: 1,
          external_id: 'C-1',
          first_name: 'Bad',
          last_name: 'Number',
          phone_e164: null,
          phone_raw: '4155551234',
          email: null,
          source: 'import',
          last_contacted_at: null,
          unreachable_reason: 'Number is in national format and no country was supplied.',
        },
      ],
    });

    renderPage(<ContactsPage />);
    expect(await screen.findByText(/Cannot be called/i)).toBeInTheDocument();
  });

  it('campaigns: empty state explains what a campaign is', async () => {
    endpoints.campaigns.list.mockResolvedValue(emptyPage);
    renderPage(<CampaignsPage />);
    expect(await screen.findByText(/No campaigns yet/i)).toBeInTheDocument();
  });

  it('numbers: an unscored number shows no score rather than 100', async () => {
    endpoints.numbers.providers.mockResolvedValue(['twilio']);
    endpoints.numbers.list.mockResolvedValue({
      ...emptyPage,
      total: 1,
      items: [
        {
          id: 1,
          phone_number: '+61345178340',
          provider: 'twilio',
          country: 'AU',
          status: 'active',
          is_spare: false,
          assigned_to_user_id: null,
          health: {
            score: null,
            status: 'unknown',
            answer_rate: null,
            scored_attempts: 0,
            spam_complaints: 0,
            carrier_blocks: 0,
            attestation: 'unknown',
            attestation_checked_at: null,
            reasons: ['Not enough calls yet to judge this number (0 of 30 needed).'],
          },
        },
      ],
    });

    renderPage(<NumbersPage />);

    expect(await screen.findByText(/Not yet scored/i)).toBeInTheDocument();
    expect(screen.getByText(/No calls yet/i)).toBeInTheDocument();
    expect(screen.queryByText('100')).not.toBeInTheDocument();
    // The fabricated 85% default must not reappear anywhere.
    expect(screen.queryByText('85%')).not.toBeInTheDocument();
  });
});


// ============================================================ voice settings
describe('organisation voice settings', () => {
  const baseSettings = {
    voice_ai_provider: 'signalwire',
    ai_agent_prompt: '',
    vapi_assistant_id: '',
    vapi_phone_number_id: '',
    crm_endpoint: '',
    webhook_url: '',
    chatwoot_url: '',
    chatwoot_account_id: '',
    auto_rotation_enabled: true,
    min_health_threshold: 40,
    voice_settings: null,
    vapi_api_key_masked: '',
    crm_api_key_masked: '',
    chatwoot_access_token_masked: '',
    elevenlabs_api_key_masked: '',
    available_voice_providers: ['signalwire'],
    available_number_providers: [],
    webhooks_reachable: false,
    voice_catalogue_available: false,
  };

  it('says what to do when no ElevenLabs key is available anywhere', async () => {
    endpoints.settings.get.mockResolvedValue(baseSettings);
    endpoints.settings.engines.mockResolvedValue([]);
    endpoints.settings.webhookEvents.mockResolvedValue([]);
    endpoints.settings.webhookDeliveries.mockResolvedValue({ items: [], total: 0, limit: 20, offset: 0 });

    renderPage(<SettingsPage />);

    expect(
      await screen.findByText(/No voice catalogue is available yet/i),
    ).toBeInTheDocument();
    // Nothing is requested from a catalogue that cannot answer.
    expect(endpoints.voices.list).not.toHaveBeenCalled();
  });

  it('offers the picker once a key is available, for the configured engine', async () => {
    endpoints.settings.get.mockResolvedValue({
      ...baseSettings,
      elevenlabs_api_key_masked: '••••zz99',
      voice_catalogue_available: true,
    });
    endpoints.settings.engines.mockResolvedValue([]);
    endpoints.settings.webhookEvents.mockResolvedValue([]);
    endpoints.settings.webhookDeliveries.mockResolvedValue({ items: [], total: 0, limit: 20, offset: 0 });
    endpoints.voices.list.mockResolvedValue({
      voices: [],
      has_more: false,
      next_page_token: null,
      total_count: 0,
      supports_custom_voices: false,
      credential_owner: 'tenant',
    });
    endpoints.voices.models.mockResolvedValue([]);

    renderPage(<SettingsPage />);

    await waitFor(() =>
      expect(endpoints.voices.list).toHaveBeenCalledWith(
        expect.objectContaining({ provider: 'signalwire' }),
        expect.anything(),
      ),
    );
  });
});

// ============================================================ shared inbox
describe('shared inbox settings', () => {
  const settingsWith = (overrides) => ({
    voice_ai_provider: 'signalwire',
    ai_agent_prompt: '',
    vapi_assistant_id: '',
    vapi_phone_number_id: '',
    crm_endpoint: '',
    webhook_url: '',
    chatwoot_url: 'https://app.chatwoot.com',
    chatwoot_account_id: '12',
    auto_rotation_enabled: true,
    min_health_threshold: 40,
    voice_settings: null,
    vapi_api_key_masked: '',
    crm_api_key_masked: '',
    chatwoot_access_token_masked: '••••abcd',
    chatwoot_webhook_secret_set: false,
    chatwoot_webhook_url: '',
    elevenlabs_api_key_masked: '',
    available_voice_providers: ['signalwire'],
    available_number_providers: [],
    webhooks_reachable: true,
    voice_catalogue_available: false,
    ...overrides,
  });

  it('shows the address to register in Chatwoot and takes the webhook secret', async () => {
    endpoints.settings.get.mockResolvedValue(
      settingsWith({ chatwoot_webhook_url: 'https://api.example.com/api/v1/webhooks/chatwoot/7' }),
    );
    endpoints.settings.engines.mockResolvedValue([]);

    renderPage(<SettingsPage />);

    const address = await screen.findByLabelText(/Webhook address/i);
    expect(address).toHaveValue('https://api.example.com/api/v1/webhooks/chatwoot/7');
    expect(address).toHaveAttribute('readonly');
    expect(screen.getByLabelText(/Webhook secret/i)).toBeInTheDocument();
    expect(screen.getByText(/contact_created/)).toBeInTheDocument();
  });

  it('explains why there is no webhook address before the public origin is set', async () => {
    endpoints.settings.get.mockResolvedValue(settingsWith({ webhooks_reachable: false }));
    endpoints.settings.engines.mockResolvedValue([]);

    renderPage(<SettingsPage />);

    expect(await screen.findByLabelText(/Webhook address/i)).toHaveValue('');
    expect(screen.getByText(/Available once an administrator sets/i)).toBeInTheDocument();
  });
});


// ============================================================ my device
describe('my device', () => {
  const settings = {
    voice_ai_provider: 'signalwire', ai_agent_prompt: '', vapi_assistant_id: '', vapi_phone_number_id: '',
    crm_endpoint: '', webhook_url: '', chatwoot_url: '', chatwoot_account_id: '', auto_rotation_enabled: true,
    min_health_threshold: 40, voice_settings: null, vapi_api_key_masked: '', crm_api_key_masked: '',
    chatwoot_access_token_masked: '', elevenlabs_api_key_masked: '', available_voice_providers: ['signalwire'],
    available_number_providers: [], webhooks_reachable: true, voice_catalogue_available: false,
  };

  it('saves how I am reached and can ring me to prove it', async () => {
    endpoints.settings.get.mockResolvedValue(settings);
    endpoints.settings.engines.mockResolvedValue([]);
    endpoints.auth.updateMe.mockResolvedValue({ id: 1, device: 'phone', phone_e164: '+61411222333' });
    endpoints.telephony.testDevice.mockResolvedValue({ message: 'Ringing +61411222333. Answer it to hear the confirmation.' });

    renderPage(<SettingsPage />);

    await userEvent.selectOptions(await screen.findByLabelText(/Ring me on by default/i), 'phone');
    await userEvent.type(screen.getByLabelText(/My personal mobile/i), '0411 222 333');
    await userEvent.click(screen.getByRole('button', { name: /Save my device/i }));

    await waitFor(() => expect(endpoints.auth.updateMe).toHaveBeenCalled());
    expect(endpoints.auth.updateMe.mock.calls[0][0]).toEqual({ device: 'phone', phone: '0411 222 333', sip_uri: '' });

    await userEvent.click(screen.getByRole('button', { name: /Ring me now/i }));
    expect(await screen.findByText(/Answer it to hear the confirmation/i)).toBeInTheDocument();
  });

  it('will not save a phone device without a number', async () => {
    endpoints.settings.get.mockResolvedValue(settings);
    endpoints.settings.engines.mockResolvedValue([]);

    renderPage(<SettingsPage />);

    await userEvent.selectOptions(await screen.findByLabelText(/Ring me on by default/i), 'phone');
    expect(screen.getByRole('button', { name: /Save my device/i })).toBeDisabled();
  });
});
