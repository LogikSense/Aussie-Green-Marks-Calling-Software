import React, { useState } from 'react';
import { Link, useNavigate, useParams } from 'react-router-dom';
import { ArrowLeft, Pause, PhoneCall, Play, Plus, Users } from 'lucide-react';
import { campaigns as campaignsApi, settings as settingsApi } from '../api/endpoints';
import { useMutation, usePagination, useQuery } from '../hooks/useApi';
import { useAuth } from '../auth/AuthProvider';
import { LeadProgressBar } from '../components/charts';
import VoicePicker from '../components/voice/VoicePicker';
import HandoffEditor, { handoffComplete, handoffPayload } from '../components/handoff/HandoffEditor';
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
  FieldGroup,
  Input,
  PageHeader,
  Pagination,
  Select,
  Spinner,
  Stat,
  Textarea,
} from '../components/ui';
import {
  CAMPAIGN_STATUS_LABELS,
  CAMPAIGN_STATUS_TONES,
  LEAD_STATUS_LABELS,
  LEAD_STATUS_TONES,
  OUTCOME_LABELS,
  PROVIDER_LABELS,
  formatDateTime,
  formatNumber,
  formatPercent,
  formatRelative,
  formatTalkTime,
  labelFor,
} from '../lib/format';

const WEEKDAYS = [
  { value: 1, label: 'Mon' },
  { value: 2, label: 'Tue' },
  { value: 3, label: 'Wed' },
  { value: 4, label: 'Thu' },
  { value: 5, label: 'Fri' },
  { value: 6, label: 'Sat' },
  { value: 7, label: 'Sun' },
];

// ===================================================================== list
export default function CampaignsPage() {
  const { hasRole } = useAuth();
  const page = usePagination(20);
  const [createOpen, setCreateOpen] = useState(false);

  const query = useQuery(
    ({ signal }) => campaignsApi.list({ limit: page.limit, offset: page.offset }, { signal }),
    { deps: [page.limit, page.offset], pollMs: 20_000 },
  );

  const rows = query.data?.items || [];

  return (
    <>
      <PageHeader
        title="Campaigns"
        description="Outbound calling programmes and their progress."
        actions={
          hasRole('supervisor') && (
            <Button onClick={() => setCreateOpen(true)}>
              <Plus className="h-4 w-4" aria-hidden /> New campaign
            </Button>
          )
        }
      />

      <ErrorState error={query.error} onRetry={query.refetch} />

      {query.isInitialLoad ? (
        <Spinner label="Loading campaigns" />
      ) : rows.length === 0 ? (
        <Card>
          <EmptyState
            icon={PhoneCall}
            title="No campaigns yet"
            description="A campaign calls a list of contacts with an AI agent, within the hours you set and at the pace you set."
            action={
              hasRole('supervisor') && (
                <Button onClick={() => setCreateOpen(true)}>
                  <Plus className="h-4 w-4" aria-hidden /> Create a campaign
                </Button>
              )
            }
          />
        </Card>
      ) : (
        <>
          <div className="grid gap-4">
            {rows.map((campaign) => (
              <CampaignCard key={campaign.id} campaign={campaign} />
            ))}
          </div>
          <Card>
            <Pagination
              total={query.data?.total || 0}
              limit={page.limit}
              offset={page.offset}
              onNext={page.next}
              onPrevious={page.previous}
            />
          </Card>
        </>
      )}

      <CreateCampaignDialog
        open={createOpen}
        onClose={() => setCreateOpen(false)}
        onCreated={query.refetch}
      />
    </>
  );
}

