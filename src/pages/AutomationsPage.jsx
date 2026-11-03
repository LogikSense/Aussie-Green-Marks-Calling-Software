import React, { useState } from 'react';
import { Plus, Trash2, Zap } from 'lucide-react';
import { automations as automationsApi, campaigns as campaignsApi, contacts as contactsApi } from '../api/endpoints';
import { useAuth } from '../auth/AuthProvider';
import { useMutation, usePagination, useQuery } from '../hooks/useApi';
import {
  AUTOMATION_ACTION_LABELS,
  CONDITION_OPERATOR_LABELS,
  RUN_OUTCOME_LABELS,
  RUN_OUTCOME_TONES,
  formatDateTime,
  formatRelative,
  labelFor,
} from '../lib/format';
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
  Toggle,
} from '../components/ui';

/**
 * Rules: when an event happens, if conditions hold, do one thing.
 *
 * Everything offered here comes from the server: the events, the fields each
 * carries, the actions that fit, the campaigns and statuses an action can
 * point at. A rule reads as one sentence, and every event it was offered is
 * in the run log with what came of it — so "why didn't my rule fire?" is
 * answered on this screen.
 */

export default function AutomationsPage() {
  const { hasRole } = useAuth();
  const page = usePagination(25);
  const [editing, setEditing] = useState(null); // null | {} (new) | rule

  const rules = useQuery(
    ({ signal }) => automationsApi.list({ limit: page.limit, offset: page.offset }, { signal }),
    { deps: [page.limit, page.offset] },
  );
  const catalogue = useQuery(({ signal }) => automationsApi.events({ signal }));
  const remove = useMutation((id) => automationsApi.remove(id), { onSuccess: rules.refetch });
  const toggle = useMutation((rule) => automationsApi.update(rule.id, { enabled: !rule.enabled }), {
    onSuccess: rules.refetch,
  });

  const canEdit = hasRole('admin');
  const rows = rules.data?.items || [];
  const describe = (rule) => sentence(rule, catalogue.data || []);

  return (
    <>
      <PageHeader
        title="Rules"
        description="When something happens, do something — without anyone watching for it."
        actions={
          canEdit && (
            <Button onClick={() => setEditing({})}>
              <Plus className="h-4 w-4" aria-hidden /> New rule
            </Button>
          )
        }
      />

      <Card>
        <CardHeader title={rules.data ? `${rules.data.total} rules` : 'Rules'} />
        <ErrorState error={remove.error || toggle.error} className="px-6 pt-4" />
        {rules.error ? (
          <div className="p-4"><ErrorState error={rules.error} onRetry={rules.refetch} /></div>
        ) : rules.isInitialLoad ? (
          <Spinner label="Loading rules" />
        ) : (
          <>
            <DataTable
              columns={[
                {
                  key: 'name',
                  header: 'Rule',
                  render: (rule) => (
                    <div className="min-w-0">
                      <p className="font-medium">{rule.name}</p>
                      <p className="text-xs text-muted-foreground">{describe(rule)}</p>
                    </div>
                  ),
                },
                {
                  key: 'runs',
                  header: 'Runs',
                  render: (rule) => (
                    <p className="text-xs text-muted-foreground tabular-nums">
                      {rule.run_count}
                      {rule.last_run_at ? ` · last ${formatRelative(rule.last_run_at)}` : ''}
                    </p>
                  ),
                },
                {
                  key: 'enabled',
                  header: '',
                  render: (rule) =>
                    canEdit ? (
                      <div className="flex items-center justify-end gap-2">
                        <Toggle
                          checked={rule.enabled}
                          onChange={() => toggle.mutate(rule).catch(() => {})}
                          label=""
                          description=""
                        />
                        <Button variant="ghost" size="sm" onClick={() => setEditing(rule)}>
                          Edit
                        </Button>
                        <Button
                          variant="ghost"
                          size="sm"
                          aria-label={`Remove ${rule.name}`}
                          onClick={() => remove.mutate(rule.id).catch(() => {})}
                        >
                          <Trash2 className="h-4 w-4" aria-hidden />
                        </Button>
                      </div>
                    ) : (
                      <Badge tone={rule.enabled ? 'positive' : 'neutral'}>{rule.enabled ? 'On' : 'Off'}</Badge>
                    ),
                },
              ]}
              rows={rows}
              emptyState={
                <EmptyState
                  icon={Zap}
                  title="No rules yet"
                  description="For example: when a call ends in voicemail, add the contact to a follow-up campaign."
                  action={canEdit && <Button onClick={() => setEditing({})}>New rule</Button>}
                />
              }
            />
            <Pagination total={rules.data?.total || 0} limit={page.limit} offset={page.offset} onNext={page.next} onPrevious={page.previous} />
          </>
        )}
      </Card>

      <RunLog />

      {editing !== null && (
        <RuleDialog
          rule={editing.id ? editing : null}
          catalogue={catalogue.data || []}
          onClose={() => setEditing(null)}
          onSaved={() => {
            setEditing(null);
            rules.refetch();
          }}
        />
      )}
    </>
  );
}

