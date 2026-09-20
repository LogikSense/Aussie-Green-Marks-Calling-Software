import React, { useCallback, useEffect, useRef, useState } from 'react';
import { Device } from '@twilio/voice-sdk';
import {
  PhoneForwarded,
  Delete,
  Mic,
  MicOff,
  Pause,
  Phone,
  PhoneOff,
  Play,
  Bot,
} from 'lucide-react';
import {
  calls as callsApi,
  supervision as supervisionApi,
  telephony as telephonyApi,
} from '../api/endpoints';
import { useMutation, useQuery } from '../hooks/useApi';
import TransferDialog from '../components/calls/TransferDialog';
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
import { formatDuration, formatPhone } from '../lib/format';
import { cn } from '../lib/utils';

/**
 * The dialer.
 *
 * Two ways to place a call, and the difference is made explicit rather than
 * hidden behind a dropdown label:
 *
 *   - **Talk yourself** — a WebRTC call through the browser softphone.
 *   - **Send the AI agent** — the platform places the call and the agent speaks.
 *
 * What is gone from the previous softphone: the "VAPI Live Coach" panel, which
 * displayed a fixed sentiment of 0.88 and a fixed suggestion about solar tier
 * pricing on every call, including wrong numbers and dead air. Nothing here
 * invents a signal. Hold is now a carrier operation rather than a button that
 * only changed the colour of an icon.
 */

const DIAL_KEYS = ['1', '2', '3', '4', '5', '6', '7', '8', '9', '*', '0', '#'];

export default function DialerPage() {
  const [mode, setMode] = useState('agent');
  const [destination, setDestination] = useState('');

  const callerIds = useQuery(({ signal }) => telephonyApi.callerIds({ signal }));

  return (
    <>
      <PageHeader
        title="Dialer"
        description="Place a single call — yourself, or with your AI agent."
      />

      <div className="grid gap-4 lg:grid-cols-[minmax(0,380px)_1fr]">
        <Card className="p-5">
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
              <Phone className="h-4 w-4" aria-hidden /> Talk myself
            </Button>
          </div>

          <Keypad value={destination} onChange={setDestination} />
        </Card>

        {mode === 'agent' ? (
          <AgentCallPanel destination={destination} onPlaced={() => setDestination('')} />
        ) : (
          <SoftphonePanel
            destination={destination}
            callerIds={callerIds.data || []}
            callerIdsError={callerIds.error}
          />
        )}
      </div>
    </>
  );
}