function CampaignCard({ campaign }) {
  const progress = campaign.progress;

  return (
    <Card className="p-5">
      <div className="flex flex-wrap items-start justify-between gap-4">
        <div className="min-w-0">
          <div className="flex flex-wrap items-center gap-2">
            <Link
              to={`/campaigns/${campaign.id}`}
              className="text-base font-semibold tracking-tight hover:underline"
            >
              {campaign.name}
            </Link>
            <Badge tone={CAMPAIGN_STATUS_TONES[campaign.status]}>
              {labelFor(CAMPAIGN_STATUS_LABELS, campaign.status)}
            </Badge>
            <Badge>{labelFor(PROVIDER_LABELS, campaign.provider)}</Badge>
          </div>
          {campaign.description && (
            <p className="mt-1 text-sm text-muted-foreground">{campaign.description}</p>
          )}
        </div>
        <Button as={Link} to={`/campaigns/${campaign.id}`} variant="outline" size="sm">
          Open
        </Button>
      </div>

      <div className="mt-5 grid grid-cols-2 gap-4 sm:grid-cols-4">
        <Figure label="Contacts" value={formatNumber(progress?.total_leads)} />
        <Figure label="Calls made" value={formatNumber(progress?.calls_made)} />
        <Figure
          label="Connect rate"
          // Null until calls have been made — an em dash, not 0%.
          value={formatPercent(progress?.connect_rate)}
        />
        <Figure label="Remaining" value={formatNumber(progress?.leads_remaining)} />
      </div>

      {progress?.total_leads > 0 && (
        <div className="mt-5">
          <LeadProgressBar
            leadsByStatus={progress.leads_by_status}
            total={progress.total_leads}
          />
        </div>
      )}
    </Card>
  );
}

function Figure({ label, value }) {
  return (
    <div>
      <p className="text-xs uppercase tracking-wide text-muted-foreground">{label}</p>
      <p className="mt-0.5 text-lg font-semibold tabular-nums">{value}</p>
    </div>
  );
}