function sentence(rule, catalogue) {
  const event = catalogue.find((item) => item.event === rule.event);
  const when = event ? event.description.replace(/\.$/, '') : rule.event;
  const conditions = (rule.conditions || [])
    .map((c) => `${c.field} ${labelFor(CONDITION_OPERATOR_LABELS, c.op)}${c.value !== undefined && c.value !== null ? ` ${Array.isArray(c.value) ? c.value.join(', ') : c.value}` : ''}`)
    .join(' and ');
  const then = labelFor(AUTOMATION_ACTION_LABELS, rule.action).toLowerCase();
  return `When ${when.toLowerCase()}${conditions ? `, if ${conditions}` : ''}, ${then}.`;
}

const EMPTY_CONDITION = { field: '', op: 'eq', value: '' };

function RuleDialog({ rule, catalogue, onClose, onSaved }) {
  const [form, setForm] = useState(() => ({
    name: rule?.name || '',
    event: rule?.event || catalogue[0]?.event || '',
    conditions: rule?.conditions?.map((c) => ({ ...c, value: Array.isArray(c.value) ? c.value.join(', ') : c.value ?? '' })) || [],
    action: rule?.action || '',
    action_params: rule?.action_params || {},
  }));
  const eventInfo = catalogue.find((item) => item.event === form.event);
  const fields = eventInfo?.fields || [];
  const actions = eventInfo?.actions || [];
  const action = actions.includes(form.action) ? form.action : actions[0] || '';

  const campaigns = useQuery(({ signal }) => campaignsApi.list({ limit: 200, offset: 0 }, { signal }), {
    enabled: action === 'add_to_campaign',
  });
  const statuses = useQuery(({ signal }) => contactsApi.statuses({ signal }), {
    enabled: action === 'set_contact_status',
  });

  const payload = () => ({
    name: form.name.trim(),
    event: form.event,
    action,
    action_params: form.action_params,
    conditions: form.conditions
      .filter((c) => c.field)
      .map((c) => {
        const type = fields.find((f) => f.path === c.field)?.type;
        const raw = typeof c.value === 'string' ? c.value.trim() : c.value;
        let value;
        if (c.op === 'exists' || c.op === 'not_exists') value = undefined;
        else if (c.op === 'in' || c.op === 'not_in') value = String(raw).split(',').map((v) => v.trim()).filter(Boolean);
        else if (['gt', 'gte', 'lt', 'lte'].includes(c.op) || type === 'number') value = Number(raw);
        else if (type === 'boolean') value = String(raw).toLowerCase() === 'true';
        else value = raw;
        return { field: c.field, op: c.op, ...(value === undefined ? {} : { value }) };
      }),
  });

  const save = useMutation(
    () => (rule ? automationsApi.update(rule.id, payload()) : automationsApi.create(payload())),
    { onSuccess: onSaved },
  );

  const setCondition = (index, patch) =>
    setForm((f) => ({ ...f, conditions: f.conditions.map((c, i) => (i === index ? { ...c, ...patch } : c)) }));
  const ready =
    form.name.trim() &&
    form.event &&
    action &&
    (action !== 'add_to_campaign' || form.action_params.campaign_id) &&
    (action !== 'set_contact_status' || (form.action_params.status || '').trim());

  return (
    <Dialog
      open
      onClose={onClose}
      size="lg"
      title={rule ? 'Edit rule' : 'New rule'}
      description="One event, the conditions that must hold, one thing to do."
      footer={
        <>
          <Button variant="outline" onClick={onClose}>Cancel</Button>
          <Button isPending={save.isPending} disabled={!ready} onClick={() => save.mutate().catch(() => {})}>
            {rule ? 'Save rule' : 'Create rule'}
          </Button>
        </>
      }
    >
      <div className="space-y-4">
        <ErrorState error={save.error} />
        <Field label="Name" required>
          <Input value={form.name} onChange={(e) => setForm({ ...form, name: e.target.value })} placeholder="Voicemail → follow-up campaign" />
        </Field>

        <Field label="When">
          <Select
            value={form.event}
            aria-label="Event"
            onChange={(e) => setForm({ ...form, event: e.target.value, conditions: [], action_params: {} })}
          >
            {catalogue.map((item) => (
              <option key={item.event} value={item.event}>{item.description}</option>
            ))}
          </Select>
        </Field>

        <FieldGroup label="If" hint="All conditions must hold. Leave empty to act on every such event.">
          <div className="space-y-2">
            {form.conditions.map((condition, index) => (
              <div key={index} className="grid gap-2 sm:grid-cols-[1fr_auto_1fr_auto]">
                <Select value={condition.field} aria-label="Field" onChange={(e) => setCondition(index, { field: e.target.value })}>
                  <option value="">Choose a field</option>
                  {fields.map((f) => (
                    <option key={f.path} value={f.path}>{f.path} ({f.type})</option>
                  ))}
                </Select>
                <Select value={condition.op} aria-label="Operator" onChange={(e) => setCondition(index, { op: e.target.value })}>
                  {Object.entries(CONDITION_OPERATOR_LABELS).map(([op, label]) => (
                    <option key={op} value={op}>{label}</option>
                  ))}
                </Select>
                {condition.op === 'exists' || condition.op === 'not_exists' ? (
                  <span />
                ) : (
                  <Input
                    value={condition.value ?? ''}
                    aria-label="Value"
                    placeholder={condition.op === 'in' || condition.op === 'not_in' ? 'comma, separated' : 'value'}
                    onChange={(e) => setCondition(index, { value: e.target.value })}
                  />
                )}
                <Button type="button" variant="ghost" size="sm" aria-label="Remove condition"
                  onClick={() => setForm((f) => ({ ...f, conditions: f.conditions.filter((_, i) => i !== index) }))}>
                  <Trash2 className="h-4 w-4" aria-hidden />
                </Button>
              </div>
            ))}
            {form.conditions.length < 10 && (
              <Button type="button" variant="outline" size="sm" onClick={() => setForm((f) => ({ ...f, conditions: [...f.conditions, { ...EMPTY_CONDITION }] }))}>
                <Plus className="h-4 w-4" aria-hidden /> Add a condition
              </Button>
            )}
          </div>
        </FieldGroup>

        <Field label="Then">
          <Select value={action} aria-label="Action" onChange={(e) => setForm({ ...form, action: e.target.value, action_params: {} })}>
            {actions.map((item) => (
              <option key={item} value={item}>{labelFor(AUTOMATION_ACTION_LABELS, item)}</option>
            ))}
          </Select>
        </Field>

        {action === 'add_to_campaign' && (
          <Field label="Campaign">
            <Select value={form.action_params.campaign_id || ''} aria-label="Campaign"
              onChange={(e) => setForm({ ...form, action_params: { campaign_id: Number(e.target.value) || undefined } })}>
              <option value="">Choose a campaign</option>
              {(campaigns.data?.items || []).filter((c) => c.status !== 'archived').map((c) => (
                <option key={c.id} value={c.id}>{c.name}</option>
              ))}
            </Select>
          </Field>
        )}
        {action === 'set_contact_status' && (
          <Field label="Status" hint="Your own vocabulary. Statuses already in use are suggested.">
            <Input list="contact-statuses" value={form.action_params.status || ''} aria-label="Status"
              onChange={(e) => setForm({ ...form, action_params: { status: e.target.value } })} />
            <datalist id="contact-statuses">
              {(statuses.data || []).map((s) => <option key={s} value={s} />)}
            </datalist>
          </Field>
        )}
        {action === 'add_to_do_not_call' && (
          <Field label="Reason">
            <Select value={form.action_params.reason || 'manual'} aria-label="Reason"
              onChange={(e) => setForm({ ...form, action_params: { reason: e.target.value } })}>
              {['do_not_call', 'opt_out', 'complaint', 'invalid', 'manual'].map((r) => (
                <option key={r} value={r}>{r.replace(/_/g, ' ')}</option>
              ))}
            </Select>
          </Field>
        )}
      </div>
    </Dialog>
  );
}

