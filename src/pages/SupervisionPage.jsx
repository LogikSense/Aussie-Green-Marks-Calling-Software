import React, { useState } from 'react';
import { Link } from 'react-router-dom';
import { Ear, Mic, PhoneForwarded, Radio, ShieldAlert } from 'lucide-react';
import { supervision as supervisionApi } from '../api/endpoints';
import TransferDialog from '../components/calls/TransferDialog';
import { useMutation, useQuery } from '../hooks/useApi';
import {
  Badge,
  Button,
  Card,
  CardHeader,
  Dialog,
  EmptyState,
  ErrorState,
  PageHeader,
  Spinner,
  Stat,
} from '../components/ui';
import {
  CALL_STATUS_LABELS,
  formatDuration,
  formatNumber,
  formatPhone,
  formatRelative,
  labelFor,
} from '../lib/format';

/**
 * Live operations.
 *
 * Every call on this screen is a row in the database that a provider confirmed.
 * The previous version of this page rendered two invented agents — "Sarah
 * Jenkins" and "Alex Rivera" — with invented sentiment scores, invented
 * durations and header counters typed directly into the markup.
 *
 * The four controls are real conference operations. Listen joins muted,
 * whisper joins muted while coaching the agent's leg, barge joins unmuted, and
 * take over replaces the agent. Previously listen and whisper were empty
 * branches that changed nothing but still wrote an audit record claiming a
 * supervisor had monitored the call.
 */

const MODES = [
  {
    mode: 'listen',
    label: 'Listen',
    icon: Ear,
    description: 'Join muted. Neither party hears you.',
    variant: 'outline',
  },
  {
    mode: 'whisper',
    label: 'Whisper',
    icon: Mic,
    description: 'Coach the agent. The customer does not hear you.',
    variant: 'outline',
  },
  {
    mode: 'barge',
    label: 'Barge in',
    icon: Radio,
    description: 'Join unmuted. Both parties hear you.',
    variant: 'secondary',
  },
  {
    mode: 'takeover',
    label: 'Take over',
    icon: PhoneForwarded,
    description: 'Replace the agent on this call.',
    variant: 'danger',
  },
];

const POLL_MS = 5_000;

export default function SupervisionPage() {
  const liveCalls = useQuery(({ signal }) => supervisionApi.liveCalls({ signal }), {
    pollMs: POLL_MS,
  });
  const sessions = useQuery(({ signal }) => supervisionApi.sessions({ signal }), {
    pollMs: POLL_MS,
  });

  const calls = liveCalls.data || [];
  const activeSessions = sessions.data || [];

  return (
    <>
      <PageHeader
        title="Live calls"
        description="Calls in progress right now, and the supervision sessions on them."
      />

      <ErrorState error={liveCalls.error} onRetry={liveCalls.refetch} />

      <div className="grid gap-4 sm:grid-cols-3">
        <Stat label="Calls in progress" value={formatNumber(calls.length)} />
        <Stat
          label="Being supervised"
          value={formatNumber(activeSessions.length)}
          hint="Sessions the carrier confirmed"
        />
        <Stat
          label="Longest running"
          value={
            calls.length
              ? formatDuration(Math.max(...calls.map((call) => call.duration_seconds || 0)))
              : null
          }
        />
      </div>

      {liveCalls.isInitialLoad ? (
        <Spinner label="Loading live calls" />
      ) : calls.length === 0 ? (
        <Card>
          <EmptyState
            icon={Radio}
            title="No calls in progress"
            description="This updates every few seconds. Start a campaign or place a call from the dialer, and it will appear here."
          />
        </Card>
      ) : (
        <div className="grid gap-4 lg:grid-cols-2">
          {calls.map((call) => (
            <LiveCallCard
              key={call.call_id}
              call={call}
              session={activeSessions.find((item) => item.agent_user_id === call.agent_user_id)}
              onChanged={() => {
                liveCalls.refetch();
                sessions.refetch();
              }}
            />
          ))}
        </div>
      )}

      {activeSessions.length > 0 && (
        <Card>
          <CardHeader
            title="Active supervision"
            description="Only sessions the carrier confirmed appear here. A failed attempt is recorded as failed and is not shown."
          />
          <ul className="divide-y divide-border">
            {activeSessions.map((session) => (
              <SessionRow key={session.session_id} session={session} onEnded={sessions.refetch} />
            ))}
          </ul>
        </Card>
      )}
    </>
  );
}

