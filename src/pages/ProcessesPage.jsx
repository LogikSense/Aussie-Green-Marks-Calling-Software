import React, { useRef, useState } from 'react';
import { Plus, RefreshCw, Trash2, Workflow } from 'lucide-react';
import { processes as processesApi, settings as settingsApi } from '../api/endpoints';
import { useAuth } from '../auth/AuthProvider';
import { useMutation, useQuery } from '../hooks/useApi';
import VoicePicker from '../components/voice/VoicePicker';
import HandoffEditor, { handoffComplete, handoffPayload } from '../components/handoff/HandoffEditor';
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
  Select,
  Spinner,
  Textarea,
} from '../components/ui';
import { CAPTURE_FIELD_TYPE_LABELS, VAPI_SYNC_LABELS, VAPI_SYNC_TONES, labelFor } from '../lib/format';
import { strictestEngine } from '../lib/engines';

/**
 * Call processes.
 *
 * The client's requirement in their words: set up a new AI calling process
 * themselves — the script, the purpose, what it must find out — without new
 * development each time. Each process is used by campaigns, single calls and
 * inbound numbers, and is kept in Vapi automatically, so nobody opens Vapi.
 */

const EMPTY_PROCESS = {
  name: '',
  purpose: '',
  first_message: '',
  script: '',
  voice_settings: null,
  handoff_settings: null,
  capture_fields: [],
};

/** A field label as the key rules and reports address it by. */
export function fieldKey(label) {
  return (label || '')
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, '_')
    .replace(/^_+|_+$/g, '')
    .replace(/^(\d)/, 'f_$1')
    .slice(0, 40);
}

export default function ProcessesPage() {
  const { hasRole } = useAuth();
  const canEdit = hasRole('supervisor');
  const list = useQuery(({ signal }) => processesApi.list({ signal }));
  const [editing, setEditing] = useState(null);

  const rows = list.data || [];

  return (
    <>
      <PageHeader
        title="Call processes"
        description="Set up each kind of AI call yourself: what it is for, what the agent says, and what it must find out."
        actions={
          canEdit && (
            <Button onClick={() => setEditing({ ...EMPTY_PROCESS })}>
              <Plus className="h-4 w-4" aria-hidden /> New process
            </Button>
          )
        }
      />

      <Card>
        {list.error ? (
          <div className="p-4">
            <ErrorState error={list.error} onRetry={list.refetch} />
          </div>
        ) : list.isInitialLoad ? (
          <Spinner label="Loading call processes" />
        ) : rows.length === 0 ? (
          <EmptyState
            icon={Workflow}
            title="No call processes yet"
            description="Create one for each kind of call the AI makes or answers — a payment reminder, an appointment confirmation, a follow-up survey."
            action={
              canEdit && (
                <Button onClick={() => setEditing({ ...EMPTY_PROCESS })}>
                  <Plus className="h-4 w-4" aria-hidden /> New process
                </Button>
              )
            }
          />
        ) : (
          <DataTable
            columns={[
              {
                key: 'name',
                header: 'Process',
                render: (item) => (
                  <div className="min-w-0">
                    <p className="flex flex-wrap items-center gap-2 font-medium">
                      {item.name}
                      {item.is_default && <Badge tone="info">Default</Badge>}
                    </p>
                    {item.purpose && (
                      <p className="line-clamp-1 text-xs text-muted-foreground">{item.purpose}</p>
                    )}
                  </div>
                ),
              },
              {
                key: 'capture_fields',
                header: 'Finds out',
                render: (item) =>
                  item.capture_fields.length ? (
                    <span className="text-sm">{item.capture_fields.map((field) => field.label).join(', ')}</span>
                  ) : (
                    <span className="text-xs text-muted-foreground">A summary only</span>
                  ),
              },
              {
                key: 'usage',
                header: 'Used by',
                render: (item) => (
                  <span className="text-xs text-muted-foreground">
                    {item.campaign_count} campaign{item.campaign_count === 1 ? '' : 's'} · {item.number_count} number
                    {item.number_count === 1 ? '' : 's'}
                  </span>
                ),
              },
              {
                key: 'vapi_status',
                header: 'Vapi',
                render: (item) => (
                  <Badge tone={VAPI_SYNC_TONES[item.vapi_status] || 'neutral'}>
                    {labelFor(VAPI_SYNC_LABELS, item.vapi_status)}
                  </Badge>
                ),
              },
              {
                key: 'actions',
                header: '',
                align: 'right',
                render: (item) => (
                  <Button variant="ghost" size="sm" onClick={() => setEditing(item)}>
                    {canEdit ? 'Edit' : 'View'}
                  </Button>
                ),
              },
            ]}
            rows={rows}
          />
        )}
      </Card>

      {editing && (
        <ProcessDialog
          initial={editing}
          canEdit={canEdit}
          onClose={() => setEditing(null)}
          onSaved={() => list.refetch()}
        />
      )}
    </>
  );
}

