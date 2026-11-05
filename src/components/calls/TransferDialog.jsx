import React, { useState } from 'react';
import { PhoneForwarded } from 'lucide-react';
import {
  auth as authApi,
  campaigns as campaignsApi,
  settings as settingsApi,
  supervision as supervisionApi,
} from '../../api/endpoints';
import { useAuth } from '../../auth/AuthProvider';
import { useMutation, useQuery } from '../../hooks/useApi';
import { formatPhone } from '../../lib/format';
import { Button, Dialog, ErrorState, Field, FieldGroup, Input, Select, Textarea } from '../ui';

/**
 * Handing a live call to a person.
 *
 * Three kinds of place a call can go — a colleague on the softphone, a phone
 * number, or a SIP address on the organisation's own PBX — and two ways to
 * get there: straight through (blind), or after a word with whoever answers
 * (warm: consult, then complete or cancel). The saved hand-off destinations
 * are offered as presets, so the same "Sales team" the AI would hand to is
 * one click for a person too.
 *
 * Colleagues are listed only for supervisors, who can read the team; an
 * agent transfers to a number or a SIP address.
 */

const KINDS = [
  { value: 'sip', label: 'PBX extension or queue (SIP)' },
  { value: 'number', label: 'Phone number' },
  { value: 'user', label: 'Colleague' },
];

