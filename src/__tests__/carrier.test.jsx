import React, { StrictMode } from 'react';
import { MemoryRouter } from 'react-router-dom';
import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { beforeEach, describe, expect, it, vi } from 'vitest';

/**
 * Buying Australian numbers.
 *
 * Two things the interface has to get right, both of which are properties of
 * the *carrier* rather than of the number:
 *
 *   - **Which filters are offered.** An area code means nothing to an
 *     Australian carrier, which sells by state and number type. The carrier
 *     publishes what it honours; a control that would be silently dropped must
 *     not be rendered at all.
 *   - **What must exist first.** A Crazytel number cannot be bought until a
 *     service address and account holder are registered, because the address is
 *     what emergency services are given. Finding that out from the carrier's
 *     rejection, after clicking Buy, is not good enough.
 */

vi.mock('../api/endpoints', () => ({
  processes: { list: vi.fn().mockResolvedValue([]), get: vi.fn(), variables: vi.fn().mockResolvedValue([]) },
  auth: { listUsers: vi.fn() },
  numbers: {
    list: vi.fn(),
    providers: vi.fn(),
    capabilities: vi.fn(),
    available: vi.fn(),
    purchase: vi.fn(),
    sync: vi.fn(),
    setInbound: vi.fn(),
    assign: vi.fn(),
    connect: vi.fn(),
  },
  carriers: {
    registration: vi.fn(),
    addAddress: vi.fn(),
    addOwner: vi.fn(),
    select: vi.fn(),
    states: vi.fn(),
    balance: vi.fn(),
  },
}));

vi.mock('../auth/AuthProvider', async () => {
  const actual = await vi.importActual('../auth/AuthProvider');
  return { ...actual, useAuth: () => ({ hasRole: () => true, user: { id: 1 } }) };
});

import { carriers as carriersApi, numbers as numbersApi } from '../api/endpoints';
import NumbersPage from '../pages/NumbersPage';
import CarrierRegistration from '../components/carrier/CarrierRegistration';

const CRAZYTEL = {
  provider: 'crazytel',
  search_filters: ['country', 'state', 'city', 'number_type'],
  requires_registration: true,
  registered: true,
  requires_bridge: true,
  number_types: ['geographic', 'mobile', 'special-rate', 'tollfree'],
};
const TWILIO = {
  provider: 'twilio',
  search_filters: ['country', 'area_code'],
  requires_registration: false,
  registered: false,
  requires_bridge: false,
  number_types: [],
};

function renderPage() {
  return render(
    <MemoryRouter>
      <NumbersPage />
    </MemoryRouter>,
  );
}

beforeEach(() => {
  vi.clearAllMocks();
  numbersApi.list.mockResolvedValue({ items: [], total: 0, limit: 25, offset: 0 });
  numbersApi.providers.mockResolvedValue(['crazytel']);
  numbersApi.capabilities.mockResolvedValue(CRAZYTEL);
  carriersApi.states.mockResolvedValue(['NSW', 'VIC', 'QLD']);
  carriersApi.balance.mockResolvedValue(5);
});

async function openBuyDialog() {
  renderPage();
  await userEvent.click(await screen.findByRole('button', { name: /Buy a number/i }));
}