function RunLog() {
  const page = usePagination(20);
  const [outcome, setOutcome] = useState('');
  const runs = useQuery(
    ({ signal }) => automationsApi.runs({ limit: page.limit, offset: page.offset, outcome: outcome || undefined }, { signal }),
    { deps: [page.limit, page.offset, outcome], pollMs: 15_000 },
  );
  const rows = runs.data?.items || [];

  return (
    <Card>
      <CardHeader
        title="Run log"
        description="Every event each rule was offered, and what came of it."
        actions={
          <Select value={outcome} aria-label="Filter by outcome" className="w-full sm:w-auto" onChange={(e) => { setOutcome(e.target.value); page.reset(); }}>
            <option value="">All outcomes</option>
            {Object.entries(RUN_OUTCOME_LABELS).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
          </Select>
        }
      />
      {runs.isInitialLoad ? (
        <Spinner label="Loading runs" />
      ) : (
        <>
          <DataTable
            columns={[
              { key: 'event', header: 'Event', render: (run) => <span className="font-mono text-xs">{run.event}</span> },
              {
                key: 'outcome',
                header: 'Outcome',
                render: (run) => (
                  <div className="min-w-0">
                    <Badge tone={RUN_OUTCOME_TONES[run.outcome] || 'neutral'}>{labelFor(RUN_OUTCOME_LABELS, run.outcome)}</Badge>
                    {run.detail && <p className="mt-0.5 truncate text-xs text-muted-foreground" title={run.detail}>{run.detail}</p>}
                  </div>
                ),
              },
              { key: 'created_at', header: 'When', render: (run) => <span className="text-xs text-muted-foreground" title={formatDateTime(run.created_at)}>{formatRelative(run.created_at)}</span> },
            ]}
            rows={rows}
            emptyState={<p className="p-4 text-sm text-muted-foreground">No rule has been offered an event yet.</p>}
          />
          <Pagination total={runs.data?.total || 0} limit={page.limit} offset={page.offset} onNext={page.next} onPrevious={page.previous} />
        </>
      )}
    </Card>
  );
}
