import React, { useEffect, useState } from 'react';
import { AlertTriangle, Check, KeyRound, Plus, ShieldBan, Trash2, UserPlus } from 'lucide-react';
import {
  apiKeys as apiKeysApi,
  auth as authApi,
  settings as settingsApi,
  suppressions as suppressionsApi,
  telephony as telephonyApi,
} from '../api/endpoints';
import { useMutation, usePagination, useQuery } from '../hooks/useApi';
import { useAuth } from '../auth/AuthProvider';
import CarrierRegistration from '../components/carrier/CarrierRegistration';
import VoicePicker from '../components/voice/VoicePicker';
import HandoffEditor, { handoffComplete, handoffPayload } from '../components/handoff/HandoffEditor';
import ProcessSelect from '../components/processes/ProcessSelect';
import { strictestEngine } from '../lib/engines';
import { WebhookDeliveries, WebhookEventPicker } from '../components/settings/WebhooksPanel';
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
  Textarea,
  Toggle,
} from '../components/ui';
import {
  ROLE_LABELS,
  USER_DEVICE_LABELS,
  formatDateTime,
  formatNumber,
  formatPhone,
  labelFor,
} from '../lib/format';
import { isModuleEnabled } from '../lib/productSurface';

/**
 * Organisation settings.
 *
 * Credentials are write-only. A stored key is shown only as a masked tail, so
 * an operator can confirm *which* key is saved without it being readable; the
 * previous screen loaded every API key in clear text on page load.
 *
 * Leaving a credential field untouched leaves it unchanged — which is what
 * makes it safe to open this page, edit something else and save.
 */