// =================================================================== detail
export function CampaignDetailPage() {
  const { campaignId } = useParams();
  const { hasRole } = useAuth();
  const page = usePagination(25);
  const [statusFilter, setStatusFilter] = useState('');
  const [addOpen, setAddOpen] = useState(false);

  const campaign = useQuery(
    ({ signal }) => campaignsApi.get(campaignId, { signal }),
    { deps: [campaignId], pollMs: 10_000 },
  );

  const leads = useQuery(
    ({ signal }) =>
      campaignsApi.listLeads(
        campaignId,
        { limit: page.limit, offset: page.offset, status: statusFilter || undefined },
        { signal },
      ),
    { deps: [campaignId, page.limit, page.offset, statusFilter], pollMs: 10_000 },
  );

  const control = useMutation(
    (action) => campaignsApi[action](campaignId),
    { onSuccess: () => { campaign.refetch(); leads.refetch(); } },
  );

  if (campaign.isInitialLoad) return <Spinner label="Loading campaign" />;
  if (campaign.error) return <ErrorState error={campaign.error} onRetry={campaign.refetch} />;

  const data = campaign.data;
  const progress = data.progress;
  const isRunning = data.status === 'running';

  return (
    <>
      <Button as={Link} to="/campaigns" variant="ghost" size="sm" className="-ml-3">
        <ArrowLeft className="h-4 w-4" aria-hidden /> All campaigns
      </Button>

      <PageHeader
        title={data.name}
        description={data.description}
        actions={
          hasRole('supervisor') && (
            <>
              <Button variant="outline" onClick={() => setAddOpen(true)}>
                <Users className="h-4 w-4" aria-hidden /> Add contacts
              </Button>
              {isRunning ? (
                <Button
                  variant="outline"
                  isPending={control.isPending}
                  onClick={() => control.mutate('pause').catch(() => {})}
                >
                  <Pause className="h-4 w-4" aria-hidden /> Pause
                </Button>
              ) : (
                <Button
                  isPending={control.isPending}
                  disabled={data.status === 'archived'}
                  onClick={() => control.mutate('start').catch(() => {})}
                >
                  <Play className="h-4 w-4" aria-hidden /> Start calling
                </Button>
              )}
            </>
          )
        }
      />

      <ErrorState error={control.error} />

      {!data.created_by_user_id && <ClaimOwnershipNotice campaign={data} onClaimed={campaign.refetch} />}

      <div className="flex flex-wrap items-center gap-2">
        <Badge tone={CAMPAIGN_STATUS_TONES[data.status]}>
          {labelFor(CAMPAIGN_STATUS_LABELS, data.status)}
        </Badge>
        <Badge>{labelFor(PROVIDER_LABELS, data.provider)}</Badge>
        <span className="text-xs text-muted-foreground">
          Calls {data.calling_window_start?.slice(0, 5)}–{data.calling_window_end?.slice(0, 5)} in
          each contact&rsquo;s own timezone, on{' '}
          {(data.calling_days || []).map((day) => WEEKDAYS[day - 1]?.label).join(', ')}
        </span>
      </div>

      <div className="grid gap-4 sm:grid-cols-2 xl:grid-cols-4">
        <Stat label="Contacts" value={formatNumber(progress?.total_leads)} />
        <Stat label="Calls made" value={formatNumber(progress?.calls_made)} />
        <Stat
          label="Connect rate"
          value={formatPercent(progress?.connect_rate)}
          hint={progress?.calls_made ? undefined : 'No calls yet'}
        />
        <Stat label="Talk time" value={formatTalkTime(progress?.talk_seconds)} />
      </div>

      {progress?.total_leads > 0 && (
        <Card className="p-5">
          <LeadProgressBar leadsByStatus={progress.leads_by_status} total={progress.total_leads} />
        </Card>
      )}

      {hasRole('supervisor') && (
        <>
          <CampaignProcessCard campaign={data} onSaved={campaign.refetch} />
          {/* Campaigns set up before call processes keep their own voice and
              hand-offs editable until they are moved to a process. */}
          {!data.process_id && (data.voice_settings || data.handoff_settings || data.agent_prompt || data.voice_agent_id) && (
            <>
              <CampaignVoiceCard campaign={data} onSaved={campaign.refetch} />
              <CampaignHandoffCard campaign={data} onSaved={campaign.refetch} />
            </>
          )}
        </>
      )}

      <Card>
        <CardHeader
          title="Contacts in this campaign"
          description="Each contact's dialling state, and why it is in that state."
          actions={
            <Select
              value={statusFilter}
              onChange={(event) => {
                setStatusFilter(event.target.value);
                page.reset();
              }}
              aria-label="Filter by status"
              className="w-full sm:w-auto"
            >
              <option value="">All states</option>
              {Object.entries(LEAD_STATUS_LABELS).map(([value, label]) => (
                <option key={value} value={value}>
                  {label}
                </option>
              ))}
            </Select>
          }
        />

        {leads.error ? (
          <div className="p-4">
            <ErrorState error={leads.error} onRetry={leads.refetch} />
          </div>
        ) : leads.isInitialLoad ? (
          <Spinner label="Loading contacts" />
        ) : (
          <>
            <DataTable
              columns={[
                {
                  key: 'status',
                  header: 'State',
                  render: (lead) => (
                    <Badge tone={LEAD_STATUS_TONES[lead.status]}>
                      {labelFor(LEAD_STATUS_LABELS, lead.status)}
                    </Badge>
                  ),
                },
                {
                  key: 'contact',
                  header: 'Contact',
                  render: (lead) => (
                    <Link to={`/contacts/${lead.contact_id}`} className="hover:underline">
                      #{lead.contact_id}
                    </Link>
                  ),
                },
                {
                  key: 'attempt_count',
                  header: 'Attempts',
                  render: (lead) => <span className="tabular-nums">{lead.attempt_count}</span>,
                },
                {
                  key: 'last_outcome',
                  header: 'Last outcome',
                  render: (lead) =>
                    lead.last_outcome ? labelFor(OUTCOME_LABELS, lead.last_outcome) : '—',
                },
                {
                  key: 'next_attempt_at',
                  header: 'Next attempt',
                  render: (lead) =>
                    lead.next_attempt_at ? (
                      <span className="text-xs text-muted-foreground">
                        {formatRelative(lead.next_attempt_at)}
                      </span>
                    ) : (
                      '—'
                    ),
                },
                {
                  key: 'status_reason',
                  header: 'Why',
                  // The reason the engine recorded, so a campaign that is not
                  // progressing can be diagnosed here rather than in the logs.
                  render: (lead) => (
                    <span className="text-xs text-muted-foreground">
                      {lead.status_reason || '—'}
                    </span>
                  ),
                },
              ]}
              rows={leads.data?.items || []}
              emptyState={
                <EmptyState
                  icon={Users}
                  title="No contacts in this campaign"
                  description="Add contacts before starting it."
                  action={
                    hasRole('supervisor') && (
                      <Button onClick={() => setAddOpen(true)}>Add contacts</Button>
                    )
                  }
                />
              }
            />
            <Pagination
              total={leads.data?.total || 0}
              limit={page.limit}
              offset={page.offset}
              onNext={page.next}
              onPrevious={page.previous}
            />
          </>
        )}
      </Card>

      <AddLeadsDialog
        open={addOpen}
        onClose={() => setAddOpen(false)}
        campaignId={campaignId}
        onAdded={() => {
          campaign.refetch();
          leads.refetch();
        }}
      />
    </>
  );
}

