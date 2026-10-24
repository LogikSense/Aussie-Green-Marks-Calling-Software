import { parsePhoneNumberFromString } from 'libphonenumber-js/min';

/**
 * Display formatting.
 *
 * One implementation per concept. The distinction that runs through all of it:
 * a missing value renders as an em dash, never as zero. The previous dashboard
 * showed an unmeasured answer rate as "0%", which reads as a catastrophic
 * number rather than as no data.
 */

const EM_DASH = '—';

export function formatNumber(value) {
  if (value === null || value === undefined) return EM_DASH;
  return Number(value).toLocaleString();
}

export function formatPercent(fraction, { decimals = 0 } = {}) {
  if (fraction === null || fraction === undefined) return EM_DASH;
  return `${(Number(fraction) * 100).toFixed(decimals)}%`;
}

export function formatCurrency(amount, currency = 'AUD') {
  if (amount === null || amount === undefined) return EM_DASH;
  return new Intl.NumberFormat(undefined, {
    style: 'currency',
    currency,
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  }).format(Number(amount));
}

/** Seconds as m:ss, or h:mm:ss once it passes an hour. */
export function formatDuration(seconds) {
  if (seconds === null || seconds === undefined) return EM_DASH;
  const total = Math.max(0, Math.round(Number(seconds)));
  const hours = Math.floor(total / 3600);
  const minutes = Math.floor((total % 3600) / 60);
  const secs = total % 60;

  if (hours > 0) {
    return `${hours}:${String(minutes).padStart(2, '0')}:${String(secs).padStart(2, '0')}`;
  }
  return `${minutes}:${String(secs).padStart(2, '0')}`;
}

/** Talk time in the largest sensible unit, for summary figures. */
export function formatTalkTime(seconds) {
  if (seconds === null || seconds === undefined) return EM_DASH;
  const total = Number(seconds);
  if (total < 60) return `${Math.round(total)}s`;
  if (total < 3600) return `${Math.round(total / 60)}m`;
  return `${(total / 3600).toFixed(1)}h`;
}

export function formatDateTime(value) {
  if (!value) return EM_DASH;
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return EM_DASH;
  return date.toLocaleString(undefined, {
    day: 'numeric',
    month: 'short',
    year: 'numeric',
    hour: '2-digit',
    minute: '2-digit',
  });
}

export function formatDate(value) {
  if (!value) return EM_DASH;
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return EM_DASH;
  return date.toLocaleDateString(undefined, {
    day: 'numeric',
    month: 'short',
    year: 'numeric',
  });
}

export function formatRelative(value) {
  if (!value) return EM_DASH;
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return EM_DASH;

  const seconds = Math.round((date.getTime() - Date.now()) / 1000);
  const formatter = new Intl.RelativeTimeFormat(undefined, { numeric: 'auto' });
  const units = [
    ['year', 31_536_000],
    ['month', 2_592_000],
    ['day', 86_400],
    ['hour', 3_600],
    ['minute', 60],
  ];

  for (const [unit, unitSeconds] of units) {
    if (Math.abs(seconds) >= unitSeconds) {
      return formatter.format(Math.round(seconds / unitSeconds), unit);
    }
  }
  return formatter.format(seconds, 'second');
}

/**
 * A phone number, formatted the way its own country writes it.
 *
 * Uses the real numbering plan rather than a pattern. A regex cannot do this:
 * country calling codes are one to three digits and which one applies depends
 * on the number, so a greedy match reads +61406511984 as country code 614 and
 * renders "+614 065 119 84" — a number that does not exist.
 *
 * An unparseable value is returned unchanged rather than mangled, so a bad
 * import is visible as the raw string the source supplied.
 */
export function formatPhone(e164) {
  if (!e164) return EM_DASH;
  const parsed = parsePhoneNumberFromString(String(e164));
  return parsed ? parsed.formatInternational() : String(e164);
}

export function initials(name, fallback = '?') {
  const parts = String(name || '').trim().split(/\s+/).filter(Boolean);
  if (!parts.length) return fallback;
  return parts
    .slice(0, 2)
    .map((part) => part[0].toUpperCase())
    .join('');
}

// --------------------------------------------------------------- vocabulary
/**
 * Call outcomes in the product's own words.
 *
 * `connected` is deliberately distinct from `answered_human`: the platform
 * reports the second only when the provider evidenced a conversation.
 */
export const OUTCOME_LABELS = {
  answered_human: 'Spoke with a person',
  connected: 'Connected',
  voicemail: 'Reached voicemail',
  no_answer: 'No answer',
  busy: 'Line busy',
  rejected: 'Call rejected',
  invalid_number: 'Number not valid',
  carrier_blocked: 'Blocked by a carrier',
  provider_error: 'Provider error',
  cancelled: 'Cancelled',
  unknown: 'Outcome not reported',
};

export const OUTCOME_TONES = {
  answered_human: 'positive',
  connected: 'positive',
  voicemail: 'info',
  no_answer: 'neutral',
  busy: 'neutral',
  rejected: 'caution',
  invalid_number: 'caution',
  carrier_blocked: 'critical',
  provider_error: 'critical',
  cancelled: 'neutral',
  unknown: 'neutral',
};

export const CALL_STATUS_LABELS = {
  queued: 'Queued',
  ringing: 'Ringing',
  in_progress: 'In progress',
  completed: 'Completed',
  failed: 'Failed',
  cancelled: 'Cancelled',
};