export default function SettingsPage() {
  const { hasRole } = useAuth();
  const query = useQuery(({ signal }) => settingsApi.get({ signal }));

  const [form, setForm] = useState(null);
  const [saved, setSaved] = useState(false);

  useEffect(() => {
    if (query.data && !form) {
      setForm({
        voice_ai_provider: query.data.voice_ai_provider || '',
        ai_agent_prompt: query.data.ai_agent_prompt || '',
        vapi_assistant_id: query.data.vapi_assistant_id || '',
        vapi_phone_number_id: query.data.vapi_phone_number_id || '',
        crm_endpoint: query.data.crm_endpoint || '',
        webhook_url: query.data.webhook_url || '',
        chatwoot_url: query.data.chatwoot_url || '',
        chatwoot_account_id: query.data.chatwoot_account_id || '',
        auto_rotation_enabled: query.data.auto_rotation_enabled,
        min_health_threshold: query.data.min_health_threshold,
        voice_settings: query.data.voice_settings || null,
        handoff_settings: query.data.handoff_settings || null,
        webhook_events: query.data.webhook_events ?? null,
        low_balance_threshold: query.data.low_balance_threshold ?? '0',
        default_process_id: query.data.default_process_id ?? null,
      });
    }
  }, [query.data, form]);

  // Only fields the user actually edited are sent, so an untouched credential
  // is never overwritten with its own mask.
  const [secrets, setSecrets] = useState({});

  const engines = useQuery(({ signal }) => settingsApi.engines({ signal }));
  const strictest = strictestEngine(engines.data, query.data?.available_voice_providers);

  const save = useMutation(
    () => settingsApi.update({ ...form, ...secrets, handoff_settings: handoffPayload(form.handoff_settings) }),
    {
      onSuccess: () => {
        setSecrets({});
        setSaved(true);
        query.refetch();
        setTimeout(() => setSaved(false), 3000);
      },
    },
  );

  if (query.isInitialLoad || !form) return <Spinner label="Loading settings" />;
  if (query.error) return <ErrorState error={query.error} onRetry={query.refetch} />;

  const data = query.data;
  const canEdit = hasRole('admin');

  return (
    <>
      <PageHeader
        title="Settings"
        description="Integrations and calling policy for your organisation."
        actions={
          canEdit && (
            <Button isPending={save.isPending} onClick={() => save.mutate().catch(() => {})}>
              {saved ? <Check className="h-4 w-4" aria-hidden /> : null}
              {saved ? 'Saved' : 'Save changes'}
            </Button>
          )
        }
      />

      <ErrorState error={save.error} />

      {!canEdit && (
        <Card className="p-4 text-sm text-muted-foreground">
          Only an administrator can change these settings.
        </Card>
      )}

      {!data.webhooks_reachable && (
        <Card className="flex items-start gap-3 border-amber-500/30 bg-amber-500/5 p-4">
          <AlertTriangle
            className="mt-0.5 h-4 w-4 shrink-0 text-amber-600 dark:text-amber-400"
            aria-hidden
          />
          <div className="text-sm">
            <p className="font-medium">Provider callbacks cannot reach this server</p>
            <p className="mt-1 text-muted-foreground">
              Call outcomes, transcripts and recordings will not arrive on their own, and
              inbound calls will not be answered. An administrator needs to set the
              server&rsquo;s public HTTPS address. Until then, use &ldquo;Refresh from
              provider&rdquo; on a call to pull its result.
            </p>
          </div>
        </Card>
      )}

      {isModuleEnabled('human_calling') && <MyDeviceCard />}

      <Card>
        <CardHeader
          title="Voice agent"
          description="Which provider runs your calls, and what the agent says."
        />
        <div className="space-y-4 p-6">
          <Field label="Voice provider">
            <Select
              disabled={!canEdit}
              value={form.voice_ai_provider}
              onChange={(event) => setForm({ ...form, voice_ai_provider: event.target.value })}
            >
              <option value="">Choose a provider</option>
              {data.available_voice_providers.map((provider) => (
                <option key={provider} value={provider}>
                  {provider}
                </option>
              ))}
              {/* Listed even when unconfigured, so selecting it and pasting a
                  key in the same save works. */}
              {!data.available_voice_providers.includes('vapi') && (
                <option value="vapi">vapi (needs an API key below)</option>
              )}
            </Select>
          </Field>

          <Field
            label="Default call process"
            hint="Used by single AI calls, inbound numbers and campaigns that do not choose their own. Create and edit processes under Call processes."
          >
            <ProcessSelect
              value={form.default_process_id}
              disabled={!canEdit}
              emptyLabel="None"
              ariaLabel="Default call process"
              onChange={(default_process_id) => setForm({ ...form, default_process_id })}
            />
          </Field>

          {/* Instructions entered before call processes existed. Kept working
              for an organisation that has not moved to processes yet. */}
          {!form.default_process_id && form.ai_agent_prompt && (
            <Field
              label="Agent instructions (before call processes)"
              hint="Used only while no default call process is chosen. Move them into a call process to manage everything in one place."
            >
              <Textarea
                disabled={!canEdit}
                value={form.ai_agent_prompt}
                onChange={(event) => setForm({ ...form, ai_agent_prompt: event.target.value })}
              />
            </Field>
          )}

          <SecretField
            label="Vapi API key"
            masked={data.vapi_api_key_masked}
            disabled={!canEdit}
            value={secrets.vapi_api_key}
            onChange={(value) => setSecrets({ ...secrets, vapi_api_key: value })}
          />

          <div className="grid gap-4 sm:grid-cols-2">
            {!form.default_process_id && form.vapi_assistant_id && (
              <Field label="Vapi assistant ID (before call processes)" hint="Used only while no default call process is chosen.">
                <Input
                  disabled={!canEdit}
                  value={form.vapi_assistant_id}
                  onChange={(event) => setForm({ ...form, vapi_assistant_id: event.target.value })}
                />
              </Field>
            )}
            <Field label="Vapi phone number ID">
              <Input
                disabled={!canEdit}
                value={form.vapi_phone_number_id}
                onChange={(event) =>
                  setForm({ ...form, vapi_phone_number_id: event.target.value })
                }
              />
            </Field>
          </div>

          {canEdit && (
            <TestConnectionButton
              label="Test Vapi"
              action={() => settingsApi.testVapi(secrets.vapi_api_key)}
            />
          )}
        </div>
      </Card>

      <Card>
        <CardHeader
          title="Carrier"
          description="Where your Australian phone numbers come from."
        />
        <div className="space-y-4 p-6">
          <SecretField
            label="Crazytel API key"
            masked={data.crazytel_api_key_masked}
            disabled={!canEdit}
            value={secrets.crazytel_api_key}
            onChange={(value) => setSecrets({ ...secrets, crazytel_api_key: value })}
          />
          <p className="text-xs text-muted-foreground">
            Your own Crazytel account, so number and call charges stay with you.
            Australian landline and mobile numbers, dialled through a SIP trunk
            this platform sets up for you the first time you buy one.
          </p>

          {data.crazytel_api_key_masked ? (
            <CarrierRegistration provider="crazytel" disabled={!canEdit} />
          ) : (
            <p className="text-sm text-muted-foreground">
              Add a Crazytel API key above to register a service address and buy
              Australian numbers.
            </p>
          )}
        </div>
      </Card>

      <Card>
        <CardHeader
          title="Voice"
          description="How your agents sound, unless a campaign chooses otherwise."
        />
        <div className="space-y-4 p-6">
          <SecretField
            label="ElevenLabs API key"
            masked={data.elevenlabs_api_key_masked}
            disabled={!canEdit}
            value={secrets.elevenlabs_api_key}
            onChange={(value) => setSecrets({ ...secrets, elevenlabs_api_key: value })}
          />
          <p className="text-xs text-muted-foreground">
            Optional. Stock voices are available without one. Add your own key to
            use voices you cloned or designed &mdash; and connect the same key to
            Vapi, which is what actually speaks them.
          </p>

          {data.voice_catalogue_available ? (
            <Field
              label="Default voice"
              hint="Used by every campaign that does not pick its own."
            >
              <VoicePicker
                provider={form.voice_ai_provider || data.available_voice_providers[0] || ''}
                value={form.voice_settings}
                disabled={!canEdit}
                onChange={(voice) => setForm({ ...form, voice_settings: voice })}
              />
            </Field>
          ) : (
            <p className="text-sm text-muted-foreground">
              No voice catalogue is available yet. Add an ElevenLabs key above, or
              ask an administrator to configure a platform key, to choose a voice.
            </p>
          )}
        </div>
      </Card>

      <Card>
        <CardHeader
          title="Hand off to a person"
          description="Where your agents may transfer a call, unless a campaign chooses otherwise."
        />
        <div className="space-y-4 p-6">
          <HandoffEditor
            provider={strictest?.provider || form.voice_ai_provider}
            supportsWarm={strictest ? strictest.supports_warm_handoff : true}
            value={form.handoff_settings}
            disabled={!canEdit}
            onChange={(handoff) => setForm({ ...form, handoff_settings: handoff })}
          />
          {form.handoff_settings && !handoffComplete(form.handoff_settings) && (
            <p className="text-xs text-muted-foreground">
              Each destination needs a name, an address and a description of when to use it.
            </p>
          )}
        </div>
      </Card>

      <Card>
        <CardHeader
          title="Caller-ID reputation"
          description="How aggressively numbers are retired when their measured performance drops."
        />
        <div className="space-y-4 p-6">
          <Toggle
            disabled={!canEdit}
            checked={form.auto_rotation_enabled}
            onChange={(value) => setForm({ ...form, auto_rotation_enabled: value })}
            label="Replace numbers automatically"
            description="Only acts on numbers with enough recorded calls to be scored. A number with no evidence against it is never replaced."
          />
          <Field
            label="Replace below a health score of"
            hint="0–100. A number is also replaced if a carrier blocks it or complaints accumulate, whatever its score."
          >
            <Input
              type="number"
              min={0}
              max={100}
              disabled={!canEdit || !form.auto_rotation_enabled}
              value={form.min_health_threshold}
              onChange={(event) =>
                setForm({ ...form, min_health_threshold: Number(event.target.value) })
              }
            />
          </Field>
        </div>
      </Card>

      {isModuleEnabled('inbox') && <Card>
        <CardHeader
          title="Shared inbox"
          description="Connect your Chatwoot account to handle messages alongside calls."
        />
        <div className="space-y-4 p-6">
          <Field label="Chatwoot URL" hint="Must be https. Your own instance, or https://app.chatwoot.com">
            <Input
              disabled={!canEdit}
              value={form.chatwoot_url}
              placeholder="https://app.chatwoot.com"
              onChange={(event) => setForm({ ...form, chatwoot_url: event.target.value })}
            />
          </Field>
          <Field label="Account ID">
            <Input
              disabled={!canEdit}
              value={form.chatwoot_account_id}
              onChange={(event) => setForm({ ...form, chatwoot_account_id: event.target.value })}
            />
          </Field>
          <SecretField
            label="Access token"
            masked={data.chatwoot_access_token_masked}
            disabled={!canEdit}
            value={secrets.chatwoot_access_token}
            onChange={(value) => setSecrets({ ...secrets, chatwoot_access_token: value })}
          />
          {canEdit && (
            <TestConnectionButton label="Test Chatwoot" action={settingsApi.testChatwoot} />
          )}

          <div className="border-t border-border pt-4">
            <p className="text-sm font-medium">New contacts from Chatwoot</p>
            <p className="mt-1 text-xs text-muted-foreground">
              Chatwoot tells this platform when a contact is created or changed, so someone
              who messages you on WhatsApp or Messenger appears here as a contact. In Chatwoot
              go to Settings &rsaquo; Integrations &rsaquo; Webhooks, add the address below,
              tick <span className="font-medium">contact_created</span> and{' '}
              <span className="font-medium">contact_updated</span>, and paste the secret
              Chatwoot shows into the field underneath.
            </p>
          </div>
          <Field
            label="Webhook address"
            hint={
              data.chatwoot_webhook_url
                ? 'Register this address in Chatwoot.'
                : 'Available once an administrator sets the server\u2019s public HTTPS address.'
            }
          >
            <Input value={data.chatwoot_webhook_url || ''} readOnly className="font-mono" />
          </Field>
          <SecretField
            label="Webhook secret"
            masked={data.chatwoot_webhook_secret_set ? '••••••••' : ''}
            disabled={!canEdit}
            value={secrets.chatwoot_webhook_secret}
            onChange={(value) => setSecrets({ ...secrets, chatwoot_webhook_secret: value })}
          />
        </div>
      </Card>}

      <Card>
        <CardHeader
          title="Contact source"
          description="An endpoint the platform may pull contacts from."
        />
        <div className="space-y-4 p-6">
          <Field
            label="Endpoint"
            hint="The host must be on the server's outbound allowlist. If it is not, saving will say so."
          >
            <Input
              disabled={!canEdit}
              value={form.crm_endpoint}
              placeholder="https://crm.example.com/api"
              onChange={(event) => setForm({ ...form, crm_endpoint: event.target.value })}
            />
          </Field>
          <SecretField
            label="API key"
            masked={data.crm_api_key_masked}
            disabled={!canEdit}
            value={secrets.crm_api_key}
            onChange={(value) => setSecrets({ ...secrets, crm_api_key: value })}
          />
        </div>
      </Card>

      <Card>
        <CardHeader
          title="Webhooks"
          description="We tell your systems what happened, as it happens. Every delivery is signed and retried."
        />
        <div className="space-y-4 p-6">
          <Field label="Endpoint" hint="An HTTPS URL on a host your administrator has allowed.">
            <Input
              disabled={!canEdit}
              value={form.webhook_url}
              placeholder="https://crm.example.com/hooks/outcalling"
              onChange={(event) => setForm({ ...form, webhook_url: event.target.value })}
            />
          </Field>
          <SecretField
            label="Signing secret"
            masked={data.webhook_secret_set ? '••••••••' : ''}
            disabled={!canEdit}
            value={secrets.webhook_secret}
            onChange={(value) => setSecrets({ ...secrets, webhook_secret: value })}
          />
          <p className="text-xs text-muted-foreground">
            Each request carries <span className="font-mono">X-Webhook-Signature: t=&lt;timestamp&gt;,v1=&lt;hmac&gt;</span>{' '}
            — an HMAC-SHA256 of <span className="font-mono">timestamp.body</span> with this secret. Give the same
            value to the receiving system so it can verify.
          </p>

          <WebhookEventPicker
            value={form.webhook_events}
            disabled={!canEdit}
            onChange={(events) => setForm({ ...form, webhook_events: events })}
          />

          <Field
            label="Low-balance alert"
            hint="Sends wallet.low once when the balance falls to this amount. 0 turns it off."
          >
            <Input
              type="number"
              min={0}
              step="1"
              disabled={!canEdit}
              value={form.low_balance_threshold}
              onChange={(event) => setForm({ ...form, low_balance_threshold: event.target.value })}
              className="w-40"
            />
          </Field>

          <h3 className="pt-2 text-xs font-semibold uppercase tracking-wide text-muted-foreground">
            Recent deliveries
          </h3>
          <WebhookDeliveries canEdit={canEdit} />
        </div>
      </Card>
    </>
  );
}