function LiveCallCard({ call, session, onChanged }) {
  const [pendingMode, setPendingMode] = useState(null);
  const [transferOpen, setTransferOpen] = useState(false);
  const supervise = useMutation(
    (mode) => supervisionApi.start(call.call_id, mode),
    { onSuccess: onChanged },
  );

  return (
    <Card className="p-5">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0">
          <p className="truncate text-base font-semibold tabular-nums">
            {formatPhone(call.to_number)}
          </p>
          <p className="text-xs text-muted-foreground">
            {call.from_number ? `from ${formatPhone(call.from_number)}` : 'No caller ID recorded'}
            {call.campaign_id && (
              <>
                {' · '}
                <Link to={`/campaigns/${call.campaign_id}`} className="hover:underline">
                  campaign #{call.campaign_id}
                </Link>
              </>
            )}
          </p>
        </div>
        <div className="text-right">
          <Badge tone="info">{labelFor(CALL_STATUS_LABELS, call.status)}</Badge>
          <p className="mt-1 text-xs tabular-nums text-muted-foreground">
            {formatDuration(call.duration_seconds)}
          </p>
        </div>
      </div>

      {/* Shown only when the provider actually reported a sentiment; most
          calls have none, and inventing one is what this page used to do. */}
      {(call.sentiment_label || call.sentiment_score != null) && (
        <div className="mt-3 rounded-xl bg-muted px-3 py-2 text-xs">
          <span className="text-muted-foreground">Provider sentiment: </span>
          <span className="font-medium">
            {call.sentiment_label || call.sentiment_score.toFixed(2)}
          </span>
        </div>
      )}

      {session && (
        <p className="mt-3 flex items-center gap-1.5 text-xs font-medium text-primary">
          <ShieldAlert className="h-3.5 w-3.5" aria-hidden />
          You are {session.mode} on this call
        </p>
      )}

      <ErrorState error={supervise.error} className="mt-3" />

      <div className="mt-4 grid grid-cols-2 gap-2 sm:grid-cols-4">
        {MODES.map((item) => (
          <Button
            key={item.mode}
            variant={item.variant}
            size="sm"
            title={item.description}
            isPending={supervise.isPending && pendingMode === item.mode}
            disabled={supervise.isPending}
            onClick={() => {
              setPendingMode(item.mode);
              supervise.mutate(item.mode).catch(() => {});
            }}
            className="flex-col gap-1 py-2 h-auto"
          >
            <item.icon className="h-4 w-4" aria-hidden />
            <span className="text-[11px]">{item.label}</span>
          </Button>
        ))}
      </div>

      <div className="mt-3 flex items-center justify-between gap-2">
        <Button variant="outline" size="sm" onClick={() => setTransferOpen(true)}>
          <PhoneForwarded className="h-4 w-4" aria-hidden /> Transfer
        </Button>
        <Button as={Link} to={`/calls/${call.call_id}`} variant="ghost" size="sm">
          Open call
        </Button>
      </div>

      <TransferDialog
        open={transferOpen}
        onClose={() => setTransferOpen(false)}
        callId={call.call_id}
        campaignId={call.campaign_id}
        onTransferred={onChanged}
      />
    </Card>
  );
}

function SessionRow({ session, onEnded }) {
  const end = useMutation(() => supervisionApi.end(session.session_id), { onSuccess: onEnded });

  return (
    <li className="flex flex-wrap items-center justify-between gap-3 px-6 py-3">
      <div className="min-w-0">
        <p className="text-sm font-medium capitalize">{session.mode}</p>
        <p className="text-xs text-muted-foreground">
          Started {formatRelative(session.started_at)}
          {session.conference && ` · ${session.conference}`}
        </p>
      </div>
      <Button
        variant="outline"
        size="sm"
        isPending={end.isPending}
        onClick={() => end.mutate().catch(() => {})}
      >
        End session
      </Button>
    </li>
  );
}
