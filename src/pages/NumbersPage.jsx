import React, { useState } from 'react';
import { Hash, Info, Plus, RefreshCw, RotateCw, ShieldAlert, Trash2 } from 'lucide-react';
import { cn } from '../lib/utils';
import { numbers as numbersApi } from '../api/endpoints';
import { useMutation, usePagination, useQuery } from '../hooks/useApi';
import { useAuth } from '../auth/AuthProvider';
import {
  Badge,
  Button,
  Card,
  CardHeader,
  DataTable,
  Dialog,
  EmptyState,
  ErrorState,
  Field,
  Input,
  PageHeader,
  Pagination,
  Select,
  Spinner,
} from '../components/ui';
import {
  ATTESTATION_LABELS,
  HEALTH_LABELS,
  HEALTH_TONES,
  formatDateTime,
  formatNumber,
  formatPercent,
  formatPhone,
  labelFor,
} from '../lib/format';

const COUNTRIES = [
  { code: 'AU', label: 'Australia' },
  { code: 'US', label: 'United States' },
  { code: 'GB', label: 'United Kingdom' },
  { code: 'NZ', label: 'New Zealand' },
  { code: 'CA', label: 'Canada' },
];

export default function NumbersPage() {
  const { hasRole } = useAuth();
  const page = usePagination(25);
  const [buyOpen, setBuyOpen] = useState(false);
  const [detailNumber, setDetailNumber] = useState(null);

  const providers = useQuery(({ signal }) => numbersApi.providers({ signal }));
  const query = useQuery(
    ({ signal }) => numbersApi.list({ limit: page.limit, offset: page.offset }, { signal }),
    { deps: [page.limit, page.offset] },
  );

  const rows = query.data?.items || [];

  return (
    <>
      <PageHeader
        title="Phone numbers"
        description="The caller IDs your campaigns and agents call from."
        actions={
          hasRole('supervisor') && (
            <Button onClick={() => setBuyOpen(true)} disabled={!providers.data?.length}>
              <Plus className="h-4 w-4" aria-hidden /> Buy a number
            </Button>
          )
        }
      />

      {providers.data?.length === 0 && (
        <ErrorState
          error={{
            message:
              'No telephony provider is configured on this server, so numbers cannot be bought or synced. An administrator needs to add Twilio, SignalWire or Telnyx credentials.',
            isNotConfigured: true,
          }}
        />
      )}

      <Card>
        <CardHeader
          title={query.data ? `${formatNumber(query.data.total)} numbers` : 'Numbers'}
          description="Health is computed from recorded call outcomes. A number with too few calls is not scored."
          actions={
            hasRole('supervisor') &&
            providers.data?.length > 0 && (
              <SyncButton providers={providers.data} onSynced={query.refetch} />
            )
          }
        />

        {query.error ? (
          <div className="p-4">
            <ErrorState error={query.error} onRetry={query.refetch} />
          </div>
        ) : query.isInitialLoad ? (
          <Spinner label="Loading numbers" />
        ) : (
          <>
            <DataTable
              columns={[
                {
                  key: 'phone_number',
                  header: 'Number',
                  render: (number) => (
                    <div className="min-w-0">
                      <p className="tabular-nums font-medium">{formatPhone(number.phone_number)}</p>
                      <p className="text-xs text-muted-foreground">
                        {number.provider}
                        {number.country && ` · ${number.country}`}
                        {number.locality && ` · ${number.locality}`}
                      </p>
                    </div>
                  ),
                },
                {
                  key: 'health',
                  header: 'Health',
                  render: (number) => (
                    <div className="flex items-center gap-2">
                      <Badge tone={HEALTH_TONES[number.health?.status] || 'neutral'}>
                        {labelFor(HEALTH_LABELS, number.health?.status)}
                      </Badge>
                      {/* An em dash, not 100: an unmeasured number has no score. */}
                      <span className="text-xs tabular-nums text-muted-foreground">
                        {number.health?.score ?? '—'}
                      </span>
                    </div>
                  ),
                },
                {
                  key: 'answer_rate',
                  header: 'Answer rate',
                  render: (number) => (
                    <div>
                      <span className="tabular-nums">
                        {formatPercent(number.health?.answer_rate)}
                      </span>
                      <p className="text-xs text-muted-foreground">
                        {number.health?.scored_attempts
                          ? `${formatNumber(number.health.scored_attempts)} calls`
                          : 'No calls yet'}
                      </p>
                    </div>
                  ),
                },
                {
                  key: 'assignment',
                  header: 'Assigned',
                  render: (number) =>
                    number.is_spare ? (
                      <Badge>Spare</Badge>
                    ) : number.assigned_to_user_id ? (
                      <span className="text-xs">User #{number.assigned_to_user_id}</span>
                    ) : (
                      <span className="text-xs text-muted-foreground">Unassigned</span>
                    ),
                },
                {
                  key: 'status',
                  header: 'Status',
                  render: (number) => (
                    <Badge tone={number.status === 'active' ? 'positive' : 'neutral'}>
                      {number.status}
                    </Badge>
                  ),
                },
                {
                  key: 'actions',
                  header: '',
                  align: 'right',
                  render: (number) => (
                    <Button variant="ghost" size="sm" onClick={() => setDetailNumber(number)}>
                      Details
                    </Button>
                  ),
                },
              ]}
              rows={rows}
              emptyState={
                <EmptyState
                  icon={Hash}
                  title="No numbers yet"
                  description="Buy a number to give your campaigns and agents a caller ID."
                  action={
                    hasRole('supervisor') &&
                    providers.data?.length > 0 && (
                      <Button onClick={() => setBuyOpen(true)}>Buy a number</Button>
                    )
                  }
                />
              }
            />
            <Pagination
              total={query.data?.total || 0}
              limit={page.limit}
              offset={page.offset}
              onNext={page.next}
              onPrevious={page.previous}
            />
          </>
        )}
      </Card>

      <BuyNumberDialog
        open={buyOpen}
        onClose={() => setBuyOpen(false)}
        providers={providers.data || []}
        onPurchased={query.refetch}
      />
      <NumberDetailDialog
        number={detailNumber}
        onClose={() => setDetailNumber(null)}
        onChanged={query.refetch}
      />
    </>
  );
}