/**
 * A credential input.
 *
 * Shows the masked tail of what is stored and starts empty. Typing replaces
 * the stored value; leaving it alone keeps it. Clearing it explicitly requires
 * the "Remove" action, so an accidental blur cannot delete a working key.
 */
function SecretField({ label, masked, value, onChange, disabled }) {
  const [editing, setEditing] = useState(false);
  const hasStored = Boolean(masked);

  if (!editing && hasStored && value === undefined) {
    return (
      <Field label={label} hint="Stored and encrypted. It cannot be shown again.">
        <div className="flex min-w-0 flex-wrap items-center gap-2">
          <Input value={masked} readOnly disabled className="min-w-0 flex-1 font-mono" />
          {!disabled && (
            <>
              <Button variant="outline" size="sm" onClick={() => setEditing(true)}>
                Replace
              </Button>
              <Button variant="ghost" size="sm" onClick={() => onChange('')}>
                Remove
              </Button>
            </>
          )}
        </div>
      </Field>
    );
  }

  return (
    <Field
      label={label}
      hint={hasStored ? 'Replaces the stored value when you save.' : 'Stored encrypted.'}
    >
      <div className="flex min-w-0 flex-wrap items-center gap-2">
        <Input
          type="password"
          autoComplete="off"
          disabled={disabled}
          value={value ?? ''}
          placeholder="Paste the key"
          className="min-w-0 flex-1"
          onChange={(event) => onChange(event.target.value)}
        />
        {hasStored && (
          <Button
            variant="ghost"
            size="sm"
            onClick={() => {
              setEditing(false);
              onChange(undefined);
            }}
          >
            Cancel
          </Button>
        )}
      </div>
    </Field>
  );
}