describe('search controls follow the carrier', () => {
  it('offers state and number type for an Australian carrier, not an area code', async () => {
    await openBuyDialog();

    expect(await screen.findByLabelText(/State/i)).toBeInTheDocument();
    expect(screen.getByLabelText(/Number type/i)).toBeInTheDocument();
    expect(screen.queryByLabelText(/Area code/i)).not.toBeInTheDocument();
  });

  it('offers an area code for a carrier that sells that way', async () => {
    numbersApi.providers.mockResolvedValue(['twilio']);
    numbersApi.capabilities.mockResolvedValue(TWILIO);

    await openBuyDialog();

    expect(await screen.findByLabelText(/Area code/i)).toBeInTheDocument();
    expect(screen.queryByLabelText(/^State/i)).not.toBeInTheDocument();
  });

  it('lists the number types the carrier published, not a list of its own', async () => {
    await openBuyDialog();

    const select = await screen.findByLabelText(/Number type/i);
    const options = within(select).getAllByRole('option').map((item) => item.value);
    expect(options).toEqual(['', ...CRAZYTEL.number_types]);
  });

  it('offers only states the carrier actually has stock in', async () => {
    await openBuyDialog();

    const select = await screen.findByLabelText(/State/i);
    await waitFor(() =>
      expect(within(select).getAllByRole('option').map((i) => i.value)).toEqual([
        '',
        'NSW',
        'VIC',
        'QLD',
      ]),
    );
  });

  it('sends only the filters the carrier honours', async () => {
    numbersApi.available.mockResolvedValue([]);
    await openBuyDialog();

    await userEvent.selectOptions(await screen.findByLabelText(/State/i), 'VIC');
    await userEvent.click(screen.getByRole('button', { name: /Search available numbers/i }));

    await waitFor(() => expect(numbersApi.available).toHaveBeenCalled());
    const sent = numbersApi.available.mock.calls[0][0];
    expect(sent.state).toBe('VIC');
    expect(sent.area_code).toBeUndefined();
  });
});

describe('money', () => {
  it('shows the carrier balance the fees come out of', async () => {
    await openBuyDialog();

    const line = await screen.findByTestId('carrier-balance');
    expect(line).toHaveTextContent(/Crazytel balance/);
    expect(line).toHaveTextContent(/5\.00/);
    expect(line).toHaveTextContent(/not from your platform wallet/i);
  });

  it('shows the setup fee beside the monthly fee', async () => {
    numbersApi.available.mockResolvedValue([
      { phone_number: '+61283193000', friendly_name: '', locality: 'Sydney', region: 'NSW', country: 'AU', monthly_cost: 7.95, capabilities: { number_type: 'geographic', setup_fee: 15 } },
    ]);

    await openBuyDialog();
    await userEvent.click(screen.getByRole('button', { name: /Search available numbers/i }));

    expect(await screen.findByText(/7\.95\/mo/)).toHaveTextContent(/15\.00 setup/);
  });

  it('keeps a bought-but-unconnected number visible and offers Connect', async () => {
    numbersApi.list.mockResolvedValue({
      items: [
        { id: 7, phone_number: '+61283193000', provider: 'crazytel', country: 'AU', status: 'active', is_spare: false, assigned_to_user_id: null, assignment_type: null, bridged: false, inbound_policy: 'ai', health: null },
      ],
      total: 1, limit: 25, offset: 0,
    });
    numbersApi.connect.mockResolvedValue({});

    renderPage();

    expect(await screen.findByText('Not connected')).toBeInTheDocument();
    await userEvent.click(screen.getByRole('button', { name: /^Connect$/ }));
    await waitFor(() => expect(numbersApi.connect).toHaveBeenCalledWith(7));
  });

  it('says a purchase is bought but not connected instead of closing quietly', async () => {
    numbersApi.available.mockResolvedValue([
      { phone_number: '+61283193000', friendly_name: '', locality: 'Sydney', region: 'NSW', country: 'AU', monthly_cost: 7.95, capabilities: {} },
    ]);
    numbersApi.purchase.mockResolvedValue({
      id: 7, phone_number: '+61283193000', provider: 'crazytel', bridged: false,
      connection_issue: 'Vapi rejected the trunk credential.',
    });

    await openBuyDialog();
    await userEvent.click(screen.getByRole('button', { name: /Search available numbers/i }));
    await userEvent.click(await screen.findByText('+61 2 8319 3000'));
    await userEvent.click(screen.getByRole('button', { name: /^Buy \+61/ }));

    expect(await screen.findByText(/bought but not connected yet/i)).toBeInTheDocument();
    expect(screen.getByText(/Vapi rejected the trunk credential/)).toBeInTheDocument();
  });
});