/**
 * A campaign with no owner cannot run: calls are billed to the owner, and the
 * dialer refuses rather than guessing who to charge. Campaigns carried over
 * from the old schema have none, because it had no such column.
 */
function CampaignProcessCard({ campaign, onSaved }) {
  const { hasRole } = useAuth();
  const [draft, setDraft] = useState(campaign.process_id ?? null);
  const changed = draft !== (campaign.process_id ?? null);
  const save = useMutation(() => campaignsApi.update(campaign.id, { process_id: draft }), { onSuccess: onSaved });

  return (
    <Card>
      <CardHeader
        title="Call process"
        description="What the agent says and what it must find out on this campaign's calls. Applies to calls placed from now on."
        actions={
          changed && (
            <>
              <Button variant="outline" size="sm" onClick={() => setDraft(campaign.process_id ?? null)}>
                Reset
              </Button>
              <Button size="sm" isPending={save.isPending} onClick={() => save.mutate().catch(() => {})}>
                Save process
              </Button>
            </>
          )
        }
      />
      <div className="space-y-3 p-5">
        <ErrorState error={save.error} />
        <ProcessSelect
          value={draft}
          disabled={!hasRole('supervisor')}
          emptyLabel={
            campaign.agent_prompt || campaign.voice_agent_id
              ? 'Its own instructions (set up before call processes)'
              : 'Use the default process'
          }
          onChange={setDraft}
        />
        {campaign.process_id && (
          <Link to="/processes" className="text-xs font-medium underline">
            Edit call processes
          </Link>
        )}
      </div>
    </Card>
  );
}

function CampaignVoiceCard({ campaign, onSaved }) {
  // Held locally while it is being edited, so moving a slider does not save on
  // every frame; the campaign's stored value is what it resets to.
  const [draft, setDraft] = useState(campaign.voice_settings || null);
  const stored = campaign.voice_settings || null;
  const changed = JSON.stringify(draft) !== JSON.stringify(stored);

  const save = useMutation(
    () => campaignsApi.update(campaign.id, { voice_settings: draft?.voice_id ? draft : null }),
    { onSuccess: onSaved },
  );

  return (
    <Card>
      <CardHeader
        title="Voice"
        description={
          stored
            ? 'How this campaign sounds. Changes apply to calls placed from now on.'
            : "This campaign speaks with your organisation's default voice."
        }
        actions={
          changed && (
            <>
              <Button variant="outline" size="sm" onClick={() => setDraft(stored)}>
                Reset
              </Button>
              <Button
                size="sm"
                isPending={save.isPending}
                onClick={() => save.mutate().catch(() => {})}
              >
                Save voice
              </Button>
            </>
          )
        }
      />
      <div className="space-y-4 p-5">
        <ErrorState error={save.error} />
        <VoicePicker provider={campaign.provider} value={draft} onChange={setDraft} />
      </div>
    </Card>
  );
}

function CampaignHandoffCard({ campaign, onSaved }) {
  const [draft, setDraft] = useState(campaign.handoff_settings || null);
  const stored = campaign.handoff_settings || null;
  const changed = JSON.stringify(draft) !== JSON.stringify(stored);
  const engines = useQuery(({ signal }) => settingsApi.engines({ signal }));
  const engine = (engines.data || []).find((item) => item.provider === campaign.provider);

  const save = useMutation(
    () => campaignsApi.update(campaign.id, { handoff_settings: handoffPayload(draft) }),
    { onSuccess: onSaved },
  );

  return (
    <Card>
      <CardHeader
        title="Hand off to a person"
        description={
          stored
            ? 'Where this campaign\'s agent may transfer the call. Applies to calls placed from now on.'
            : "This campaign uses your organisation's hand-off destinations, if any."
        }
        actions={
          changed && (
            <>
              <Button variant="outline" size="sm" onClick={() => setDraft(stored)}>
                Reset
              </Button>
              <Button
                size="sm"
                isPending={save.isPending}
                disabled={draft && !handoffComplete(draft)}
                onClick={() => save.mutate().catch(() => {})}
              >
                Save hand-off
              </Button>
            </>
          )
        }
      />
      <div className="space-y-4 p-5">
        <ErrorState error={save.error} />
        <HandoffEditor
          provider={campaign.provider}
          supportsWarm={engine ? engine.supports_warm_handoff : true}
          value={draft}
          onChange={setDraft}
        />
      </div>
    </Card>
  );
}