function TestConnectionButton({ label, action }) {
  const test = useMutation(action);

  return (
    <div className="space-y-2">
      <Button
        variant="outline"
        size="sm"
        isPending={test.isPending}
        onClick={() => test.mutate().catch(() => {})}
      >
        {label}
      </Button>
      {test.data?.message && (
        <p className="text-xs text-emerald-600 dark:text-emerald-400">{test.data.message}</p>
      )}
      <ErrorState error={test.error} />
    </div>
  );
}

// ==================================================================== team
export function TeamPage() {
  const [inviteOpen, setInviteOpen] = useState(false);
  const query = useQuery(({ signal }) => authApi.listUsers({ signal }));
  const { user } = useAuth();

  const deactivate = useMutation((userId) => authApi.deactivateUser(userId), {
    onSuccess: query.refetch,
  });

  return (
    <>
      <PageHeader
        title="Team"
        description="Who can sign in, and what they are allowed to do."
        actions={
          <Button onClick={() => setInviteOpen(true)}>
            <UserPlus className="h-4 w-4" aria-hidden /> Add someone
          </Button>
        }
      />

      <ErrorState error={query.error || deactivate.error} onRetry={query.refetch} />

      <Card>
        {query.isInitialLoad ? (
          <Spinner label="Loading team" />
        ) : (
          <DataTable
            columns={[
              {
                key: 'name',
                header: 'Person',
                render: (member) => (
                  <div className="min-w-0">
                    <p className="truncate font-medium">{member.full_name || member.email}</p>
                    <p className="truncate text-xs text-muted-foreground">{member.email}</p>
                  </div>
                ),
              },
              {
                key: 'role',
                header: 'Role',
                render: (member) => (
                  <Badge tone={member.role === 'admin' ? 'info' : 'neutral'}>
                    {labelFor(ROLE_LABELS, member.role)}
                  </Badge>
                ),
              },
              {
                key: 'last_login_at',
                header: 'Last signed in',
                render: (member) => (
                  <span className="text-xs text-muted-foreground">
                    {member.last_login_at ? formatDateTime(member.last_login_at) : 'Never'}
                  </span>
                ),
              },
              {
                key: 'is_active',
                header: 'Status',
                render: (member) => (
                  <Badge tone={member.is_active ? 'positive' : 'neutral'}>
                    {member.is_active ? 'Active' : 'Disabled'}
                  </Badge>
                ),
              },
              {
                key: 'actions',
                header: '',
                align: 'right',
                render: (member) =>
                  member.is_active && member.id !== user?.id ? (
                    <Button
                      variant="ghost"
                      size="sm"
                      onClick={() => deactivate.mutate(member.id).catch(() => {})}
                    >
                      Disable
                    </Button>
                  ) : null,
              },
            ]}
            rows={query.data || []}
            emptyState={<EmptyState title="No team members yet" />}
          />
        )}
      </Card>

      <InviteDialog
        open={inviteOpen}
        onClose={() => setInviteOpen(false)}
        onInvited={query.refetch}
      />
    </>
  );
}