describe('number detail for a transport-only carrier', () => {
  const row = (bridged) => ({
    id: 7, phone_number: '+61370369710', provider: 'crazytel', country: 'AU', locality: 'Melbourne',
    status: 'active', is_spare: false, assigned_to_user_id: null, assignment_type: null,
    bridged, inbound_policy: 'ai', health: null,
  });

  it('says the number is connected once the voice engine can reach it', async () => {
    numbersApi.list.mockResolvedValue({ items: [row(true)], total: 1, limit: 25, offset: 0 });

    renderPage();
    await screen.findByText('+61 3 7036 9710');
    await userEvent.click(screen.getByRole('button', { name: /Details/i }));

    expect(await screen.findByText(/Connected to the voice engine/i)).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /^Connect$/ })).not.toBeInTheDocument();
  });

  it('offers Connect in the detail when it is not', async () => {
    numbersApi.list.mockResolvedValue({ items: [row(false)], total: 1, limit: 25, offset: 0 });
    numbersApi.connect.mockResolvedValue({});

    renderPage();
    await screen.findByText('+61 3 7036 9710');
    await userEvent.click(screen.getByRole('button', { name: /Details/i }));

    const dialog = await screen.findByRole('dialog');
    expect(within(dialog).getByText(/cannot make or take calls/i)).toBeInTheDocument();
    await userEvent.click(within(dialog).getByRole('button', { name: /^Connect$/ }));
    await waitFor(() => expect(numbersApi.connect).toHaveBeenCalledWith(7));
  });
});

describe('registration gate', () => {
  it('blocks buying and says where to register when the carrier requires it', async () => {
    numbersApi.capabilities.mockResolvedValue({ ...CRAZYTEL, registered: false });
    numbersApi.available.mockResolvedValue([
      { phone_number: '+61283193000', friendly_name: '', locality: 'Sydney', region: 'NSW', country: 'AU', monthly_cost: 4.95, capabilities: {} },
    ]);

    await openBuyDialog();

    expect(
      await screen.findByText(/must be registered to a service address/i),
    ).toBeInTheDocument();

    await userEvent.click(screen.getByRole('button', { name: /Search available numbers/i }));
    await userEvent.click(await screen.findByText('+61 2 8319 3000'));

    expect(screen.getByRole('button', { name: /^Buy \+61/ })).toBeDisabled();
  });

  it('allows buying once registered', async () => {
    numbersApi.available.mockResolvedValue([
      { phone_number: '+61283193000', friendly_name: '', locality: 'Sydney', region: 'NSW', country: 'AU', monthly_cost: 4.95, capabilities: { number_type: 'geographic' } },
    ]);

    await openBuyDialog();
    await userEvent.click(await screen.findByRole('button', { name: /Search available numbers/i }));
    await userEvent.click(await screen.findByText('+61 2 8319 3000'));

    expect(screen.queryByText(/must be registered to a service address/i)).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: /^Buy \+61/ })).toBeEnabled();
  });
});