// ================================================================ editor
function ProcessDialog({ initial, canEdit, onClose, onSaved }) {
  const isNew = !initial.id;
  const [form, setForm] = useState(() => ({
    ...EMPTY_PROCESS,
    ...initial,
    purpose: initial.purpose || '',
    first_message: initial.first_message || '',
  }));
  const [confirmDelete, setConfirmDelete] = useState(false);
  const scriptRef = useRef(null);

  // The saved process, with a live check for edits made inside Vapi.
  const saved = useQuery(({ signal }) => processesApi.get(initial.id, { signal }), {
    deps: [initial.id],
    enabled: !isNew,
  });
  const variables = useQuery(({ signal }) => processesApi.variables({ signal }));
  const settings = useQuery(({ signal }) => settingsApi.get({ signal }));
  const engines = useQuery(({ signal }) => settingsApi.engines({ signal }));
  const strictest = strictestEngine(engines.data, settings.data?.available_voice_providers);

  const set = (patch) => setForm((current) => ({ ...current, ...patch }));

  const payload = () => ({
    name: form.name.trim(),
    purpose: form.purpose.trim() || null,
    first_message: form.first_message.trim() || null,
    script: form.script,
    voice_settings: form.voice_settings?.voice_id ? form.voice_settings : null,
    handoff_settings: handoffPayload(form.handoff_settings),
    capture_fields: form.capture_fields.map(({ key, label, type, options, description }) => ({
      key,
      label: label.trim(),
      type,
      options: type === 'choice' ? options : [],
      description: description?.trim() || null,
    })),
  });

  const save = useMutation(
    () => (isNew ? processesApi.create(payload()) : processesApi.update(initial.id, payload())),
    {
      onSuccess: (result) => {
        onSaved();
        if (isNew || result.vapi_status !== 'error') onClose();
        else saved.refetch();
      },
    },
  );
  const sync = useMutation(() => processesApi.sync(initial.id), {
    onSuccess: () => {
      saved.refetch();
      onSaved();
    },
  });
  const remove = useMutation(() => processesApi.remove(initial.id), {
    onSuccess: () => {
      onSaved();
      onClose();
    },
  });

  const insertVariable = (name) => {
    const placeholder = `{{${name}}}`;
    const element = scriptRef.current;
    if (!element) {
      set({ script: form.script + placeholder });
      return;
    }
    const start = element.selectionStart ?? form.script.length;
    const end = element.selectionEnd ?? start;
    set({ script: form.script.slice(0, start) + placeholder + form.script.slice(end) });
    requestAnimationFrame(() => {
      element.focus();
      element.setSelectionRange(start + placeholder.length, start + placeholder.length);
    });
  };

  const fieldsValid = form.capture_fields.every(
    (field) => field.label.trim() && field.key && (field.type !== 'choice' || field.options.length >= 2),
  );
  const keys = form.capture_fields.map((field) => field.key);
  const keysDistinct = new Set(keys).size === keys.length;
  const ready =
    form.name.trim() &&
    form.script.trim().length >= 20 &&
    fieldsValid &&
    keysDistinct &&
    (!form.handoff_settings || handoffComplete(form.handoff_settings));

  const status = saved.data?.vapi_status;
  const vapiConnected = (settings.data?.available_voice_providers || []).includes('vapi');

  return (
    <Dialog
      open
      onClose={onClose}
      size="lg"
      title={isNew ? 'New call process' : form.name || 'Call process'}
      description="Everything the AI needs for this kind of call. Saved here, and kept in Vapi automatically."
      footer={
        canEdit ? (
          <div className="flex w-full flex-wrap items-center justify-between gap-2">
            {!isNew ? (
              confirmDelete ? (
                <span className="flex items-center gap-2">
                  <Button variant="danger" size="sm" isPending={remove.isPending} onClick={() => remove.mutate().catch(() => {})}>
                    Delete for good
                  </Button>
                  <Button variant="ghost" size="sm" onClick={() => setConfirmDelete(false)}>
                    Keep it
                  </Button>
                </span>
              ) : (
                <Button variant="ghost" size="sm" onClick={() => setConfirmDelete(true)}>
                  <Trash2 className="h-4 w-4" aria-hidden /> Delete
                </Button>
              )
            ) : (
              <span />
            )}
            <span className="flex gap-2">
              <Button variant="outline" onClick={onClose}>
                Cancel
              </Button>
              <Button isPending={save.isPending} disabled={!ready} onClick={() => save.mutate().catch(() => {})}>
                {isNew ? 'Create process' : 'Save changes'}
              </Button>
            </span>
          </div>
        ) : (
          <Button variant="outline" onClick={onClose}>
            Close
          </Button>
        )
      }
    >
      <div className="space-y-5">
        <ErrorState error={save.error || remove.error || sync.error} />

        {!isNew && vapiConnected && status && (
          <div className="flex flex-wrap items-center gap-3 rounded-xl border border-border p-3 text-sm">
            <Badge tone={VAPI_SYNC_TONES[status] || 'neutral'}>{labelFor(VAPI_SYNC_LABELS, status)}</Badge>
            <span className="min-w-0 flex-1 text-muted-foreground">
              {status === 'synced' && 'Vapi is running exactly what you see here.'}
              {status === 'changed_in_vapi' &&
                'Someone changed this assistant inside Vapi. Sync to put back what is saved here.'}
              {status === 'error' && (saved.data?.vapi_sync_error || 'The last sync to Vapi failed.')}
              {status === 'not_synced' && 'Not in Vapi yet. Sync it before a Vapi campaign uses it.'}
            </span>
            {canEdit && status !== 'synced' && (
              <Button size="sm" variant="outline" isPending={sync.isPending} onClick={() => sync.mutate().catch(() => {})}>
                <RefreshCw className="h-4 w-4" aria-hidden /> Sync to Vapi
              </Button>
            )}
          </div>
        )}

        <div className="grid gap-4 sm:grid-cols-2">
          <Field label="Name" required>
            <Input
              value={form.name}
              disabled={!canEdit}
              placeholder="Payment reminder"
              onChange={(event) => set({ name: event.target.value })}
            />
          </Field>
          <Field label="Opening line" hint="Spoken word for word when the call connects. Leave blank to let the agent open.">
            <Input
              value={form.first_message}
              disabled={!canEdit}
              placeholder="Hi {{first_name}}, it's Sam from…"
              onChange={(event) => set({ first_message: event.target.value })}
            />
          </Field>
        </div>

        <Field label="Purpose" hint="What this call is for. The agent is given it as its goal.">
          <Textarea
            value={form.purpose}
            disabled={!canEdit}
            className="min-h-[64px]"
            placeholder="Get a date the customer will pay their overdue invoice."
            onChange={(event) => set({ purpose: event.target.value })}
          />
        </Field>

        <Field label="Script" required hint="How the agent should behave and what it should say. At least a couple of sentences.">
          <Textarea
            ref={scriptRef}
            value={form.script}
            disabled={!canEdit}
            className="min-h-[200px] font-mono text-xs"
            placeholder="You are calling {{first_name}} about invoice {{invoice_number}} for {{amount_owed}}…"
            onChange={(event) => set({ script: event.target.value })}
          />
        </Field>
        {canEdit && (variables.data || []).length > 0 && (
          <div className="-mt-3 flex flex-wrap items-center gap-1.5" aria-label="Insert a contact detail">
            <span className="text-xs text-muted-foreground">Insert:</span>
            {variables.data.map((variable) => (
              <button
                key={variable.name}
                type="button"
                title={variable.description}
                className="rounded-md border border-border px-1.5 py-0.5 font-mono text-[11px] hover:bg-accent"
                onClick={() => insertVariable(variable.name)}
              >
                {`{{${variable.name}}}`}
              </button>
            ))}
          </div>
        )}

        <CaptureFieldsEditor
          value={form.capture_fields}
          disabled={!canEdit}
          fieldLimit={settings.data?.capture_field_limit}
          guidanceLimit={settings.data?.capture_guidance_limit}
          onChange={(capture_fields) => set({ capture_fields })}
        />

        {settings.data?.voice_catalogue_available && strictest && (
          <Field label="Voice" hint="How the agent sounds. Leave unset to use your organisation's default voice.">
            <VoicePicker
              provider={strictest.provider}
              value={form.voice_settings}
              disabled={!canEdit}
              onChange={(voice) => set({ voice_settings: voice })}
            />
          </Field>
        )}

        <FieldGroup label="Hand off to a person" hint="Where the agent may transfer the call. Leave empty if it should not.">
          <HandoffEditor
            provider={strictest?.provider}
            supportsWarm={strictest ? strictest.supports_warm_handoff : true}
            value={form.handoff_settings}
            disabled={!canEdit}
            onChange={(handoff_settings) => set({ handoff_settings })}
          />
        </FieldGroup>

        {!isNew && saved.data && (
          <p className="text-xs text-muted-foreground">
            Used by {saved.data.campaign_count} campaign{saved.data.campaign_count === 1 ? '' : 's'} and{' '}
            {saved.data.number_count} number{saved.data.number_count === 1 ? '' : 's'}
            {saved.data.is_default ? ', and it is your default process' : ''}. Changes apply to calls placed from now on.
          </p>
        )}
      </div>
    </Dialog>
  );
}