function InviteDialog({ open, onClose, onInvited }) {
  const [form, setForm] = useState({ email: '', full_name: '', password: '', role: 'agent' });
  const { mutate, isPending, error, reset } = useMutation(() => authApi.inviteUser(form), {
    onSuccess: () => {
      onInvited();
      onClose();
      setForm({ email: '', full_name: '', password: '', role: 'agent' });
    },
  });

  return (
    <Dialog
      open={open}
      onClose={() => {
        reset();
        onClose();
      }}
      title="Add someone to your organisation"
      description="They will be able to sign in with the password you set here."
      footer={
        <>
          <Button variant="outline" onClick={onClose}>
            Cancel
          </Button>
          <Button isPending={isPending} onClick={() => mutate().catch(() => {})}>
            Add person
          </Button>
        </>
      }
    >
      <div className="space-y-4">
        <ErrorState error={error} />
        <Field label="Email" required>
          <Input
            type="email"
            required
            value={form.email}
            onChange={(event) => setForm({ ...form, email: event.target.value })}
          />
        </Field>
        <Field label="Name">
          <Input
            value={form.full_name}
            onChange={(event) => setForm({ ...form, full_name: event.target.value })}
          />
        </Field>
        <Field
          label="Temporary password"
          required
          hint="At least 10 characters. Ask them to change it after signing in."
        >
          <Input
            type="password"
            required
            value={form.password}
            onChange={(event) => setForm({ ...form, password: event.target.value })}
          />
        </Field>
        <Field
          label="Role"
          hint="Agents make calls. Supervisors also run campaigns and monitor live calls. Administrators also manage settings, numbers and people."
        >
          <Select
            value={form.role}
            onChange={(event) => setForm({ ...form, role: event.target.value })}
          >
            <option value="agent">Agent</option>
            <option value="supervisor">Supervisor</option>
            <option value="admin">Administrator</option>
          </Select>
        </Field>
      </div>
    </Dialog>
  );
}

