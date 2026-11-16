import React, { useState } from 'react';
import { Link, useParams } from 'react-router-dom';
import { ArrowLeft, Ban, Download, PhoneCall, RefreshCw, Search } from 'lucide-react';
import { resolveApiUrl } from '../api/client';
import { calls as callsApi, processes as processesApi } from '../api/endpoints';
import { useDebounced, useMutation, usePagination, useQuery } from '../hooks/useApi';
import {
  Badge,
  Button,
  Card,
  CardHeader,
  DataTable,
  EmptyState,
  ErrorState,
  Input,
  PageHeader,
  Pagination,
  Select,
  Spinner,
  Stat,
} from '../components/ui';
import {
  CALL_STATUS_LABELS,
  OUTCOME_LABELS,
  OUTCOME_TONES,
  formatCurrency,
  formatDateTime,
  formatDuration,
  formatNumber,
  formatPhone,
  CALL_DIRECTION_LABELS,
  CALL_KIND_LABELS,
  labelFor,
} from '../lib/format';
import { isModuleEnabled } from '../lib/productSurface';

const LIVE_STATUSES = new Set(['queued', 'ringing', 'in_progress']);

export default function CallsPage() {
  const page = usePagination(25);
  const [search, setSearch] = useState('');
  const [outcome, setOutcome] = useState('');
  const [direction, setDirection] = useState('');
  const [kind, setKind] = useState('');
  const humanCalling = isModuleEnabled('human_calling');
  const debouncedSearch = useDebounced(search);

  const query = useQuery(
    ({ signal }) =>
      callsApi.list(
        {
          limit: page.limit,
          offset: page.offset,
          search: debouncedSearch || undefined,
          outcome: outcome || undefined,
          direction: direction || undefined,
          kind: kind || undefined,
        },
        { signal },
      ),
    { deps: [page.limit, page.offset, debouncedSearch, outcome, direction, kind], pollMs: 15_000 },
  );

  const rows = query.data?.items || [];

  return (
    <>
      <PageHeader title="Call history" description="Every attempt, and how it ended." />

      <Card>
        <CardHeader
          title={query.data ? `${formatNumber(query.data.total)} calls` : 'Calls'}
          actions={
            <div className="flex w-full min-w-0 flex-wrap items-center gap-2 sm:w-auto">
              <div className="relative w-full sm:w-56">
                <Search
                  className="pointer-events-none absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-muted-foreground"
                  aria-hidden
                />
                <Input
                  value={search}
                  onChange={(event) => {
                    setSearch(event.target.value);
                    page.reset();
                  }}
                  placeholder="Search by number"
                  aria-label="Search calls"
                  className="w-full pl-9"
                />
              </div>
              <Select
                value={direction}
                onChange={(event) => {
                  setDirection(event.target.value);
                  page.reset();
                }}
                aria-label="Filter by direction"
                className="w-full sm:w-auto"
              >
                <option value="">All calls</option>
                {Object.entries(CALL_DIRECTION_LABELS).map(([value, label]) => (
                  <option key={value} value={value}>
                    {label}
                  </option>
                ))}
              </Select>
              {humanCalling && (
                <Select
                  value={kind}
                  onChange={(event) => {
                    setKind(event.target.value);
                    page.reset();
                  }}
                  aria-label="Filter by who spoke"
                  className="w-full sm:w-auto"
                >
                  <option value="">AI and human</option>
                  {Object.entries(CALL_KIND_LABELS).map(([value, label]) => (
                    <option key={value} value={value}>
                      {label} calls
                    </option>
                  ))}
                </Select>
              )}
              <Select
                value={outcome}
                onChange={(event) => {
                  setOutcome(event.target.value);
                  page.reset();
                }}
                aria-label="Filter by outcome"
                className="w-full sm:w-auto"
              >
                <option value="">All outcomes</option>
                {Object.entries(OUTCOME_LABELS).map(([value, label]) => (
                  <option key={value} value={value}>
                    {label}
                  </option>
                ))}
              </Select>
            </div>
          }
        />

        {query.error ? (
          <div className="p-4">
            <ErrorState error={query.error} onRetry={query.refetch} />
          </div>
        ) : query.isInitialLoad ? (
          <Spinner label="Loading calls" />
        ) : (
          <>
            <DataTable
              columns={[
                {
                  key: 'direction',
                  header: '',
                  render: (call) => (
                    <span className="flex flex-wrap gap-1">
                      <Badge tone={call.direction === 'inbound' ? 'info' : 'neutral'}>
                        {labelFor(CALL_DIRECTION_LABELS, call.direction)}
                      </Badge>
                      {humanCalling && call.kind === 'human' && <Badge tone="positive">Human</Badge>}
                    </span>
                  ),
                },
                {
                  key: 'to_number',
                  header: 'Called',
                  render: (call) => (
                    <div className="min-w-0">
                      <p className="tabular-nums">{formatPhone(call.to_number)}</p>
                      {call.from_number && (
                        <p className="text-xs text-muted-foreground tabular-nums">
                          from {formatPhone(call.from_number)}
                        </p>
                      )}
                    </div>
                  ),
                },
                {
                  key: 'outcome',
                  header: 'Outcome',
                  render: (call) =>
                    call.outcome ? (
                      <Badge tone={OUTCOME_TONES[call.outcome] || 'neutral'}>
                        {labelFor(OUTCOME_LABELS, call.outcome)}
                      </Badge>
                    ) : (
                      <Badge tone="info">
                        {labelFor(CALL_STATUS_LABELS, call.status)}
                      </Badge>
                    ),
                },
                {
                  key: 'duration_seconds',
                  header: 'Duration',
                  render: (call) => (
                    <span className="tabular-nums">{formatDuration(call.duration_seconds)}</span>
                  ),
                },
                {
                  key: 'cost_credits',
                  header: 'Cost',
                  render: (call) => (
                    <span className="tabular-nums text-muted-foreground">
                      {call.cost_credits != null ? formatCurrency(call.cost_credits) : '—'}
                    </span>
                  ),
                },
                {
                  key: 'created_at',
                  header: 'When',
                  render: (call) => (
                    <span className="text-xs text-muted-foreground">
                      {formatDateTime(call.created_at)}
                    </span>
                  ),
                },
                {
                  key: 'open',
                  header: '',
                  align: 'right',
                  render: (call) => (
                    <Button as={Link} to={`/calls/${call.id}`} variant="ghost" size="sm">
                      Open
                    </Button>
                  ),
                },
              ]}
              rows={rows}
              emptyState={
                <EmptyState
                  icon={PhoneCall}
                  title={search || outcome ? 'No calls match that filter' : 'No calls yet'}
                  description={
                    search || outcome
                      ? 'Try a different search or outcome.'
                      : 'Calls appear here as soon as a campaign or the dialer places one.'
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
    </>
  );
}

// =================================================================== detail
export function CallDetailPage() {
  const { callId } = useParams();

  const query = useQuery(({ signal }) => callsApi.get(callId, { signal }), {
    deps: [callId],
    // Only poll while the call is still running; a finished call does not change.
    pollMs: 5_000,
  });

  const call = query.data;
  const isLive = call && LIVE_STATUSES.has(call.status);

  const sync = useMutation(() => callsApi.sync(callId), { onSuccess: query.refetch });
  const cancel = useMutation(() => callsApi.cancel(callId), { onSuccess: query.refetch });

  if (query.isInitialLoad) return <Spinner label="Loading call" />;
  if (query.error) return <ErrorState error={query.error} onRetry={query.refetch} />;

  return (
    <>
      <Button as={Link} to="/calls" variant="ghost" size="sm" className="-ml-3">
        <ArrowLeft className="h-4 w-4" aria-hidden /> Call history
      </Button>

      <PageHeader
        title={formatPhone(call.to_number)}
        description={call.outcome_label || labelFor(CALL_STATUS_LABELS, call.status)}
        actions={
          <>
            <Button
              variant="outline"
              isPending={sync.isPending}
              onClick={() => sync.mutate().catch(() => {})}
            >
              <RefreshCw className="h-4 w-4" aria-hidden /> Refresh from provider
            </Button>
            {isLive && (
              <Button
                variant="danger"
                isPending={cancel.isPending}
                onClick={() => cancel.mutate().catch(() => {})}
              >
                <Ban className="h-4 w-4" aria-hidden /> End call
              </Button>
            )}
          </>
        }
      />

      <ErrorState error={sync.error || cancel.error} />

      <div className="grid gap-4 sm:grid-cols-2 xl:grid-cols-4">
        <Stat
          label="Outcome"
          value={call.outcome ? labelFor(OUTCOME_LABELS, call.outcome) : 'In progress'}
        />
        <Stat label="Duration" value={formatDuration(call.duration_seconds)} />
        <Stat
          label="Cost"
          value={call.cost_credits != null ? formatCurrency(call.cost_credits) : null}
          hint={
            call.cost_credits != null && Number(call.cost_credits) === 0
              ? 'Not connected, so not charged'
              : undefined
          }
        />
        <Stat
          label="Sentiment"
          // Present only when the voice provider reported one. The softphone
          // used to display a fixed "Positive (0.88)" on every call.
          value={
            call.sentiment_label ||
            (call.sentiment_score != null ? call.sentiment_score.toFixed(2) : null)
          }
          hint={
            call.sentiment_label || call.sentiment_score != null
              ? 'Reported by the voice provider'
              : 'Not reported for this call'
          }
        />
      </div>

      <div className="grid gap-4 lg:grid-cols-3">
        <Card className="lg:col-span-2">
          <CardHeader
            title="Transcript"
            description="As supplied by the voice provider once the call ended."
          />
          <div className="p-6">
            {call.transcript ? (
              <pre className="whitespace-pre-wrap font-sans text-sm leading-relaxed">
                {call.transcript}
              </pre>
            ) : (
              <EmptyState
                title="No transcript"
                description={
                  isLive
                    ? 'The transcript arrives when the call ends.'
                    : 'The provider did not supply one for this call. If callbacks are not configured, use Refresh from provider.'
                }
              />
            )}
          </div>
        </Card>

        <div className="space-y-4">
          {call.summary && (
            <Card>
              <CardHeader title="Summary" />
              <p className="p-6 text-sm leading-relaxed">{call.summary}</p>
            </Card>
          )}

          {call.process_id && <CallAnswers call={call} />}

          {call.recording_url && (
            <Card>
              <CardHeader title="Recording" />
              <div className="space-y-3 p-6">
                <audio
                  controls
                  preload="none"
                  src={resolveApiUrl(call.recording_url)}
                  className="w-full"
                >
                  Your browser cannot play this recording.
                </audio>
                <Button
                  as="a"
                  href={resolveApiUrl(call.recording_url)}
                  target="_blank"
                  rel="noreferrer"
                  variant="outline"
                  size="sm"
                >
                  <Download className="h-4 w-4" aria-hidden /> Open recording
                </Button>
              </div>
            </Card>
          )}

          <Card>
            <CardHeader title="Details" />
            <dl className="divide-y divide-border text-sm">
              <Detail label="Provider" value={call.provider} />
              <Detail label="Direction" value={call.direction} />
              <Detail
                label="Caller ID"
                value={call.from_number ? formatPhone(call.from_number) : '—'}
              />
              <Detail label="Started" value={formatDateTime(call.started_at)} />
              <Detail label="Answered" value={formatDateTime(call.answered_at)} />
              <Detail label="Ended" value={formatDateTime(call.ended_at)} />
              {call.campaign_id && (
                <Detail
                  label="Campaign"
                  value={
                    <Link to={`/campaigns/${call.campaign_id}`} className="text-primary hover:underline">
                      #{call.campaign_id}
                    </Link>
                  }
                />
              )}
            </dl>
          </Card>
        </div>
      </div>
    </>
  );
}

function Detail({ label, value }) {
  return (
    <div className="flex items-center justify-between gap-4 px-6 py-2.5">
      <dt className="text-muted-foreground">{label}</dt>
      <dd className="text-right font-medium">{value || '—'}</dd>
    </div>
  );
}

/** What the agent found out, labelled as the call's process names it. */
function CallAnswers({ call }) {
  const process = useQuery(({ signal }) => processesApi.get(call.process_id, { signal }), {
    deps: [call.process_id],
  });
  const fields = process.data?.capture_fields || [];
  if (!fields.length) return null;

  const show = (value) => {
    if (value === null || value === undefined) return 'Not given';
    if (value === true) return 'Yes';
    if (value === false) return 'No';
    return String(value);
  };

  return (
    <Card>
      <CardHeader title="What the agent found out" description={process.data?.name} />
      <dl className="divide-y divide-border px-6 pb-4 text-sm">
        {fields.map((field) => (
          <div key={field.key} className="flex justify-between gap-4 py-2">
            <dt className="text-muted-foreground">{field.label}</dt>
            <dd className={call.answers?.[field.key] == null ? 'text-muted-foreground' : 'font-medium'}>
              {call.answers ? show(call.answers[field.key]) : 'Arrives when the call ends'}
            </dd>
          </div>
        ))}
      </dl>
    </Card>
  );
}
