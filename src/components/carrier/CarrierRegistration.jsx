import React, { useState } from 'react';
import { Check, Info } from 'lucide-react';
import { carriers as carriersApi } from '../../api/endpoints';
import { useMutation, useQuery } from '../../hooks/useApi';
import { Button, ErrorState, Field, Input, Select, Spinner } from '../ui';

/**
 * Registering an organisation with an Australian carrier.
 *
 * A number cannot be bought until a service address and an account holder exist
 * at the carrier, because the address is what emergency services are given if
 * someone dials Triple Zero from it. Their documentation puts the legal
 * responsibility for its accuracy on the account holder, so this form asks for
 * exactly what the carrier asks for and infers nothing: a guessed suburb or
 * street is worse than a missing one.
 *
 * Only identifiers come back to this platform. The personal data stays at the
 * carrier, which is where the regulator expects it — and means a breach here
 * exposes references, not people.
 */

const PERSON_TYPES = [
  { value: 'B', label: 'Business' },
  { value: 'R', label: 'Residential' },
  { value: 'G', label: 'Government' },
  { value: 'C', label: 'Charity' },
  { value: 'N', label: 'Not for profit' },
];

const EMPTY_ADDRESS = {
  nickname: '',
  unit_type: '',
  unit_number: '',
  building_name: '',
  street_number_first: '',
  street_name: '',
  street_type: '',
  city: '',
  state: '',
  postcode: '',
};

const EMPTY_PERSON = {
  title: '',
  name_2: '',
  name_1: '',
  person_type: 'B',
  contact_number: '',
  nickname: '',
  contact_name_1: '',
  contact_name_2: '',
  birthdate: '',
};