// ================================================================ api keys
export function ApiKeysPage() {
  const { hasRole } = useAuth();
  const [createOpen, setCreateOpen] = useState(false);
  const query = useQuery(({ signal }) => apiKeysApi.list({ signal }));
  const revoke = useMutation((id) => apiKeysApi.revoke(id), { onSuccess: query.refetch });

  return (
    <>
      <PageHeader
        title="API keys"
        description="For scripts and automation tools. A key acts as the person who created it, inside your organisation only."
        actions={
          hasRole('admin') && (
            <Button onClick={() => setCreateOpen(true)}>
              <Plus className="h-4 w-4" aria-hidden /> New key
            </Button>
          )
        }
      />

      <ErrorState error={query.error || revoke.error} onRetry={query.refetch} />

      <Card>
        {query.isInitialLoad ? (
          <Spinner label="Loading keys" />
        ) : (
          <DataTable
            columns={[
              { key: 'name', header: 'Name' },
              {
                key: 'key_prefix',
                header: 'Key',
                render: (key) => (
                  <code className="font-mono text-xs">{key.key_prefix}…</code>
                ),
              },
              {
                key: 'last_used_at',
                header: 'Last used',
                render: (key) => (
                  <span className="text-xs text-muted-foreground">
                    {key.last_used_at ? formatDateTime(key.last_used_at) : 'Never'}
                  </span>
                ),
              },
              {
                key: 'is_active',
                header: 'Status',
                render: (key) => (
                  <Badge tone={key.is_active ? 'positive' : 'neutral'}>
                    {key.is_active ? 'Active' : 'Revoked'}
                  </Badge>
                ),
              },
              {
                key: 'actions',
                header: '',
                align: 'right',
                render: (key) =>
                  key.is_active && hasRole('admin') ? (
                    <Button
                      variant="ghost"
                      size="sm"
                      onClick={() => revoke.mutate(key.id).catch(() => {})}
                    >
                      <Trash2 className="h-4 w-4 text-muted-foreground" aria-hidden />
                    </Button>
                  ) : null,
              },
            ]}
            rows={query.data || []}
            emptyState={
              <EmptyState
                icon={KeyRound}
                title="No API keys"
                description="Create one to drive the platform from a script or an automation tool."
              />
            }
          />
        )}
      </Card>

      <CreateKeyDialog
        open={createOpen}
        onClose={() => setCreateOpen(false)}
        onCreated={query.refetch}
      />
    </>
  );
}