export const LEAD_STATUS_LABELS = {
  pending: 'Waiting',
  queued: 'Queued',
  dialing: 'Calling now',
  completed: 'Done',
  failed: 'Failed',
  suppressed: 'On do-not-call list',
  exhausted: 'No answer after all attempts',
  cancelled: 'Cancelled',
};

export const LEAD_STATUS_TONES = {
  pending: 'neutral',
  queued: 'info',
  dialing: 'info',
  completed: 'positive',
  failed: 'critical',
  suppressed: 'caution',
  exhausted: 'caution',
  cancelled: 'neutral',
};

export const CAMPAIGN_STATUS_LABELS = {
  draft: 'Draft',
  running: 'Running',
  paused: 'Paused',
  completed: 'Completed',
  archived: 'Archived',
};

export const CAMPAIGN_STATUS_TONES = {
  draft: 'neutral',
  running: 'positive',
  paused: 'caution',
  completed: 'info',
  archived: 'neutral',
};

export const HEALTH_LABELS = {
  healthy: 'Healthy',
  warning: 'Watch',
  high_risk: 'At risk',
  flagged: 'Flagged',
  retired: 'Retired',
  unknown: 'Not yet scored',
};

export const HEALTH_TONES = {
  healthy: 'positive',
  warning: 'caution',
  high_risk: 'caution',
  flagged: 'critical',
  retired: 'neutral',
  unknown: 'neutral',
};

export const ATTESTATION_LABELS = {
  A: 'A — full attestation',
  B: 'B — partial attestation',
  C: 'C — gateway attestation',
  unknown: 'Not confirmed with the carrier',
};

export const ROLE_LABELS = {
  agent: 'Agent',
  supervisor: 'Supervisor',
  admin: 'Administrator',
};

export const CHANNEL_LABELS = {
  whatsapp: 'WhatsApp',
  messenger: 'Messenger',
  instagram: 'Instagram',
  sms: 'SMS',
  email: 'Email',
  web: 'Web chat',
  other: 'Other channel',
};

/** Carrier number categories, named for people rather than for the carrier.
 *  Which of these a carrier actually sells comes from its capabilities
 *  endpoint — this only supplies the wording. */
export const NUMBER_TYPE_LABELS = {
  geographic: 'Geographic (landline)',
  mobile: 'Mobile',
  tollfree: 'Toll free (1800)',
  'special-rate': 'Special rate (1300)',
};

export const AUTOMATION_ACTION_LABELS = {
  add_to_campaign: 'Add the contact to a campaign',
  set_contact_status: "Set the contact's status",
  add_to_do_not_call: 'Add the contact to the do-not-call list',
  send_webhook: 'Send this event to the webhook',
};

export const CONDITION_OPERATOR_LABELS = {
  eq: 'is',
  neq: 'is not',
  in: 'is one of',
  not_in: 'is not one of',
  gt: 'is more than',
  gte: 'is at least',
  lt: 'is less than',
  lte: 'is at most',
  contains: 'contains',
  exists: 'is present',
  not_exists: 'is absent',
};

export const RUN_OUTCOME_LABELS = { skipped: 'Conditions not met', applied: 'Applied', failed: 'Failed' };
export const RUN_OUTCOME_TONES = { skipped: 'neutral', applied: 'positive', failed: 'critical' };

export const DELIVERY_STATUS_LABELS = {
  pending: 'Waiting to send',
  delivered: 'Delivered',
  failed: 'Failed',
};

export const DELIVERY_STATUS_TONES = {
  pending: 'caution',
  delivered: 'positive',
  failed: 'critical',
};

export const CALL_DIRECTION_LABELS = {
  outbound: 'Outbound',
  inbound: 'Inbound',
};

export const INBOUND_POLICY_LABELS = {
  ai: 'AI agent answers',
  person: 'Rings the assigned person on their device',
  none: 'Not in service',
};

/** Who spoke for the organisation on a call. */
export const CALL_KIND_LABELS = {
  ai: 'AI',
  human: 'Human',
};

/** How the platform reaches a person for a call they make or take themselves. */
export const USER_DEVICE_LABELS = {
  browser: 'This browser',
  phone: 'My phone',
  sip: 'My desk phone',
};

/** Vendors are proper nouns; the API sends their slugs. */
export const PROVIDER_LABELS = {
  vapi: 'Vapi',
  signalwire: 'SignalWire',
  twilio: 'Twilio',
  telnyx: 'Telnyx',
  crazytel: 'Crazytel',
};

export function labelFor(map, value, fallback = EM_DASH) {
  if (!value) return fallback;
  return map[value] || String(value).replace(/_/g, ' ');
}

/** Kinds of answer a call process captures. */
export const CAPTURE_FIELD_TYPE_LABELS = {
  text: 'Text',
  number: 'Number',
  yes_no: 'Yes / no',
  date: 'Date',
  choice: 'One of a list',
};

/** Where a process's Vapi assistant stands. */
export const VAPI_SYNC_LABELS = {
  synced: 'In Vapi',
  not_synced: 'Not in Vapi',
  error: 'Vapi sync failed',
  changed_in_vapi: 'Changed in Vapi',
};

export const VAPI_SYNC_TONES = {
  synced: 'positive',
  not_synced: 'neutral',
  error: 'critical',
  changed_in_vapi: 'caution',
};