export default function CarrierRegistration({ provider, disabled = false }) {
  const registration = useQuery(
    ({ signal }) => carriersApi.registration(provider, { signal }),
    { deps: [provider], enabled: Boolean(provider) },
  );
  const [addressForm, setAddressForm] = useState(null);
  const [personForm, setPersonForm] = useState(null);

  const data = registration.data;
  const complete = Boolean(data?.address_id && data?.person_id);

  const addAddress = useMutation(
    () => carriersApi.addAddress(provider, stripEmpty(addressForm)),
    { onSuccess: () => { setAddressForm(null); registration.refetch(); } },
  );
  const addOwner = useMutation(
    () => carriersApi.addOwner(provider, stripEmpty(personForm)),
    { onSuccess: () => { setPersonForm(null); registration.refetch(); } },
  );
  const select = useMutation(
    (payload) => carriersApi.select(provider, payload),
    { onSuccess: () => registration.refetch() },
  );

  if (registration.isInitialLoad) return <Spinner label="Loading registration" />;
  if (registration.error) {
    return <ErrorState error={registration.error} onRetry={registration.refetch} />;
  }

  // Only the side that changed is sent: the other may not be chosen yet, and
  // sending it blank made the first choice fail validation.
  const choose = (patch) => select.mutate(patch).catch(() => {});

  return (
    <div className="space-y-4">
      <ErrorState error={addAddress.error || addOwner.error || select.error} />

      <p className="flex items-start gap-2 rounded-xl border border-border bg-muted/40 px-3 py-2 text-xs text-muted-foreground">
        <Info className="mt-0.5 h-3.5 w-3.5 shrink-0" aria-hidden />
        <span>
          Australian numbers are registered to a service address and an account
          holder. The address is given to emergency services, so it must be the
          real place the service is used. It is stored by the carrier, not here.
        </span>
      </p>

      {complete && (
        <p className="flex items-center gap-2 text-sm text-emerald-600 dark:text-emerald-400">
          <Check className="h-4 w-4" aria-hidden />
          Registered — numbers can be bought.
        </p>
      )}

      <Field label="Service address">
        <Select
          value={data?.address_id || ''}
          disabled={disabled || !data?.addresses?.length}
          onChange={(event) => choose({ address_id: event.target.value })}
        >
          <option value="">
            {data?.addresses?.length ? 'Choose an address' : 'None registered yet'}
          </option>
          {(data?.addresses || []).map((item) => (
            <option key={item.id} value={String(item.id)}>
              {describeAddress(item)}
            </option>
          ))}
        </Select>
      </Field>

      {addressForm ? (
        <fieldset className="space-y-3 rounded-2xl border border-border p-4">
          <legend className="px-1 text-sm font-medium">New service address</legend>
          <div className="grid gap-3 sm:grid-cols-2">
            <Field label="Nickname" hint="How you will recognise it">
              <Input value={addressForm.nickname} onChange={onField(setAddressForm, 'nickname')} />
            </Field>
            <Field label="Building name" hint="Optional">
              <Input value={addressForm.building_name} onChange={onField(setAddressForm, 'building_name')} />
            </Field>
            <Field label="Unit type" hint="Optional, e.g. Suite">
              <Input value={addressForm.unit_type} onChange={onField(setAddressForm, 'unit_type')} />
            </Field>
            <Field label="Unit number" hint="Optional">
              <Input value={addressForm.unit_number} onChange={onField(setAddressForm, 'unit_number')} />
            </Field>
            <Field label="Street number">
              <Input value={addressForm.street_number_first} onChange={onField(setAddressForm, 'street_number_first')} />
            </Field>
            <Field label="Street name">
              <Input value={addressForm.street_name} onChange={onField(setAddressForm, 'street_name')} />
            </Field>
            <Field label="Street type" hint="e.g. Street, Road">
              <Input value={addressForm.street_type} onChange={onField(setAddressForm, 'street_type')} />
            </Field>
            <Field label="Suburb or city" required>
              <Input required value={addressForm.city} onChange={onField(setAddressForm, 'city')} />
            </Field>
            <Field label="State" required hint="NSW, VIC, QLD…">
              <Input required value={addressForm.state} onChange={onField(setAddressForm, 'state')} />
            </Field>
            <Field label="Postcode" required hint="Four digits">
              <Input
                required
                inputMode="numeric"
                value={addressForm.postcode}
                onChange={onField(setAddressForm, 'postcode')}
              />
            </Field>
          </div>
          <div className="flex gap-2">
            <Button
              size="sm"
              isPending={addAddress.isPending}
              disabled={!addressForm.city || !addressForm.state || !/^\d{4}$/.test(addressForm.postcode)}
              onClick={() => addAddress.mutate().catch(() => {})}
            >
              Register address
            </Button>
            <Button size="sm" variant="ghost" onClick={() => setAddressForm(null)}>
              Cancel
            </Button>
          </div>
        </fieldset>
      ) : (
        <Button size="sm" variant="outline" disabled={disabled} onClick={() => setAddressForm(EMPTY_ADDRESS)}>
          Add a service address
        </Button>
      )}

      <Field label="Account holder">
        <Select
          value={data?.person_id || ''}
          disabled={disabled || !data?.owners?.length}
          onChange={(event) => choose({ person_id: event.target.value })}
        >
          <option value="">
            {data?.owners?.length ? 'Choose an account holder' : 'None registered yet'}
          </option>
          {(data?.owners || []).map((item) => (
            <option key={item.id} value={String(item.id)}>
              {item.nickname || [item.name_2, item.name_1].filter(Boolean).join(' ') || item.id}
            </option>
          ))}
        </Select>
      </Field>

      {personForm ? (
        <fieldset className="space-y-3 rounded-2xl border border-border p-4">
          <legend className="px-1 text-sm font-medium">New account holder</legend>
          <div className="grid gap-3 sm:grid-cols-2">
            <Field label="Title" required hint="Mr, Ms, Dr…">
              <Input required value={personForm.title} onChange={onField(setPersonForm, 'title')} />
            </Field>
            <Field label="Holder type" required>
              <Select value={personForm.person_type} onChange={onField(setPersonForm, 'person_type')}>
                {PERSON_TYPES.map((item) => (
                  <option key={item.value} value={item.value}>
                    {item.label}
                  </option>
                ))}
              </Select>
            </Field>
            <Field label="Given name" required>
              <Input required value={personForm.name_2} onChange={onField(setPersonForm, 'name_2')} />
            </Field>
            <Field label="Surname" required>
              <Input required value={personForm.name_1} onChange={onField(setPersonForm, 'name_1')} />
            </Field>
            <Field label="Date of birth" required>
              <Input required type="date" value={personForm.birthdate} onChange={onField(setPersonForm, 'birthdate')} />
            </Field>
            <Field label="Contact number" required>
              <Input required value={personForm.contact_number} onChange={onField(setPersonForm, 'contact_number')} />
            </Field>
            <Field label="Primary contact name" required>
              <Input required value={personForm.contact_name_1} onChange={onField(setPersonForm, 'contact_name_1')} />
            </Field>
            <Field label="Secondary contact name" required>
              <Input required value={personForm.contact_name_2} onChange={onField(setPersonForm, 'contact_name_2')} />
            </Field>
            <Field label="Nickname" required hint="How you will recognise this holder">
              <Input required value={personForm.nickname} onChange={onField(setPersonForm, 'nickname')} />
            </Field>
          </div>
          <div className="flex gap-2">
            <Button
              size="sm"
              isPending={addOwner.isPending}
              disabled={!personComplete(personForm)}
              onClick={() => addOwner.mutate().catch(() => {})}
            >
              Register account holder
            </Button>
            <Button size="sm" variant="ghost" onClick={() => setPersonForm(null)}>
              Cancel
            </Button>
          </div>
        </fieldset>
      ) : (
        <Button size="sm" variant="outline" disabled={disabled} onClick={() => setPersonForm(EMPTY_PERSON)}>
          Add an account holder
        </Button>
      )}
    </div>
  );
}

function onField(setter, key) {
  return (event) => setter((current) => ({ ...current, [key]: event.target.value }));
}

/** Blank optional fields are omitted rather than sent as empty strings: an
 *  address record should not claim a building called "". */
function stripEmpty(form) {
  return Object.fromEntries(
    Object.entries(form || {}).filter(([, value]) => String(value || '').trim() !== ''),
  );
}

function personComplete(form) {
  return Object.entries(form).every(([, value]) => String(value || '').trim() !== '');
}

function describeAddress(item) {
  if (item.nickname) return item.nickname;
  const street = [item.street_number_first, item.street_name, item.street_type]
    .filter(Boolean)
    .join(' ');
  return [street, item.city, item.state, item.postcode].filter(Boolean).join(', ') || String(item.id);
}