function CreateKeyDialog({ open, onClose, onCreated }) {
  const [name, setName] = useState('');
  const create = useMutation(() => apiKeysApi.create({ name }), { onSuccess: onCreated });

  const close = () => {
    setName('');
    create.reset();
    onClose();
  };

  return (
    <Dialog
      open={open}
      onClose={close}
      title="New API key"
      footer={
        create.data ? (
          <Button onClick={close}>Done</Button>
        ) : (
          <>
            <Button variant="outline" onClick={close}>
              Cancel
            </Button>
            <Button
              isPending={create.isPending}
              disabled={!name.trim()}
              onClick={() => create.mutate().catch(() => {})}
            >
              Create key
            </Button>
          </>
        )
      }
    >
      {create.data ? (
        <div className="space-y-3">
          <p className="text-sm font-medium">Copy this key now.</p>
          <code className="block break-all rounded-xl bg-muted p-3 font-mono text-xs">
            {create.data.key}
          </code>
          <p className="text-xs text-muted-foreground">{create.data.warning}</p>
        </div>
      ) : (
        <div className="space-y-4">
          <ErrorState error={create.error} />
          <Field label="What is it for?" required>
            <Input
              required
              value={name}
              placeholder="n8n integration"
              onChange={(event) => setName(event.target.value)}
            />
          </Field>
        </div>
      )}
    </Dialog>
  );
}