function SyncButton({ providers, onSynced }) {
  const [provider, setProvider] = useState(providers[0]);
  const { mutate, isPending, error } = useMutation(() => numbersApi.sync(provider), {
    onSuccess: onSynced,
  });

  return (
    <div className="flex items-center gap-2">
      <Select
        value={provider}
        onChange={(event) => setProvider(event.target.value)}
        aria-label="Provider to sync"
        className="w-auto"
      >
        {providers.map((item) => (
          <option key={item} value={item}>
            {item}
          </option>
        ))}
      </Select>
      <Button
        variant="outline"
        size="sm"
        isPending={isPending}
        onClick={() => mutate().catch(() => {})}
        title={error?.message}
      >
        <RefreshCw className="h-4 w-4" aria-hidden /> Sync
      </Button>
    </div>
  );
}

function BuyNumberDialog({ open, onClose, providers, onPurchased }) {
  const [provider, setProvider] = useState(providers[0] || '');
  const [country, setCountry] = useState('AU');
  const [areaCode, setAreaCode] = useState('');
  const [selected, setSelected] = useState(null);

  const search = useMutation(() =>
    numbersApi.available({
      provider: provider || providers[0],
      country,
      area_code: areaCode || undefined,
    }),
  );

  const purchase = useMutation(
    () =>
      numbersApi.purchase({
        provider: provider || providers[0],
        phone_number: selected,
      }),
    {
      onSuccess: () => {
        onPurchased();
        onClose();
        setSelected(null);
      },
    },
  );

  return (
    <Dialog
      open={open}
      onClose={onClose}
      title="Buy a phone number"
      description="A new number starts unscored. It earns a health score once it has made calls."
      footer={
        <>
          <Button variant="outline" onClick={onClose}>
            Cancel
          </Button>
          <Button
            isPending={purchase.isPending}
            disabled={!selected}
            onClick={() => purchase.mutate().catch(() => {})}
          >
            Buy {selected ? formatPhone(selected) : 'number'}
          </Button>
        </>
      }
    >
      <div className="space-y-4">
        <ErrorState error={purchase.error || search.error} />

        <div className="grid gap-3 sm:grid-cols-3">
          <Field label="Provider">
            <Select value={provider} onChange={(event) => setProvider(event.target.value)}>
              {providers.map((item) => (
                <option key={item} value={item}>
                  {item}
                </option>
              ))}
            </Select>
          </Field>
          <Field label="Country">
            <Select value={country} onChange={(event) => setCountry(event.target.value)}>
              {COUNTRIES.map((item) => (
                <option key={item.code} value={item.code}>
                  {item.label}
                </option>
              ))}
            </Select>
          </Field>
          <Field label="Area code" hint="Optional">
            <Input
              value={areaCode}
              placeholder="e.g. 02"
              onChange={(event) => setAreaCode(event.target.value)}
            />
          </Field>
        </div>

        <Button
          variant="outline"
          className="w-full"
          isPending={search.isPending}
          onClick={() => {
            setSelected(null);
            search.mutate().catch(() => {});
          }}
        >
          Search available numbers
        </Button>

        {search.isPending ? (
          <Spinner label="Searching" />
        ) : search.data ? (
          search.data.length === 0 ? (
            <p className="rounded-xl bg-muted px-3 py-2 text-sm text-muted-foreground">
              No numbers are available in {country}
              {areaCode ? ` with area code ${areaCode}` : ''}. Try another area code.
            </p>
          ) : (
            <ul className="max-h-56 space-y-1.5 overflow-y-auto">
              {search.data.map((item) => (
                <li key={item.phone_number}>
                  <button
                    type="button"
                    onClick={() => setSelected(item.phone_number)}
                    className={cn(
                      'flex w-full items-center justify-between rounded-xl border px-3 py-2 text-left text-sm transition-colors',
                      selected === item.phone_number
                        ? 'border-primary bg-primary/5'
                        : 'border-border hover:bg-accent',
                    )}
                  >
                    <span className="tabular-nums">{formatPhone(item.phone_number)}</span>
                    <span className="text-xs text-muted-foreground">
                      {[item.locality, item.region].filter(Boolean).join(', ') || item.country}
                    </span>
                  </button>
                </li>
              ))}
            </ul>
          )
        ) : null}
      </div>
    </Dialog>
  );
}