function Keypad({ value, onChange }) {
  return (
    <div className="space-y-4">
      <Field label="Number to call" hint="International format is safest: +61 406 511 984">
        <Input
          value={value}
          onChange={(event) => onChange(event.target.value)}
          placeholder="+61 406 511 984"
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
function AgentCallPanel({ destination, onPlaced }) {
  const [names, setNames] = useState({ first_name: '', last_name: '' });

  const dial = useMutation(
    () =>
      callsApi.dial({
        phone: destination,
        first_name: names.first_name || undefined,
        last_name: names.last_name || undefined,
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

// ============================================================= softphone
const DEVICE_STATES = {
  offline: { label: 'Offline', tone: 'neutral' },
  connecting: { label: 'Connecting', tone: 'caution' },
  ready: { label: 'Ready', tone: 'positive' },
  error: { label: 'Unavailable', tone: 'critical' },
};

function SoftphonePanel({ destination, callerIds, callerIdsError }) {
  const [deviceState, setDeviceState] = useState('offline');
  const [tokenError, setTokenError] = useState(null);
  const [callState, setCallState] = useState('idle');
  const [callerId, setCallerId] = useState('');
  const [isMuted, setIsMuted] = useState(false);
  const [isOnHold, setIsOnHold] = useState(false);
  const [seconds, setSeconds] = useState(0);
  const [activeCallId, setActiveCallId] = useState(null);
  const [transferOpen, setTransferOpen] = useState(false);

  const deviceRef = useRef(null);
  const connectionRef = useRef(null);

  useEffect(() => {
    if (!callerId && callerIds.length) setCallerId(callerIds[0].phone_number);
  }, [callerIds, callerId]);

  // One device for the lifetime of this panel. The previous implementation
  // re-created it whenever the user object or a callback identity changed, and
  // its cleanup closed over a stale device — so devices leaked and re-registered.
  useEffect(() => {
    let cancelled = false;
    let device = null;

    (async () => {
      setDeviceState('connecting');
      try {
        const { token } = await telephonyApi.token();
        if (cancelled) return;

        device = new Device(token, {
          codecPreferences: ['opus', 'pcmu'],
          enableRingingState: true,
        });

        device.on('registered', () => !cancelled && setDeviceState('ready'));
        device.on('error', (error) => {
          if (cancelled) return;
          setDeviceState('error');
          setTokenError({ message: error?.message || 'The softphone reported an error.' });
        });
        device.on('tokenWillExpire', async () => {
          // Refresh before it lapses, or an in-progress call drops.
          try {
            const refreshed = await telephonyApi.token();
            device.updateToken(refreshed.token);
          } catch {
            setDeviceState('error');
          }
        });

        await device.register();
        deviceRef.current = device;
      } catch (error) {
        if (!cancelled) {
          setDeviceState('error');
          setTokenError(error);
        }
      }
    })();

    return () => {
      cancelled = true;
      device?.destroy();
      deviceRef.current = null;
    };
  }, []);

  useEffect(() => {
    if (callState !== 'active') {
      setSeconds(0);
      return undefined;
    }
    const timer = setInterval(() => setSeconds((value) => value + 1), 1000);
    return () => clearInterval(timer);
  }, [callState]);

  const endCall = useCallback(() => {
    connectionRef.current?.disconnect();
    connectionRef.current = null;
    setCallState('idle');
    setIsMuted(false);
    setIsOnHold(false);
    setActiveCallId(null);
  }, []);

  const startCall = useCallback(async () => {
    if (!deviceRef.current || !destination.trim() || !callerId) return;
    setCallState('connecting');
    try {
      const connection = await deviceRef.current.connect({
        params: { To: destination.trim(), CallerId: callerId },
      });
      connectionRef.current = connection;

      connection.on('accept', () => setCallState('active'));
      connection.on('disconnect', endCall);
      connection.on('cancel', endCall);
      connection.on('error', (error) => {
        setTokenError({ message: error?.message || 'The call failed.' });
        endCall();
      });
    } catch (error) {
      setTokenError(error);
      setCallState('idle');
    }
  }, [destination, callerId, endCall]);

  // Hold is a carrier operation on the conference participant, so the person
  // on the other end actually hears hold music.
  const hold = useMutation((next) => supervisionApi.setHold(activeCallId, next), {
    onSuccess: (_result, next) => setIsOnHold(next),
  });

  const state = DEVICE_STATES[deviceState];

  return (
    <Card>
      <CardHeader
        title="Talk yourself"
        description="A call through your browser. You speak to the person directly."
        actions={<Badge tone={state.tone}>{state.label}</Badge>}
      />

      <div className="space-y-4 p-6">
        <ErrorState error={tokenError || callerIdsError} />

        {deviceState === 'connecting' && <Spinner label="Starting the softphone" />}

        {callerIds.length === 0 ? (
          <p className="rounded-xl bg-muted p-3 text-sm text-muted-foreground">
            You have no caller ID. Ask an administrator to assign you a number under Phone
            numbers before making calls.
          </p>
        ) : (
          <Field label="Call from">
            <Select
              value={callerId}
              disabled={callState !== 'idle'}
              onChange={(event) => setCallerId(event.target.value)}
            >
              {callerIds.map((number) => (
                <option key={number.id} value={number.phone_number}>
                  {formatPhone(number.phone_number)}
                  {number.assigned_to_user_id ? ' (yours)' : ' (shared)'}
                </option>
              ))}
            </Select>
          </Field>
        )}

        {callState === 'idle' ? (
          <Button
            className="w-full"
            disabled={deviceState !== 'ready' || !destination.trim() || !callerId}
            onClick={startCall}
          >
            <Phone className="h-4 w-4" aria-hidden />
            Call {destination ? formatPhone(destination) : ''}
          </Button>
        ) : (
          <div className="space-y-4">
            <div className="rounded-2xl bg-muted p-5 text-center">
              <p className="text-lg font-semibold tabular-nums">{formatPhone(destination)}</p>
              <p className="mt-1 text-sm text-muted-foreground">
                {callState === 'connecting' ? 'Connecting…' : formatDuration(seconds)}
              </p>
            </div>

            <div className="grid grid-cols-2 gap-2 sm:grid-cols-4">
              <Button
                variant={isMuted ? 'primary' : 'outline'}
                onClick={() => {
                  const next = !isMuted;
                  connectionRef.current?.mute(next);
                  setIsMuted(next);
                }}
              >
                {isMuted ? (
                  <MicOff className="h-4 w-4" aria-hidden />
                ) : (
                  <Mic className="h-4 w-4" aria-hidden />
                )}
                {isMuted ? 'Unmute' : 'Mute'}
              </Button>

              <Button
                variant={isOnHold ? 'primary' : 'outline'}
                isPending={hold.isPending}
                // Only offered once the call is known to the platform; a hold
                // needs a carrier-side call to act on.
                disabled={!activeCallId}
                title={
                  activeCallId
                    ? undefined
                    : 'Hold becomes available once the call is connected.'
                }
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
                // Like hold, a transfer acts on the carrier-side call.
                disabled={!activeCallId}
                title={activeCallId ? undefined : 'Transfer becomes available once the call is connected.'}
                onClick={() => setTransferOpen(true)}
              >
                <PhoneForwarded className="h-4 w-4" aria-hidden />
                Transfer
              </Button>

              <Button variant="danger" onClick={endCall}>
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
          // The agent's leg is dropped by the carrier when the transfer
          // completes; the disconnect handler already ends the local call.
          onTransferred={() => {}}
        />
      </div>
    </Card>
  );
}