// ============================================================ suppressions
export function SuppressionsPage() {
  const { hasRole } = useAuth();
  const page = usePagination(25);
  const [phone, setPhone] = useState('');

  const query = useQuery(
    ({ signal }) =>
      suppressionsApi.list({ limit: page.limit, offset: page.offset }, { signal }),
    { deps: [page.limit, page.offset] },
  );

  const add = useMutation(() => suppressionsApi.add({ phone, reason: 'do_not_call' }), {
    onSuccess: () => {
      setPhone('');
      query.refetch();
    },
  });

  const remove = useMutation((number) => suppressionsApi.remove(number), {
    onSuccess: query.refetch,
  });

  return (
    <>
      <PageHeader
        title="Do-not-call list"
        description={
          isModuleEnabled('human_calling')
            ? 'Numbers on this list are never dialled — by a campaign or from the dialer.'
            : 'Numbers on this list are never dialled by a campaign or a single call.'
        }
      />

      <Card>
        <CardHeader title="Add a number" />
        <form
          className="flex flex-wrap items-end gap-3 p-6"
          onSubmit={(event) => {
            event.preventDefault();
            add.mutate().catch(() => {});
          }}
        >
          <Field label="Phone number" className="flex-1 min-w-[220px]">
            <Input
              value={phone}
              placeholder="+61 491 570 156"
              onChange={(event) => setPhone(event.target.value)}
            />
          </Field>
          <Button type="submit" isPending={add.isPending} disabled={!phone.trim()}>
            Add to list
          </Button>
        </form>
        {add.error && (
          <div className="px-6 pb-4">
            <ErrorState error={add.error} />
          </div>
        )}
      </Card>

      <Card>
        <CardHeader
          title={query.data ? `${formatNumber(query.data.total)} numbers` : 'Suppressed numbers'}
        />
        {query.error ? (
          <div className="p-4">
            <ErrorState error={query.error} onRetry={query.refetch} />
          </div>
        ) : query.isInitialLoad ? (
          <Spinner label="Loading list" />
        ) : (
          <>
            <DataTable
              columns={[
                {
                  key: 'phone_e164',
                  header: 'Number',
                  render: (row) => (
                    <span className="tabular-nums">{formatPhone(row.phone_e164)}</span>
                  ),
                },
                {
                  key: 'reason',
                  header: 'Reason',
                  render: (row) => <Badge>{row.reason.replace(/_/g, ' ')}</Badge>,
                },
                {
                  key: 'created_at',
                  header: 'Added',
                  render: (row) => (
                    <span className="text-xs text-muted-foreground">
                      {formatDateTime(row.created_at)}
                    </span>
                  ),
                },
                {
                  key: 'actions',
                  header: '',
                  align: 'right',
                  render: (row) =>
                    hasRole('admin') ? (
                      <Button
                        variant="ghost"
                        size="sm"
                        onClick={() => remove.mutate(row.phone_e164).catch(() => {})}
                      >
                        Remove
                      </Button>
                    ) : null,
                },
              ]}
              rows={query.data?.items || []}
              emptyState={
                <EmptyState
                  icon={ShieldBan}
                  title="No suppressed numbers"
                  description="Add numbers here when someone asks not to be called again."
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


// ============================================================ my device
/**
 * How the platform reaches *you* for a call you make or take yourself.
 *
 * Every role edits this — it is the person's own, not the organisation's —
 * so it has its own save rather than the administrator-only page save. The
 * customer never sees the number or the address entered here.
 */
function MyDeviceCard() {
  const { user, refreshUser } = useAuth();
  const [form, setForm] = useState({
    device: user?.device || 'browser',
    phone: user?.phone_e164 || '',
    sip_uri: user?.sip_uri || '',
  });
  const [saved, setSaved] = useState(false);

  const save = useMutation(
    () =>
      authApi.updateMe({
        device: form.device,
        phone: form.phone,
        sip_uri: form.sip_uri,
      }),
    {
      onSuccess: async () => {
        setSaved(true);
        await refreshUser?.();
        setTimeout(() => setSaved(false), 3000);
      },
    },
  );
  const test = useMutation(() => telephonyApi.testDevice());

  const needsPhone = form.device === 'phone';
  const needsSip = form.device === 'sip';
  const complete =
    (form.device === 'browser') || (needsPhone && form.phone.trim()) || (needsSip && form.sip_uri.trim());

  return (
    <Card>
      <CardHeader
        title="Talk through my mobile or desk phone (optional)"
        description="By default you talk through this browser and nothing needs setting up. If you would rather be on your own mobile or desk phone, save it here and the platform rings it to put you on the line. It is never shown to customers: they are always rung from a purchased business number."
        actions={
          <Button
            size="sm"
            isPending={save.isPending}
            disabled={!complete}
            onClick={() => save.mutate().catch(() => {})}
          >
            {saved ? <Check className="h-4 w-4" aria-hidden /> : null}
            {saved ? 'Saved' : 'Save my device'}
          </Button>
        }
      />
      <div className="grid gap-4 p-6 sm:grid-cols-3">
        <Field label="Ring me on by default">
          <Select
            value={form.device}
            onChange={(event) => setForm({ ...form, device: event.target.value })}
            aria-label="Ring me on by default"
          >
            {Object.entries(USER_DEVICE_LABELS).map(([value, label]) => (
              <option key={value} value={value}>
                {label}
              </option>
            ))}
          </Select>
        </Field>
        <Field
          label="My personal mobile"
          hint={needsPhone ? 'The phone that rings for you. Required for this device.' : 'The phone that rings for you when you choose it on the Dialer.'}
        >
          <Input
            value={form.phone}
            placeholder="+61 4xx xxx xxx"
            onChange={(event) => setForm({ ...form, phone: event.target.value })}
            aria-label="My personal mobile"
          />
        </Field>
        <Field
          label="Desk phone SIP address"
          hint={needsSip ? 'Required for this device.' : 'An extension on your PBX, e.g. sip:2001@pbx.example.com'}
        >
          <Input
            value={form.sip_uri}
            placeholder="sip:2001@pbx.example.com"
            onChange={(event) => setForm({ ...form, sip_uri: event.target.value })}
            aria-label="Desk phone SIP address"
          />
        </Field>
        <div className="sm:col-span-3 space-y-2">
          <ErrorState error={save.error || test.error} />
          {form.device !== 'browser' && (
            <div className="flex flex-wrap items-center gap-3">
              <Button
                variant="outline"
                size="sm"
                isPending={test.isPending}
                disabled={!complete || save.isPending}
                onClick={() => test.mutate().catch(() => {})}
              >
                Ring me now
              </Button>
              <span className="text-xs text-muted-foreground">
                Rings the saved device with a spoken confirmation. Save first if you changed it.
              </span>
              {test.data?.message && (
                <span className="text-xs text-emerald-600 dark:text-emerald-400">{test.data.message}</span>
              )}
            </div>
          )}
          {form.device === 'browser' && (
            <p className="text-xs text-muted-foreground">
              The browser softphone shows <span className="font-medium">Ready</span> on the Dialer when it
              is registered. Keep that page open to take calls.
            </p>
          )}
        </div>
      </div>
    </Card>
  );
}