function ClaimOwnershipNotice({ campaign, onClaimed }) {
  const { user, hasRole } = useAuth();
  const claim = useMutation(
    () => campaignsApi.update(campaign.id, { created_by_user_id: user.id }),
    { onSuccess: onClaimed },
  );

  return (
    <Card className="flex flex-wrap items-center justify-between gap-4 border-amber-500/30 bg-amber-500/5 p-4">
      <div className="min-w-0">
        <p className="text-sm font-medium">This campaign has no owner</p>
        <p className="mt-0.5 text-xs text-muted-foreground">
          Calls are billed to the campaign&rsquo;s owner, so it cannot start until one is
          set.
        </p>
        <ErrorState error={claim.error} className="mt-2" />
      </div>
      {hasRole('admin') && (
        <Button
          variant="outline"
          size="sm"
          isPending={claim.isPending}
          onClick={() => claim.mutate().catch(() => {})}
        >
          Bill it to me
        </Button>
      )}
    </Card>
  );
}

function AddLeadsDialog({ open, onClose, campaignId, onAdded }) {
  const [result, setResult] = useState(null);
  const { mutate, isPending, error, reset } = useMutation(
    () => campaignsApi.addLeads(campaignId, { all_contacts: true }),
    {
      onSuccess: (response) => {
        setResult(response);
        onAdded();
      },
    },
  );

  const close = () => {
    setResult(null);
    reset();
    onClose();
  };

  return (
    <Dialog
      open={open}
      onClose={close}
      title="Add contacts to this campaign"
      footer={
        result ? (
          <Button onClick={close}>Done</Button>
        ) : (
          <>
            <Button variant="outline" onClick={close}>
              Cancel
            </Button>
            <Button isPending={isPending} onClick={() => mutate().catch(() => {})}>
              Add all contacts
            </Button>
          </>
        )
      }
    >
      {result ? (
        <div className="space-y-2 text-sm">
          <p>
            <span className="font-medium tabular-nums">{formatNumber(result.added)}</span> contacts
            added.
          </p>
          {result.already_present > 0 && (
            <p className="text-muted-foreground">
              {formatNumber(result.already_present)} were already in this campaign.
            </p>
          )}
          {result.skipped_unreachable > 0 && (
            <p className="text-amber-700 dark:text-amber-400">
              {formatNumber(result.skipped_unreachable)} skipped — their phone numbers cannot
              be read, so they could never be called.
            </p>
          )}
        </div>
      ) : (
        <div className="space-y-3">
          <ErrorState error={error} />
          <p className="text-sm text-muted-foreground">
            Every contact with a usable phone number that is not already in this campaign will
            be added. Contacts whose number could not be read are skipped and reported.
          </p>
        </div>
      )}
    </Dialog>
  );
}