// ======================================================== answers to capture
const NEW_FIELD = { key: '', label: '', type: 'yes_no', options: [], description: '', isNew: true };

function CaptureFieldsEditor({ value, onChange, disabled, fieldLimit, guidanceLimit }) {
  const update = (index, patch) =>
    onChange(
      value.map((field, position) => {
        if (position !== index) return field;
        const next = { ...field, ...patch };
        // A new field's key follows its label; a saved field's key never
        // changes, because rules and reports already address it.
        if (field.isNew && 'label' in patch) next.key = fieldKey(patch.label);
        return next;
      }),
    );

  return (
    <FieldGroup
      label="What the agent must find out"
      hint="Each answer is stored on the call, shown in history, and can trigger rules — for example, set a contact's status when they promise to pay."
    >
      <div className="space-y-3">
        {value.map((field, index) => (
          <div key={index} className="grid gap-2 rounded-xl border border-border p-3 sm:grid-cols-[minmax(0,1fr)_9rem_auto]">
            <Input
              aria-label={`Answer ${index + 1} label`}
              value={field.label}
              disabled={disabled}
              placeholder="Promised to pay"
              onChange={(event) => update(index, { label: event.target.value })}
            />
            <Select
              aria-label={`Answer ${index + 1} type`}
              value={field.type}
              disabled={disabled}
              onChange={(event) => update(index, { type: event.target.value })}
            >
              {Object.entries(CAPTURE_FIELD_TYPE_LABELS).map(([type, label]) => (
                <option key={type} value={type}>
                  {label}
                </option>
              ))}
            </Select>
            {!disabled && (
              <Button
                variant="ghost"
                size="sm"
                aria-label={`Remove answer ${index + 1}`}
                onClick={() => onChange(value.filter((_, position) => position !== index))}
              >
                <Trash2 className="h-4 w-4" aria-hidden />
              </Button>
            )}
            {field.type === 'choice' && (
              <Input
                className="sm:col-span-3"
                aria-label={`Answer ${index + 1} options`}
                value={field.options.join(', ')}
                disabled={disabled}
                placeholder="Options, separated by commas: Happy, Neutral, Upset"
                onChange={(event) =>
                  update(index, {
                    options: event.target.value
                      .split(',')
                      .map((option) => option.trim())
                      .filter(Boolean),
                  })
                }
              />
            )}
            <Input
              className="sm:col-span-3"
              aria-label={`Answer ${index + 1} guidance`}
              value={field.description || ''}
              disabled={disabled}
              maxLength={guidanceLimit || undefined}
              placeholder="Optional guidance for the agent: how to ask, or what counts as yes"
              onChange={(event) => update(index, { description: event.target.value })}
            />
            {field.key && (
              <p className="text-[11px] text-muted-foreground sm:col-span-3">
                Stored as <span className="font-mono">answers.{field.key}</span>
              </p>
            )}
          </div>
        ))}
        {!disabled && (fieldLimit == null || value.length < fieldLimit) && (
          <Button variant="outline" size="sm" onClick={() => onChange([...value, { ...NEW_FIELD }])}>
            <Plus className="h-4 w-4" aria-hidden /> Add an answer
          </Button>
        )}
      </div>
    </FieldGroup>
  );
}