function NumberDetailDialog({ number, onClose, onChanged }) {
  const { hasRole } = useAuth();
  const complaint = useMutation(() => numbersApi.reportComplaint(number.id, null), {
    onSuccess: onChanged,
  });
  const attestation = useMutation(() => numbersApi.refreshAttestation(number.id), {
    onSuccess: onChanged,
  });
  const rotate = useMutation((force) => numbersApi.rotate(number.id, force), {
    onSuccess: onChanged,
  });
  const release = useMutation(() => numbersApi.release(number.id), {
    onSuccess: () => {
      onChanged();
      onClose();
    },
  });

  if (!number) return null;
  const health = number.health;

  return (
    <Dialog
      open={Boolean(number)}
      onClose={onClose}
      title={formatPhone(number.phone_number)}
      description={`${number.provider}${number.country ? ` · ${number.country}` : ''}`}
      footer={<Button variant="outline" onClick={onClose}>Close</Button>}
    >
      <div className="space-y-5">
        <ErrorState
          error={complaint.error || attestation.error || rotate.error || release.error}
        />

        {rotate.data && (
          <div className="rounded-xl bg-muted p-3 text-sm">
            <p className="font-medium">
              {rotate.data.rotated ? 'Number rotated' : 'Number kept in service'}
            </p>
            <p className="mt-0.5 text-muted-foreground">{rotate.data.reason}</p>
            {rotate.data.replacement_number && (
              <p className="mt-1 tabular-nums">
                Replaced by {formatPhone(rotate.data.replacement_number)}
              </p>
            )}
          </div>
        )}

        <section>
          <h3 className="mb-2 text-xs font-semibold uppercase tracking-wide text-muted-foreground">
            Reputation
          </h3>
          <div className="grid grid-cols-2 gap-3 text-sm">
            <Detail label="Score" value={health?.score ?? 'Not scored'} />
            <Detail label="Status" value={labelFor(HEALTH_LABELS, health?.status)} />
            <Detail label="Answer rate" value={formatPercent(health?.answer_rate)} />
            <Detail label="Calls scored" value={formatNumber(health?.scored_attempts)} />
            <Detail label="Spam complaints" value={formatNumber(health?.spam_complaints)} />
            <Detail label="Carrier blocks" value={formatNumber(health?.carrier_blocks)} />
          </div>

          {/* The engine's own sentences. Every score is explained, and an
              unscored number says why it has no score rather than showing 100. */}
          {health?.reasons?.length > 0 && (
            <ul className="mt-3 space-y-1.5">
              {health.reasons.map((reason) => (
                <li key={reason} className="flex items-start gap-2 text-xs text-muted-foreground">
                  <Info className="mt-0.5 h-3.5 w-3.5 shrink-0" aria-hidden />
                  {reason}
                </li>
              ))}
            </ul>
          )}
        </section>

        <section>
          <h3 className="mb-2 text-xs font-semibold uppercase tracking-wide text-muted-foreground">
            Caller identity
          </h3>
          <Detail
            label="STIR/SHAKEN"
            value={labelFor(ATTESTATION_LABELS, health?.attestation, 'Not confirmed')}
          />
          <Detail
            label="Last checked"
            value={
              health?.attestation_checked_at
                ? formatDateTime(health.attestation_checked_at)
                : 'Never'
            }
          />
          {hasRole('supervisor') && (
            <Button
              variant="outline"
              size="sm"
              className="mt-2"
              isPending={attestation.isPending}
              onClick={() => attestation.mutate().catch(() => {})}
            >
              Check with the carrier
            </Button>
          )}
        </section>

        <section className="space-y-2">
          <h3 className="text-xs font-semibold uppercase tracking-wide text-muted-foreground">
            Actions
          </h3>
          <div className="flex flex-wrap gap-2">
            <Button
              variant="outline"
              size="sm"
              isPending={complaint.isPending}
              onClick={() => complaint.mutate().catch(() => {})}
            >
              <ShieldAlert className="h-4 w-4" aria-hidden /> Record a spam complaint
            </Button>

            {hasRole('admin') && (
              <>
                <Button
                  variant="outline"
                  size="sm"
                  isPending={rotate.isPending}
                  onClick={() => rotate.mutate(false).catch(() => {})}
                  title="Replaces the number only if its reputation justifies it"
                >
                  <RotateCw className="h-4 w-4" aria-hidden /> Rotate if needed
                </Button>
                <Button
                  variant="danger"
                  size="sm"
                  isPending={release.isPending}
                  disabled={Boolean(number.assigned_to_user_id)}
                  title={
                    number.assigned_to_user_id
                      ? 'Unassign it from its agent first'
                      : 'Give the number back to the carrier'
                  }
                  onClick={() => release.mutate().catch(() => {})}
                >
                  <Trash2 className="h-4 w-4" aria-hidden /> Release
                </Button>
              </>
            )}
          </div>
        </section>
      </div>
    </Dialog>
  );
}

function Detail({ label, value }) {
  return (
    <div className="flex items-center justify-between gap-4 py-1">
      <span className="text-muted-foreground">{label}</span>
      <span className="font-medium tabular-nums">{value ?? '—'}</span>
    </div>
  );
}
