import React, { useState } from 'react';
import { Link } from 'react-router-dom';
import { Check, Hash, Info, Plus, RefreshCw, RotateCw, ShieldAlert, Trash2 } from 'lucide-react';
import { cn } from '../lib/utils';
import { auth as authApi, carriers as carriersApi, numbers as numbersApi } from '../api/endpoints';
import { useMutation, usePagination, useQuery } from '../hooks/useApi';
import { useAuth } from '../auth/AuthProvider';
import ProcessSelect from '../components/processes/ProcessSelect';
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
  INBOUND_POLICY_LABELS,
  NUMBER_TYPE_LABELS,
  PROVIDER_LABELS,
  formatCurrency,
  formatDateTime,
  formatNumber,
  formatPercent,
  formatPhone,
  labelFor,
} from '../lib/format';
import { isModuleEnabled } from '../lib/productSurface';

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
  // Supervisors assign numbers, so they can read the team; agents cannot,
  // and for them the query is simply not made.
  const users = useQuery(({ signal }) => authApi.listUsers({ signal }), {
    enabled: hasRole('supervisor'),
  });
  const query = useQuery(
    ({ signal }) => numbersApi.list({ limit: page.limit, offset: page.offset }, { signal }),
    { deps: [page.limit, page.offset] },
  );

  const rows = query.data?.items || [];

  // Connecting a bought number to the voice engine can fail after the carrier
  // has already sold it; the number stays, marked, and this retries the step.
  const connect = useMutation((id) => numbersApi.connect(id), { onSuccess: query.refetch });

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

      <ErrorState error={connect.error} />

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
                      <p className="flex flex-wrap items-center gap-2 tabular-nums font-medium">
                        {formatPhone(number.phone_number)}
                        {/* A number on a carrier that only supplies transport
                            cannot place a call until the voice engine has been
                            taught to reach it. Saying so here is the difference
                            between a number that looks fine and a campaign that
                            fails on its first lead. */}
                        {number.provider === 'crazytel' && !number.bridged && (
                          <>
                            <Badge tone="caution">Not connected</Badge>
                            {hasRole('supervisor') && (
                              <Button
                                variant="outline"
                                size="sm"
                                isPending={connect.isPending}
                                onClick={(event) => {
                                  event.stopPropagation();
                                  connect.mutate(number.id).catch(() => {});
                                }}
                              >
                                Connect
                              </Button>
                            )}
                          </>
                        )}
                      </p>
                      <p className="text-xs text-muted-foreground">
                        {labelFor(PROVIDER_LABELS, number.provider)}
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
                    <div className="flex flex-wrap items-center justify-end gap-2 lg:justify-start">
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
                      <span className="text-xs">{userName(users.data, number.assigned_to_user_id)}</span>
                    ) : number.assignment_type === 'ai' ? (
                      <Badge tone="info">AI agents</Badge>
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
        users={users.data || []}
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
    <div className="flex w-full flex-wrap items-center gap-2 sm:w-auto">
      <Select
        value={provider}
        onChange={(event) => setProvider(event.target.value)}
        aria-label="Provider to sync"
        className="w-full sm:w-auto"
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
  const [filters, setFilters] = useState({ country: 'AU', area_code: '', state: '', city: '', number_type: '' });
  const [selected, setSelected] = useState(null);

  const active = provider || providers[0];

  // Carriers disagree about how inventory is addressed — an area code means
  // nothing to an Australian carrier, which sells by state and number type.
  // The carrier says which dimensions it honours, so the form never offers a
  // control whose value would be dropped on the way out.
  const capabilities = useQuery(
    ({ signal }) => numbersApi.capabilities(active, { signal }),
    { deps: [active], enabled: open && Boolean(active) },
  );
  const honours = (field) => capabilities.data?.search_filters?.includes(field);

  const states = useQuery(
    ({ signal }) => carriersApi.states(active, filters.country, { signal }),
    { deps: [active, filters.country], enabled: open && Boolean(active) && honours('state') },
  );

  // A carrier the organisation pays directly debits number fees from its own
  // account balance, which is a different purse from this platform's wallet.
  const balance = useQuery(
    ({ signal }) => carriersApi.balance(active, { signal }),
    { deps: [active], enabled: open && Boolean(active) && Boolean(capabilities.data?.requires_registration) },
  );

  const search = useMutation(() =>
    numbersApi.available({
      provider: active,
      country: filters.country,
      // Only what this carrier understands is sent.
      area_code: honours('area_code') ? filters.area_code || undefined : undefined,
      state: honours('state') ? filters.state || undefined : undefined,
      city: honours('city') ? filters.city || undefined : undefined,
      number_type: honours('number_type') ? filters.number_type || undefined : undefined,
    }),
  );

  const [notice, setNotice] = useState(null);
  const purchase = useMutation(
    () => numbersApi.purchase({ provider: active, phone_number: selected }),
    {
      onSuccess: (bought) => {
        onPurchased();
        setSelected(null);
        if (bought?.connection_issue) {
          // Bought and recorded, but not yet dialable: say so here, where the
          // operator is looking, rather than closing on a half-finished state.
          setNotice(
            `${formatPhone(bought.phone_number)} is bought but not connected yet: ${bought.connection_issue} Use “Connect” on the number to try again.`,
          );
          return;
        }
        onClose();
      },
    },
  );

  const set = (patch) => setFilters((current) => ({ ...current, ...patch }));
  const balanceLine =
    balance.data != null ? (
      <p className="text-xs text-muted-foreground" data-testid="carrier-balance">
        {labelFor(PROVIDER_LABELS, active)} balance {formatCurrency(balance.data)} — the carrier
        debits the setup and monthly fees from this, not from your platform wallet.
      </p>
    ) : null;
  const needsRegistration =
    capabilities.data?.requires_registration && !capabilities.data?.registered;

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
            disabled={!selected || needsRegistration}
            onClick={() => purchase.mutate().catch(() => {})}
          >
            Buy {selected ? formatPhone(selected) : 'number'}
          </Button>
        </>
      }
    >
      <div className="space-y-4">
        <ErrorState error={purchase.error || search.error} />

        {needsRegistration && (
          <p className="flex items-start gap-2 rounded-xl border border-amber-500/30 bg-amber-500/5 px-3 py-2 text-xs">
            <Info className="mt-0.5 h-3.5 w-3.5 shrink-0" aria-hidden />
            <span>
              {labelFor(PROVIDER_LABELS, active)} numbers must be registered to a
              service address and an account holder before they can be bought —
              the address is given to emergency services. Add both under{' '}
              <Link to="/settings" className="font-medium underline">
                Settings → Carrier
              </Link>
              .
            </span>
          </p>
        )}

        {notice && <ErrorState error={{ message: notice, isNotConfigured: true }} />}

        <div className="grid gap-3 sm:grid-cols-3">
          <Field label="Provider">
            <Select value={provider} onChange={(event) => { setProvider(event.target.value); setSelected(null); }}>
              {providers.map((item) => (
                <option key={item} value={item}>
                  {labelFor(PROVIDER_LABELS, item)}
                </option>
              ))}
            </Select>
          </Field>
          <Field label="Country">
            <Select value={filters.country} onChange={(event) => set({ country: event.target.value, state: '' })}>
              {COUNTRIES.map((item) => (
                <option key={item.code} value={item.code}>
                  {item.label}
                </option>
              ))}
            </Select>
          </Field>

          {honours('area_code') && (
            <Field label="Area code" hint="Optional">
              <Input
                value={filters.area_code}
                placeholder="e.g. 02"
                onChange={(event) => set({ area_code: event.target.value })}
              />
            </Field>
          )}

          {honours('number_type') && (
            <Field label="Number type" hint="Mobile caller IDs are answered more often">
              <Select
                value={filters.number_type}
                onChange={(event) => set({ number_type: event.target.value })}
              >
                <option value="">Any</option>
                {(capabilities.data?.number_types || []).map((item) => (
                  <option key={item} value={item}>
                    {labelFor(NUMBER_TYPE_LABELS, item)}
                  </option>
                ))}
              </Select>
            </Field>
          )}

          {honours('state') && (
            <Field label="State" hint="Where the carrier has stock">
              <Select value={filters.state} onChange={(event) => set({ state: event.target.value, city: '' })}>
                <option value="">Any</option>
                {(states.data || []).map((item) => (
                  <option key={item} value={item}>
                    {item}
                  </option>
                ))}
              </Select>
            </Field>
          )}

          {honours('city') && (
            <Field label="City" hint="Optional">
              <Input
                value={filters.city}
                placeholder="e.g. Sydney"
                onChange={(event) => set({ city: event.target.value })}
              />
            </Field>
          )}
        </div>

        {balanceLine}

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
              No numbers match that search in {filters.country}. Try a different
              {honours('state') ? ' state or number type' : ' area code'}.
            </p>
          ) : (
            <ul className="max-h-56 space-y-1.5 overflow-y-auto">
              {search.data.map((item) => (
                <li key={item.phone_number}>
                  <button
                    type="button"
                    onClick={() => setSelected(item.phone_number)}
                    className={cn(
                      'flex w-full items-center justify-between gap-3 rounded-xl border px-3 py-2 text-left text-sm transition-colors',
                      selected === item.phone_number
                        ? 'border-primary bg-primary/5'
                        : 'border-border hover:bg-accent',
                    )}
                  >
                    <span className="tabular-nums">{formatPhone(item.phone_number)}</span>
                    <span className="flex items-center gap-2 text-xs text-muted-foreground">
                      {item.capabilities?.number_type && (
                        <Badge tone="neutral">{item.capabilities.number_type}</Badge>
                      )}
                      <span>
                        {[item.locality, item.region].filter(Boolean).join(', ') || item.country}
                      </span>
                      {item.monthly_cost != null && (
                        <span className="tabular-nums">
                          {formatCurrency(item.monthly_cost)}/mo
                          {item.capabilities?.setup_fee > 0 && (
                            <> + {formatCurrency(item.capabilities.setup_fee)} setup</>
                          )}
                        </span>
                      )}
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


function NumberDetailDialog({ number, users = [], onClose, onChanged }) {
  const { hasRole } = useAuth();
  const assign = useMutation((payload) => numbersApi.assign(number.id, payload), {
    onSuccess: onChanged,
  });
  const inbound = useMutation(
    ({ policy, processId }) => numbersApi.setInbound(number.id, policy, processId ?? null),
    {
    onSuccess: onChanged,
  },
  );
  const capabilities = useQuery(
    ({ signal }) => numbersApi.capabilities(number?.provider, { signal }),
    { deps: [number?.provider], enabled: Boolean(number) },
  );
  // The AI can answer only where something can run it: the carrier's own
  // network, or a voice engine the number is connected to.
  const aiCanAnswer = Boolean(capabilities.data?.hosts_inbound_agent || number?.bridged);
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
  const connect = useMutation(() => numbersApi.connect(number.id), { onSuccess: onChanged });

  if (!number) return null;
  const health = number.health;
  const needsBridge = Boolean(capabilities.data?.requires_bridge);
  const humanCalling = isModuleEnabled('human_calling');
  const assignableUsers = humanCalling
    ? users
    : users.filter((user) => user.id === number.assigned_to_user_id);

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
          error={
            assign.error || inbound.error || complaint.error || attestation.error || rotate.error || release.error || connect.error
          }
        />

        {needsBridge && (
          <section>
            <h3 className="mb-2 text-xs font-semibold uppercase tracking-wide text-muted-foreground">
              Connection
            </h3>
            {/* A carrier that only supplies transport: the number is dialled
                and answered through the voice engine over the carrier's SIP
                trunk, and until that link exists it can do neither. */}
            {number.bridged ? (
              <p className="flex items-center gap-2 text-sm text-emerald-600 dark:text-emerald-400">
                <Check className="h-4 w-4" aria-hidden />
                Connected to the voice engine through the carrier trunk. Campaigns can dial from it and the AI can answer it.
              </p>
            ) : (
              <div className="flex flex-wrap items-center gap-3 text-sm">
                <Badge tone="caution">Not connected</Badge>
                <span className="text-muted-foreground">
                  Bought, but the voice engine cannot reach it yet, so it cannot make or take calls.
                </span>
                {hasRole('supervisor') && (
                  <Button
                    variant="outline"
                    size="sm"
                    isPending={connect.isPending}
                    onClick={() => connect.mutate().catch(() => {})}
                  >
                    Connect
                  </Button>
                )}
              </div>
            )}
          </section>
        )}

        {hasRole('supervisor') && (
          <section>
            <h3 className="mb-2 text-xs font-semibold uppercase tracking-wide text-muted-foreground">
              Assigned to
            </h3>
            {/* A person's number is theirs alone: it rings their device and is
                never dialled by campaigns. "AI agents" puts it in the campaign
                pool explicitly. Unassigned numbers are in that pool too. */}
            <Select
              value={assignmentValue(number)}
              disabled={assign.isPending || number.status !== 'active'}
              onChange={(event) => {
                const value = event.target.value;
                const payload =
                  value === 'ai' ? { assignment: 'ai' } : value ? { user_id: Number(value) } : {};
                assign.mutate(payload).catch(() => {});
              }}
              aria-label="Assigned to"
            >
              <option value="">Unassigned (campaigns may dial from it)</option>
              <option value="ai">AI agents (campaign pool)</option>
              {assignableUsers.map((user) => (
                <option key={user.id} value={String(user.id)}>
                  {user.full_name || user.email}
                </option>
              ))}
            </Select>

            <h3 className="mb-2 mt-4 text-xs font-semibold uppercase tracking-wide text-muted-foreground">
              When someone rings it
            </h3>
            <Select
              value={number.inbound_policy || 'ai'}
              disabled={inbound.isPending || number.status !== 'active'}
              onChange={(event) =>
                inbound.mutate({ policy: event.target.value, processId: number.process_id }).catch(() => {})
              }
              aria-label="Inbound policy"
            >
              <option value="ai" disabled={!aiCanAnswer}>
                {INBOUND_POLICY_LABELS.ai}
                {!aiCanAnswer ? ' — needs SignalWire or a connected Crazytel number' : ''}
              </option>
              {(humanCalling || number.inbound_policy === 'person') && (
                <option value="person" disabled={!number.assigned_to_user_id}>
                  {INBOUND_POLICY_LABELS.person}
                  {!number.assigned_to_user_id ? ' — assign a person first' : ''}
                </option>
              )}
              <option value="none">{INBOUND_POLICY_LABELS.none}</option>
            </Select>

            {(number.inbound_policy || 'ai') === 'ai' && aiCanAnswer && (
              <>
                <h3 className="mb-2 mt-4 text-xs font-semibold uppercase tracking-wide text-muted-foreground">
                  The AI answers with
                </h3>
                <ProcessSelect
                  value={number.process_id ?? null}
                  disabled={inbound.isPending || number.status !== 'active'}
                  emptyLabel="The default process"
                  ariaLabel="Inbound call process"
                  onChange={(processId) => inbound.mutate({ policy: 'ai', processId }).catch(() => {})}
                />
              </>
            )}
          </section>
        )}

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

function assignmentValue(number) {
  if (number.assigned_to_user_id) return String(number.assigned_to_user_id);
  return number.assignment_type === 'ai' ? 'ai' : '';
}

function userName(users, userId) {
  const user = (users || []).find((item) => item.id === userId);
  return user ? user.full_name || user.email : `User #${userId}`;
}

function Detail({ label, value }) {
  return (
    <div className="flex items-center justify-between gap-4 py-1">
      <span className="text-muted-foreground">{label}</span>
      <span className="font-medium tabular-nums">{value ?? '—'}</span>
    </div>
  );
}