describe('registering with the carrier', () => {
  const empty = { address_id: null, person_id: null, addresses: [], owners: [] };

  it('says nothing is registered rather than showing an empty dropdown', async () => {
    carriersApi.registration.mockResolvedValue(empty);

    render(
      <StrictMode>
        <CarrierRegistration provider="crazytel" />
      </StrictMode>,
    );

    expect(await screen.findAllByText(/None registered yet/i)).toHaveLength(2);
  });

  it('confirms when registration is complete', async () => {
    carriersApi.registration.mockResolvedValue({
      address_id: '1',
      person_id: '2',
      addresses: [{ id: '1', nickname: 'Head office' }],
      owners: [{ id: '2', nickname: 'Acme Pty Ltd' }],
    });

    render(
      <StrictMode>
        <CarrierRegistration provider="crazytel" />
      </StrictMode>,
    );

    expect(await screen.findByText(/numbers can be bought/i)).toBeInTheDocument();
  });

  it('sends only the side that was chosen, so the address can be picked before the holder', async () => {
    carriersApi.registration.mockResolvedValue({
      address_id: null,
      person_id: null,
      addresses: [{ id: '52c9', nickname: 'Unit 1, 8 Kathy Ct' }],
      owners: [{ id: '1bbf', given_name: 'Bipin', last_name: 'Panjari' }],
    });
    carriersApi.select.mockResolvedValue({
      address_id: '52c9',
      person_id: null,
      addresses: [{ id: '52c9', nickname: 'Unit 1, 8 Kathy Ct' }],
      owners: [{ id: '1bbf', given_name: 'Bipin', last_name: 'Panjari' }],
    });

    render(
      <StrictMode>
        <CarrierRegistration provider="crazytel" />
      </StrictMode>,
    );

    await userEvent.selectOptions(await screen.findByLabelText(/Service address/i), '52c9');

    await waitFor(() => expect(carriersApi.select).toHaveBeenCalled());
    expect(carriersApi.select.mock.calls[0][1]).toEqual({ address_id: '52c9' });
  });

  it('names the field when the server rejects a choice', async () => {
    const { ApiError } = await import('../api/client');
    carriersApi.registration.mockResolvedValue({
      address_id: null,
      person_id: null,
      addresses: [{ id: '52c9', nickname: 'Unit 1, 8 Kathy Ct' }],
      owners: [],
    });
    carriersApi.select.mockRejectedValue(
      new ApiError({
        status: 422,
        code: 'validation_failed',
        message: 'Some fields need attention.',
        details: { fields: [{ field: 'address_id', message: 'That address is not registered with the carrier.' }] },
      }),
    );

    render(
      <StrictMode>
        <CarrierRegistration provider="crazytel" />
      </StrictMode>,
    );

    await userEvent.selectOptions(await screen.findByLabelText(/Service address/i), '52c9');

    expect(await screen.findByText(/not registered with the carrier/i)).toBeInTheDocument();
    expect(screen.getByText(/address_id:/)).toBeInTheDocument();
  });

  it('omits blank optional fields rather than registering empty strings', async () => {
    carriersApi.registration.mockResolvedValue(empty);
    carriersApi.addAddress.mockResolvedValue(empty);

    render(
      <StrictMode>
        <CarrierRegistration provider="crazytel" />
      </StrictMode>,
    );

    await userEvent.click(await screen.findByRole('button', { name: /Add a service address/i }));
    await userEvent.type(screen.getByLabelText(/Suburb or city/i), 'Sydney');
    await userEvent.type(screen.getByLabelText(/^State/i), 'NSW');
    await userEvent.type(screen.getByLabelText(/Postcode/i), '2000');
    await userEvent.click(screen.getByRole('button', { name: /Register address/i }));

    await waitFor(() => expect(carriersApi.addAddress).toHaveBeenCalled());
    const sent = carriersApi.addAddress.mock.calls[0][1];
    expect(sent).toEqual({ city: 'Sydney', state: 'NSW', postcode: '2000' });
    expect(sent).not.toHaveProperty('building_name');
  });

  it('will not register an address without a four-digit postcode', async () => {
    carriersApi.registration.mockResolvedValue(empty);

    render(
      <StrictMode>
        <CarrierRegistration provider="crazytel" />
      </StrictMode>,
    );

    await userEvent.click(await screen.findByRole('button', { name: /Add a service address/i }));
    await userEvent.type(screen.getByLabelText(/Suburb or city/i), 'Sydney');
    await userEvent.type(screen.getByLabelText(/^State/i), 'NSW');
    await userEvent.type(screen.getByLabelText(/Postcode/i), '200');

    expect(screen.getByRole('button', { name: /Register address/i })).toBeDisabled();
  });
});