export default function TransferDialog({ open, onClose, callId, campaignId, onTransferred }) {
  const { hasRole } = useAuth();
  const canListTeam = hasRole('supervisor');

  const [mode, setMode] = useState('blind');
  const [kind, setKind] = useState('sip');
  const [target, setTarget] = useState('');
  const [notes, setNotes] = useState('');
  const [consulting, setConsulting] = useState(null); // { transfer_id }

  const settings = useQuery(({ signal }) => settingsApi.get({ signal }), { enabled: open });
  const campaign = useQuery(({ signal }) => campaignsApi.get(campaignId, { signal }), {
    deps: [campaignId],
    enabled: open && Boolean(campaignId),
  });
  const team = useQuery(({ signal }) => authApi.listUsers({ signal }), {
    enabled: open && canListTeam,
  });

  // Campaign destinations first — they are the more specific — then the
  // organisation's, without repeating a target that appears in both.
  const presets = dedupe([
    ...(campaign.data?.handoff_settings?.destinations || []),
    ...(settings.data?.handoff_settings?.destinations || []),
  ]);

  const payload = () => ({
    call_id: callId,
    notes: notes.trim() || undefined,
    ...(kind === 'user'
      ? { target_user_id: Number(target) }
      : kind === 'number'
        ? { target_phone: target.trim() }
        : { target_sip_uri: target.trim() }),
  });

  const blind = useMutation(() => supervisionApi.blindTransfer(payload()), {
    onSuccess: () => {
      onTransferred?.();
      reset();
      onClose();
    },
  });
  const warm = useMutation(() => supervisionApi.warmTransfer(payload()), {
    onSuccess: (result) => setConsulting(result),
  });
  const complete = useMutation(
    (bridge) => supervisionApi.completeWarmTransfer(consulting.transfer_id, bridge),
    {
      onSuccess: (_result, bridge) => {
        if (bridge) onTransferred?.();
        reset();
        onClose();
      },
    },
  );

  const reset = () => {
    setMode('blind');
    setKind('sip');
    setTarget('');
    setNotes('');
    setConsulting(null);
  };

  const close = () => {
    if (consulting) return; // finish or cancel the consultation first
    reset();
    onClose();
  };

  const usePreset = (destination) => {
    setKind(destination.target.startsWith('sip:') ? 'sip' : 'number');
    setTarget(destination.target);
    if (destination.warm) setMode('warm');
  };

  const ready = target.trim().length > 0 && (kind !== 'user' || Number(target) > 0);
  const kinds = KINDS.filter((item) => item.value !== 'user' || canListTeam);

  return (
    <Dialog
      open={open}
      onClose={close}
      title="Transfer this call"
      description={
        consulting
          ? 'You are talking to them now. Connect the caller, or come back.'
          : 'Hand the caller to a person. Straight through, or after a word with them first.'
      }
      footer={
        consulting ? (
          <>
            <Button
              variant="outline"
              isPending={complete.isPending}
              onClick={() => complete.mutate(false).catch(() => {})}
            >
              Cancel, take the caller back
            </Button>
            <Button
              isPending={complete.isPending}
              onClick={() => complete.mutate(true).catch(() => {})}
            >
              Connect the caller
            </Button>
          </>
        ) : (
          <>
            <Button variant="outline" onClick={close}>
              Cancel
            </Button>
            <Button
              isPending={blind.isPending || warm.isPending}
              disabled={!ready}
              onClick={() =>
                (mode === 'warm' ? warm.mutate() : blind.mutate()).catch(() => {})
              }
            >
              <PhoneForwarded className="h-4 w-4" aria-hidden />
              {mode === 'warm' ? 'Call them first' : 'Transfer now'}
            </Button>
          </>
        )
      }
    >
      <div className="space-y-4">
        <ErrorState error={blind.error || warm.error || complete.error} />

        {!consulting && (
          <>
            {presets.length > 0 && (
              <FieldGroup label="Saved destinations">
                <div className="flex flex-wrap gap-2">
                  {presets.map((destination) => (
                    <Button
                      key={destination.target}
                      type="button"
                      size="sm"
                      variant={target === destination.target ? 'primary' : 'outline'}
                      onClick={() => usePreset(destination)}
                      title={destination.target}
                    >
                      {destination.label}
                    </Button>
                  ))}
                </div>
              </FieldGroup>
            )}

            <div className="grid gap-4 sm:grid-cols-2">
              <Field label="Send the call to">
                <Select
                  value={kind}
                  onChange={(event) => {
                    setKind(event.target.value);
                    setTarget('');
                  }}
                  aria-label="Destination kind"
                >
                  {kinds.map((item) => (
                    <option key={item.value} value={item.value}>
                      {item.label}
                    </option>
                  ))}
                </Select>
              </Field>
              <Field label="How">
                <Select value={mode} onChange={(event) => setMode(event.target.value)} aria-label="Transfer mode">
                  <option value="blind">Straight through</option>
                  <option value="warm">Talk to them first</option>
                </Select>
              </Field>
            </div>

            {kind === 'user' ? (
              <Field label="Colleague">
                <Select value={target} onChange={(event) => setTarget(event.target.value)} aria-label="Colleague">
                  <option value="">Choose a colleague</option>
                  {(team.data || []).map((user) => (
                    <option key={user.id} value={String(user.id)}>
                      {user.full_name || user.email}
                    </option>
                  ))}
                </Select>
              </Field>
            ) : (
              <Field
                label={kind === 'sip' ? 'SIP address' : 'Phone number'}
                hint={kind === 'sip' ? 'sip:2001@pbx.example.com' : 'International format: +61 491 570 156'}
              >
                <Input
                  value={target}
                  onChange={(event) => setTarget(event.target.value)}
                  placeholder={kind === 'sip' ? 'sip:sales@pbx.example.com' : '+61…'}
                  aria-label={kind === 'sip' ? 'SIP address' : 'Phone number'}
                />
              </Field>
            )}

            <Field label="Note for the record" hint="Optional. Kept with the transfer.">
              <Textarea value={notes} onChange={(event) => setNotes(event.target.value)} />
            </Field>
          </>
        )}

        {consulting && (
          <p className="rounded-xl bg-muted p-3 text-sm">
            The caller is on hold and you are connected to{' '}
            <span className="font-medium">
              {kind === 'number' ? formatPhone(target) : target}
            </span>
            .
          </p>
        )}
      </div>
    </Dialog>
  );
}

function dedupe(destinations) {
  const seen = new Set();
  return destinations.filter((item) => {
    if (!item?.target || seen.has(item.target)) return false;
    seen.add(item.target);
    return true;
  });
}