function CreateCampaignDialog({ open, onClose, onCreated }) {
  const navigate = useNavigate();
  const settings = useQuery(({ signal }) => settingsApi.get({ signal }), { enabled: open });

  const [form, setForm] = useState({
    name: '',
    description: '',
    provider: '',
    process_id: null,
    max_concurrent_calls: 5,
    calls_per_minute: 20,
    max_attempts: 3,
    calling_window_start: '09:00',
    calling_window_end: '20:00',
    calling_days: [1, 2, 3, 4, 5],
    default_timezone: Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC',
  });

  const available = settings.data?.available_voice_providers || [];
  const vapiReady = available.includes('vapi');
  // Vapi stays in the menu before a key is saved. An empty menu is what an
  // operator hits the first time they open this field.
  const choices = vapiReady ? available : [...available, 'vapi'];
  const provider = form.provider || available[0] || '';
  const { mutate, isPending, error } = useMutation(
    () =>
      campaignsApi.create({
        ...form,
        provider,
        calling_window_start: `${form.calling_window_start}:00`,
        calling_window_end: `${form.calling_window_end}:00`,
        description: form.description || undefined,
        // Omitted rather than null, so the organisation's default process applies.
        process_id: form.process_id ?? undefined,
      }),
    {
      onSuccess: (campaign) => {
        onCreated();
        onClose();
        navigate(`/campaigns/${campaign.id}`);
      },
    },
  );

  const toggleDay = (day) =>
    setForm((current) => ({
      ...current,
      calling_days: current.calling_days.includes(day)
        ? current.calling_days.filter((value) => value !== day)
        : [...current.calling_days, day].sort(),
    }));

  return (
    <Dialog
      open={open}
      onClose={onClose}
      title="New campaign"
      description="It is created paused. Nothing is called until you start it."
      footer={
        <>
          <Button variant="outline" onClick={onClose}>
            Cancel
          </Button>
          <Button
            isPending={isPending}
            disabled={
              !form.name || !provider || (form.handoff_settings && !handoffComplete(form.handoff_settings))
            }
            onClick={() => mutate().catch(() => {})}
          >
            Create campaign
          </Button>
        </>
      }
    >
      <div className="space-y-4">
        <ErrorState error={error} />

        {available.length === 0 && !settings.isLoading && (
          <ErrorState
            error={{
              message:
                'No voice provider is configured. Add a Vapi API key under Settings, or ask an administrator to enable SignalWire.',
              isNotConfigured: true,
            }}
          />
        )}

        <Field label="Name" required>
          <Input
            required
            value={form.name}
            placeholder="Spring solar outreach"
            onChange={(event) => setForm({ ...form, name: event.target.value })}
          />
        </Field>

        <Field label="Description">
          <Input
            value={form.description}
            onChange={(event) => setForm({ ...form, description: event.target.value })}
          />
        </Field>

        <Field label="Voice provider" required>
          <Select
            value={provider}
            onChange={(event) => setForm({ ...form, provider: event.target.value })}
          >
            {!provider && <option value="">Choose a provider</option>}
            {choices.map((option) => (
              <option key={option} value={option} disabled={option === 'vapi' && !vapiReady}>
                {option === 'vapi' && !vapiReady
                  ? 'Vapi — add the API key in Settings'
                  : labelFor(PROVIDER_LABELS, option)}
              </option>
            ))}
          </Select>
        </Field>

        <Field
          label="Call process"
          hint="What the agent says and what it must find out. Manage processes under Call processes."
        >
          <ProcessSelect
            value={form.process_id}
            emptyLabel="Use the default process"
            onChange={(process_id) => setForm({ ...form, process_id })}
          />
        </Field>

        <div className="grid gap-4 sm:grid-cols-2">
          <Field label="Calls from" hint="In each contact's own timezone.">
            <Input
              type="time"
              value={form.calling_window_start}
              onChange={(event) =>
                setForm({ ...form, calling_window_start: event.target.value })
              }
            />
          </Field>
          <Field label="Calls until">
            <Input
              type="time"
              value={form.calling_window_end}
              onChange={(event) => setForm({ ...form, calling_window_end: event.target.value })}
            />
          </Field>
        </div>

        <FieldGroup label="Days" hint="Contacts are only called on these days, locally to them.">
          <div className="flex flex-wrap gap-1.5">
            {WEEKDAYS.map((day) => (
              <Button
                key={day.value}
                type="button"
                size="sm"
                variant={form.calling_days.includes(day.value) ? 'primary' : 'outline'}
                onClick={() => toggleDay(day.value)}
              >
                {day.label}
              </Button>
            ))}
          </div>
        </FieldGroup>

        <div className="grid gap-4 sm:grid-cols-3">
          <Field label="Concurrent calls" hint="At most">
            <Input
              type="number"
              min={1}
              max={200}
              value={form.max_concurrent_calls}
              onChange={(event) =>
                setForm({ ...form, max_concurrent_calls: Number(event.target.value) })
              }
            />
          </Field>
          <Field label="Calls per minute">
            <Input
              type="number"
              min={1}
              max={600}
              value={form.calls_per_minute}
              onChange={(event) =>
                setForm({ ...form, calls_per_minute: Number(event.target.value) })
              }
            />
          </Field>
          <Field label="Attempts per contact">
            <Input
              type="number"
              min={1}
              max={10}
              value={form.max_attempts}
              onChange={(event) => setForm({ ...form, max_attempts: Number(event.target.value) })}
            />
          </Field>
        </div>
      </div>
    </Dialog>
  );
}
