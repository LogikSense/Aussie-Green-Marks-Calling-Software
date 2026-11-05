import React, { useCallback, useEffect, useRef, useState } from 'react';
import { useSearchParams } from 'react-router-dom';
import { Device } from '@twilio/voice-sdk';
import {
  Bot,
  Delete,
  Search,
  X,
  Mic,
  MicOff,
  Pause,
  Phone,
  PhoneForwarded,
  PhoneIncoming,
  PhoneOff,
  Play,
} from 'lucide-react';
import {
  calls as callsApi,
  contacts as contactsApi,
  supervision as supervisionApi,
  telephony as telephonyApi,
} from '../api/endpoints';
import { useDebounced, useMutation, useQuery } from '../hooks/useApi';
import { useAuth } from '../auth/AuthProvider';
import TransferDialog from '../components/calls/TransferDialog';
import ProcessSelect from '../components/processes/ProcessSelect';
import {
  Badge,
  Button,
  Card,
  CardHeader,
  ErrorState,
  Field,
  Input,
  PageHeader,
  Select,
  Spinner,
} from '../components/ui';
import { USER_DEVICE_LABELS, formatDuration, formatPhone, labelFor } from '../lib/format';
import { isModuleEnabled, placeCallLabel } from '../lib/productSurface';

/**
 * The dialer.
 *
 * Two ways to place a call, and the difference is made explicit rather than
 * hidden behind a dropdown label:
 *
 *   - **Call myself** — the platform rings *your* device first (your phone,
 *     your desk phone, or this browser), you accept, and the customer is then
 *     rung from the business number. Both legs sit in a recorded bridge, so
 *     hold, transfer and supervision work, and the call is in history.
 *   - **Send the AI agent** — the platform places the call and the agent speaks.
 *
 * What used to be here: a browser-only call that the platform never recorded,
 * never wrote to history, and could not hold or transfer, because it went
 * straight from the browser to the carrier without a call record behind it.
 */

const DIAL_KEYS = ['1', '2', '3', '4', '5', '6', '7', '8', '9', '*', '0', '#'];
const CALL_POLL_MS = 2000;

export default function DialerPage() {
  const [searchParams] = useSearchParams();
  const humanCalling = isModuleEnabled('human_calling');
  // A number on the URL is who to call. It opens the manual call only when
  // that module is part of this delivery; otherwise the AI agent places it.
  const [mode, setMode] = useState(humanCalling && searchParams.get('to') ? 'me' : 'agent');
  const [destination, setDestination] = useState(searchParams.get('to') || '');
  // Who is being called: a contact from the CRM, or just a typed number.
  const [contact, setContact] = useState(
    searchParams.get('contact') ? { id: Number(searchParams.get('contact')), name: null } : null,
  );
  const contactId = contact?.id ?? null;

  const pickContact = (item) => {
    setContact({ id: item.id, name: `${item.first_name} ${item.last_name}`.trim() });
    setDestination(item.phone_e164);
  };
  const typeNumber = (value) => {
    setContact(null);
    setDestination(value);
  };

  const callerIds = useQuery(({ signal }) => telephonyApi.callerIds({ signal }), {
    enabled: humanCalling,
  });

  return (
    <>
      <PageHeader
        title={placeCallLabel()}
        description={
          humanCalling
            ? 'Place a single call — yourself, or with your AI agent.'
            : 'Place a single call. Your AI agent speaks.'
        }
      />

      <div className="grid min-w-0 gap-4 lg:grid-cols-[minmax(0,380px)_minmax(0,1fr)]">
        <Card className="p-5">
          {humanCalling && (
            <div className="mb-4 grid grid-cols-2 gap-2">
              <Button
                variant={mode === 'agent' ? 'primary' : 'outline'}
                onClick={() => setMode('agent')}
              >
                <Bot className="h-4 w-4" aria-hidden /> AI agent
              </Button>
              <Button
                variant={mode === 'me' ? 'primary' : 'outline'}
                onClick={() => setMode('me')}
              >
                <Phone className="h-4 w-4" aria-hidden /> Call myself
              </Button>
            </div>
          )}

          <ContactPicker selected={contact} onPick={pickContact} onClear={() => setContact(null)} />
          <Keypad value={destination} onChange={typeNumber} />
        </Card>

        {mode === 'agent' || !humanCalling ? (
          <AgentCallPanel destination={destination} contactId={contactId} onPlaced={() => setDestination('')} />
        ) : (
          <HumanCallPanel
            destination={destination}
            contactId={contactId}
            callerIds={callerIds.data || []}
            callerIdsError={callerIds.error}
          />
        )}
      </div>
    </>
  );
}

