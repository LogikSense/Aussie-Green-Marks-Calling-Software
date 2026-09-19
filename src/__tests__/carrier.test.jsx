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