/**
 * Pick someone from the CRM. The number field below fills from the contact,
 * and the call is recorded against them; typing a number clears the pick.
 */
function ContactPicker({ selected, onPick, onClear }) {
  const [term, setTerm] = useState('');
  const search = useDebounced(term.trim(), 250);
  const results = useQuery(
    ({ signal }) => contactsApi.list({ search, limit: 8 }, { signal }),
    { deps: [search], enabled: search.length >= 2 },
  );
  const items = (results.data?.items || []).filter((item) => item.phone_e164);

  if (selected) {
    return (
      <div className="mb-4 flex items-center justify-between gap-2 rounded-xl border border-primary/30 bg-primary/5 px-3 py-2 text-sm">
        <span>
          Calling <span className="font-medium">{selected.name || `contact #${selected.id}`}</span>
        </span>
        <Button variant="ghost" size="sm" onClick={onClear} aria-label="Clear contact">
          <X className="h-4 w-4" aria-hidden />
        </Button>
      </div>
    );
  }

  return (
    <div className="mb-4 space-y-2">
      <Field label="Contact" hint="Search your contacts by name or number, or type a number below.">
        <div className="relative">
          <Search className="pointer-events-none absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-muted-foreground" aria-hidden />
          <Input
            value={term}
            onChange={(event) => setTerm(event.target.value)}
            placeholder="Priya, or 0491…"
            className="pl-9"
            aria-label="Search contacts"
          />
        </div>
      </Field>
      {search.length >= 2 && (
        <ul className="max-h-48 overflow-y-auto rounded-xl border border-border" aria-label="Matching contacts">
          {results.isLoading && <li className="px-3 py-2 text-xs text-muted-foreground">Searching…</li>}
          {!results.isLoading && items.length === 0 && (
            <li className="px-3 py-2 text-xs text-muted-foreground">No contact with a phone number matches.</li>
          )}
          {items.map((item) => (
            <li key={item.id}>
              <button
                type="button"
                className="flex w-full items-center justify-between px-3 py-2 text-left text-sm hover:bg-accent"
                onClick={() => {
                  onPick(item);
                  setTerm('');
                }}
              >
                <span>{`${item.first_name} ${item.last_name}`.trim()}</span>
                <span className="tabular-nums text-muted-foreground">{formatPhone(item.phone_e164)}</span>
              </button>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

function Keypad({ value, onChange }) {
  return (
    <div className="space-y-4">
      <Field label="Number to call" hint="International format is safest: +61 491 570 156">
        <Input
          value={value}
          onChange={(event) => onChange(event.target.value)}
          placeholder="+61 491 570 156"
          className="text-center text-lg tabular-nums"
          aria-label="Number to call"
        />
      </Field>

      <div className="grid grid-cols-3 gap-2">
        {DIAL_KEYS.map((key) => (
          <Button
            key={key}
            variant="outline"
            className="h-12 text-base"
            onClick={() => onChange(value + key)}
          >
            {key}
          </Button>
        ))}
      </div>

      <Button
        variant="ghost"
        className="w-full"
        onClick={() => onChange(value.slice(0, -1))}
        disabled={!value}
      >
        <Delete className="h-4 w-4" aria-hidden /> Delete
      </Button>
    </div>
  );
}

// =========================================================== AI agent call
function AgentCallPanel({ destination, contactId, onPlaced }) {
  const [names, setNames] = useState({ first_name: '', last_name: '' });
  const [processId, setProcessId] = useState(null);

  const dial = useMutation(
    () =>
      callsApi.dial({
        phone: destination,
        // A picked contact gives the agent everything known about them.
        contact_id: contactId || undefined,
        process_id: processId ?? undefined,
        first_name: contactId ? undefined : names.first_name || undefined,
        last_name: contactId ? undefined : names.last_name || undefined,
      }),
    { onSuccess: onPlaced },
  );

  return (
    <Card>
      <CardHeader
        title="Send the AI agent"
        description="The platform places the call and your configured agent speaks. You are not connected."
      />
      <div className="space-y-4 p-6">
        <ErrorState error={dial.error} />

        {dial.data && (
          <div className="rounded-xl border border-emerald-500/30 bg-emerald-500/5 p-3 text-sm">
            <p className="font-medium text-emerald-700 dark:text-emerald-400">
              Call placed to {formatPhone(dial.data.to_number)}
            </p>
            <p className="mt-0.5 text-muted-foreground">
              It will appear in call history, with a transcript once it ends.
            </p>
          </div>
        )}

        <Field label="Call process" hint="What the agent says and what it must find out.">
          <ProcessSelect value={processId} emptyLabel="Use the default process" onChange={setProcessId} />
        </Field>

        {!contactId && (
        <div className="grid gap-4 sm:grid-cols-2">
          <Field label="First name" hint="Passed to the agent as a variable.">
            <Input
              value={names.first_name}
              onChange={(event) => setNames({ ...names, first_name: event.target.value })}
            />
          </Field>
          <Field label="Last name">
            <Input
              value={names.last_name}
              onChange={(event) => setNames({ ...names, last_name: event.target.value })}
            />
          </Field>
        </div>
        )}

        <Button
          className="w-full"
          isPending={dial.isPending}
          disabled={!destination.trim()}
          onClick={() => dial.mutate().catch(() => {})}
        >
          <Bot className="h-4 w-4" aria-hidden />
          Send the agent to {destination ? formatPhone(destination) : 'this number'}
        </Button>

        <p className="text-xs text-muted-foreground">
          Credit is held when the call is placed and settled on its real duration. A call that
          does not connect is not charged. Numbers on your do-not-call list are refused.
        </p>
      </div>
    </Card>
  );
}

// ============================================================= human call
// The platform's terminal call statuses (CallStatus.is_terminal on the server).
const TERMINAL = new Set(['completed', 'failed', 'cancelled']);

/** How each device is described at the top of the panel. */
const DEVICE_SENTENCE = {
  browser: 'This browser rings',
  phone: 'Your phone rings',
  sip: 'Your desk phone rings',
};

/** What the person sees while the platform works through the two legs. */
function describeProgress(call, device) {
  if (!call) return null;
  if (TERMINAL.has(call.status)) return call.outcome_label || 'The call has ended.';
  if (call.status === 'in_progress') return 'Connected. You are talking to the customer.';
  if (call.provider_call_id) return 'The customer is being rung from your business number…';
  if (device === 'browser') return 'Accept the call in this browser to be connected.';
  return `${DEVICE_SENTENCE[device] || DEVICE_SENTENCE.phone}. Answer and press 1 to be connected.`;
}

function HumanCallPanel({ destination, contactId, callerIds, callerIdsError }) {
  const { user } = useAuth();
  // What *I* talk through. The browser needs nothing set up; a mobile or a
  // desk phone is an alternative handset, offered only once its details are
  // saved. The customer is rung from the business number either way.
  const deviceOptions = [
    { value: 'browser', label: 'This browser (headset)', available: true },
    {
      value: 'phone',
      label: user?.phone_e164 ? `My mobile (${formatPhone(user.phone_e164)})` : 'My mobile — set up in Settings',
      available: Boolean(user?.phone_e164),
    },
    {
      value: 'sip',
      label: user?.sip_uri ? `My desk phone (${user.sip_uri})` : 'My desk phone — set up in Settings',
      available: Boolean(user?.sip_uri),
    },
  ];
  const saved = deviceOptions.find((option) => option.value === user?.device);
  const [device, setDevice] = useState(saved?.available ? saved.value : 'browser');
  const [callerIdNumberId, setCallerIdNumberId] = useState('');
  const [activeCallId, setActiveCallId] = useState(null);
  const [isOnHold, setIsOnHold] = useState(false);
  const [transferOpen, setTransferOpen] = useState(false);
  const [seconds, setSeconds] = useState(0);

  useEffect(() => {
    if (!callerIdNumberId && callerIds.length) setCallerIdNumberId(String(callerIds[0].id));
  }, [callerIds, callerIdNumberId]);

  // The call's state comes from the platform, which learns it from the carrier
  // leg by leg; nothing here is guessed from the browser's point of view.
  const call = useQuery(({ signal }) => callsApi.get(activeCallId, { signal }), {
    deps: [activeCallId],
    enabled: Boolean(activeCallId),
    pollMs: CALL_POLL_MS,
  });
  const current = call.data;
  const ended = Boolean(current && TERMINAL.has(current.status));
  const connected = current?.status === 'in_progress';

  useEffect(() => {
    if (!connected) {
      setSeconds(0);
      return undefined;
    }
    const timer = setInterval(() => setSeconds((value) => value + 1), 1000);
    return () => clearInterval(timer);
  }, [connected]);

  const start = useMutation(
    () =>
      callsApi.human({
        phone: contactId ? undefined : destination.trim(),
        contact_id: contactId || undefined,
        caller_id_number_id: callerIdNumberId ? Number(callerIdNumberId) : undefined,
        device,
      }),
    {
      onSuccess: (placed) => {
        setIsOnHold(false);
        setActiveCallId(placed.id);
      },
    },
  );
  const hold = useMutation((next) => supervisionApi.setHold(activeCallId, next), {
    onSuccess: (_result, next) => setIsOnHold(next),
  });
  const end = useMutation(() => callsApi.cancel(activeCallId), { onSuccess: () => call.refetch() });

  const reset = () => {
    setActiveCallId(null);
    setIsOnHold(false);
  };

  const deviceLabel = labelFor(USER_DEVICE_LABELS, device);
  const deviceReady = deviceOptions.find((option) => option.value === device)?.available ?? false;

  return (
    <Card>
      <CardHeader
        title="Call myself"
        description="You talk to the customer yourself. The customer is rung from one of your business numbers and never sees anything else. Recorded, in history, and supervisors can join."
        actions={
          device === 'browser' ? (
            <BrowserSoftphone active={Boolean(activeCallId) && !ended} />
          ) : (
            <Badge tone={deviceReady ? 'positive' : 'caution'}>{deviceLabel}</Badge>
          )
        }
      />

      <div className="space-y-4 p-6">
        <ErrorState error={start.error || callerIdsError || call.error || end.error} />

        <Field
          label="Talk through"
          hint="Where the call comes to you: this browser needs nothing set up. A mobile or desk phone can be added under Settings."
        >
          <Select
            value={device}
            disabled={Boolean(activeCallId) && !ended}
            onChange={(event) => setDevice(event.target.value)}
            aria-label="Talk through"
          >
            {deviceOptions.map((option) => (
              <option key={option.value} value={option.value} disabled={!option.available}>
                {option.label}
              </option>
            ))}
          </Select>
        </Field>

        {callerIds.length === 0 ? (
          <p className="rounded-xl bg-muted p-3 text-sm text-muted-foreground">
            You have no number to call from. Ask an administrator to assign you a Twilio number
            under Phone numbers.
          </p>
        ) : (
          <Field
            label="The customer will see"
            hint="A purchased business number. Your assigned number first, then shared ones."
          >
            <Select
              value={callerIdNumberId}
              disabled={Boolean(activeCallId) && !ended}
              onChange={(event) => setCallerIdNumberId(event.target.value)}
              aria-label="Call from"
            >
              {callerIds.map((number) => (
                <option key={number.id} value={String(number.id)}>
                  {formatPhone(number.phone_number)}
                  {number.assigned_to_user_id ? ' (yours)' : ' (shared)'}
                </option>
              ))}
            </Select>
          </Field>
        )}

        {!activeCallId || ended ? (
          <>
            {ended && (
              <div className="rounded-xl bg-muted p-3 text-sm">
                <p className="font-medium">{formatPhone(current.to_number)}</p>
                <p className="text-muted-foreground">{describeProgress(current, device)}</p>
              </div>
            )}
            <Button
              className="w-full"
              isPending={start.isPending}
              disabled={!deviceReady || !callerIds.length || (!destination.trim() && !contactId)}
              onClick={() => {
                reset();
                start.mutate().catch(() => {});
              }}
            >
              <Phone className="h-4 w-4" aria-hidden />
              Call {destination ? formatPhone(destination) : ''} from {deviceLabel.toLowerCase()}
            </Button>
          </>
        ) : (
          <div className="space-y-4">
            <div className="rounded-2xl bg-muted p-5 text-center">
              <p className="text-lg font-semibold tabular-nums">
                {formatPhone(current?.to_number || destination)}
              </p>
              <p className="mt-1 text-sm text-muted-foreground" aria-live="polite">
                {connected ? formatDuration(seconds) : describeProgress(current, device) || 'Starting…'}
              </p>
            </div>

            <div className="grid grid-cols-2 gap-2 sm:grid-cols-3">
              <Button
                variant={isOnHold ? 'primary' : 'outline'}
                isPending={hold.isPending}
                // Hold acts on the customer's leg at the carrier, so it exists
                // only once the customer is connected.
                disabled={!connected}
                title={connected ? undefined : 'Hold becomes available once the customer is connected.'}
                onClick={() => hold.mutate(!isOnHold).catch(() => {})}
              >
                {isOnHold ? (
                  <Play className="h-4 w-4" aria-hidden />
                ) : (
                  <Pause className="h-4 w-4" aria-hidden />
                )}
                {isOnHold ? 'Resume' : 'Hold'}
              </Button>

              <Button
                variant="outline"
                disabled={!connected}
                title={connected ? undefined : 'Transfer becomes available once the customer is connected.'}
                onClick={() => setTransferOpen(true)}
              >
                <PhoneForwarded className="h-4 w-4" aria-hidden />
                Transfer
              </Button>

              <Button variant="danger" isPending={end.isPending} onClick={() => end.mutate().catch(() => {})}>
                <PhoneOff className="h-4 w-4" aria-hidden /> End
              </Button>
            </div>

            <ErrorState error={hold.error} />
          </div>
        )}

        <TransferDialog
          open={transferOpen}
          onClose={() => setTransferOpen(false)}
          callId={activeCallId}
          onTransferred={() => call.refetch()}
        />
      </div>
    </Card>
  );
}

// ============================================================= softphone
const DEVICE_STATES = {
  offline: { label: 'Offline', tone: 'neutral' },
  connecting: { label: 'Connecting', tone: 'caution' },
  ready: { label: 'Ready', tone: 'positive' },
  ringing: { label: 'Incoming', tone: 'info' },
  'on-call': { label: 'On a call', tone: 'positive' },
  error: { label: 'Unavailable', tone: 'critical' },
};

/**
 * The browser as a device.
 *
 * It only *answers*: the platform rings it as a leg of a human call, exactly
 * as it would ring a mobile. Nothing is dialled from the browser itself any
 * more — that path had no call record behind it.
 */
function BrowserSoftphone({ active }) {
  const [deviceState, setDeviceState] = useState('offline');
  const [error, setError] = useState(null);
  const [isMuted, setIsMuted] = useState(false);
  const deviceRef = useRef(null);
  const connectionRef = useRef(null);

  const clearConnection = useCallback(() => {
    connectionRef.current = null;
    setIsMuted(false);
    setDeviceState((state) => (state === 'error' ? state : 'ready'));
  }, []);

  useEffect(() => {
    let cancelled = false;
    let device = null;

    (async () => {
      setDeviceState('connecting');
      try {
        const { token } = await telephonyApi.token();
        if (cancelled) return;

        device = new Device(token, { codecPreferences: ['opus', 'pcmu'], enableRingingState: true });
        device.on('registered', () => !cancelled && setDeviceState('ready'));
        device.on('error', (fault) => {
          if (cancelled) return;
          setDeviceState('error');
          // The carrier's own code and sentence, so a bad token or a blocked
          // microphone is named rather than shown as a bare "Unavailable".
          setError({
            message: `The softphone could not start${fault?.code ? ` (Twilio ${fault.code})` : ''}: ${
              fault?.message || 'no reason was given.'
            } An administrator should check the Twilio Voice SDK credentials on the server.`,
          });
        });
        device.on('tokenWillExpire', async () => {
          try {
            const refreshed = await telephonyApi.token();
            device.updateToken(refreshed.token);
          } catch {
            setDeviceState('error');
          }
        });
        // The platform ringing this browser as the agent's leg of a call.
        device.on('incoming', (connection) => {
          if (cancelled) return;
          connectionRef.current = connection;
          setDeviceState('ringing');
          connection.on('accept', () => setDeviceState('on-call'));
          connection.on('disconnect', clearConnection);
          connection.on('cancel', clearConnection);
          connection.on('reject', clearConnection);
        });

        await device.register();
        deviceRef.current = device;
      } catch (fault) {
        if (!cancelled) {
          setDeviceState('error');
          setError(fault);
        }
      }
    })();

    return () => {
      cancelled = true;
      device?.destroy();
      deviceRef.current = null;
    };
  }, [clearConnection]);

  const state = DEVICE_STATES[deviceState];

  return (
    <div className="flex flex-wrap items-center justify-end gap-2">
      {error && <ErrorState error={error} className="basis-full" />}
      {deviceState === 'connecting' && <Spinner label="Starting the softphone" className="py-0" />}
      {deviceState === 'ringing' && (
        <>
          <Button size="sm" onClick={() => connectionRef.current?.accept()}>
            <PhoneIncoming className="h-4 w-4" aria-hidden /> Accept
          </Button>
          <Button size="sm" variant="outline" onClick={() => connectionRef.current?.reject()}>
            Decline
          </Button>
        </>
      )}
      {deviceState === 'on-call' && (
        <Button
          size="sm"
          variant={isMuted ? 'primary' : 'outline'}
          onClick={() => {
            const next = !isMuted;
            connectionRef.current?.mute(next);
            setIsMuted(next);
          }}
        >
          {isMuted ? <MicOff className="h-4 w-4" aria-hidden /> : <Mic className="h-4 w-4" aria-hidden />}
          {isMuted ? 'Unmute' : 'Mute'}
        </Button>
      )}
      <Badge tone={active && deviceState === 'ready' ? 'caution' : state.tone}>{state.label}</Badge>
    </div>
  );
}
