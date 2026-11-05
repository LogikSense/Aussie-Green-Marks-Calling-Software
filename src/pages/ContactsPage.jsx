import React, { useRef, useState } from 'react';
import { Link, useSearchParams } from 'react-router-dom';
import { AlertTriangle, PhoneOutgoing, Plus, Search, Trash2, Upload, Users } from 'lucide-react';
import { contacts as contactsApi } from '../api/endpoints';
import { useDebounced, useMutation, usePagination, useQuery } from '../hooks/useApi';
import { useAuth } from '../auth/AuthProvider';
import { ContactHistory, ContactNotes } from '../components/contacts/ContactPanels';
import { isModuleEnabled } from '../lib/productSurface';
import { cn } from '../lib/utils';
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
} from '../components/ui';
import { formatDateTime, formatNumber, formatPhone } from '../lib/format';

/** Countries this deployment commonly calls. Used only as the import hint for
 *  rows given in national format; a row already in +E.164 ignores it. */
const COUNTRY_OPTIONS = [
  { code: '', label: 'Infer from your numbers' },
  { code: 'AU', label: 'Australia (+61)' },
  { code: 'US', label: 'United States (+1)' },
  { code: 'GB', label: 'United Kingdom (+44)' },
  { code: 'NZ', label: 'New Zealand (+64)' },
  { code: 'CA', label: 'Canada (+1)' },
];

export default function ContactsPage() {
  const { hasRole } = useAuth();
  const [searchParams, setSearchParams] = useSearchParams();
  const [search, setSearch] = useState('');
  const debouncedSearch = useDebounced(search);
  const page = usePagination(25);
  const [importOpen, setImportOpen] = useState(false);
  const [createOpen, setCreateOpen] = useState(false);
  const [editing, setEditing] = useState(null);

  const unreachableOnly = searchParams.get('unreachable') === '1';

  const query = useQuery(
    ({ signal }) =>
      contactsApi.list(
        {
          limit: page.limit,
          offset: page.offset,
          search: debouncedSearch || undefined,
          unreachable_only: unreachableOnly || undefined,
        },
        { signal },
      ),
    { deps: [page.limit, page.offset, debouncedSearch, unreachableOnly] },
  );

  const rows = query.data?.items || [];

  const columns = [
    {
      key: 'name',
      header: 'Contact',
      render: (row) => (
        <div className="min-w-0">
          <p className="truncate font-medium">
            {[row.first_name, row.last_name].filter(Boolean).join(' ') || 'Unnamed'}
          </p>
          <p className="truncate text-xs text-muted-foreground">{row.external_id}</p>
        </div>
      ),
    },
    {
      key: 'phone',
      header: 'Phone',
      render: (row) =>
        row.phone_e164 ? (
          <div>
            <p className="tabular-nums">{formatPhone(row.phone_e164)}</p>
            <p className="text-xs text-muted-foreground">
              {row.phone_country} · {row.phone_type?.replace(/_/g, ' ')}
            </p>
          </div>
        ) : (
          // Shown rather than hidden: a contact the dialer will skip is work
          // the operator needs to see and fix.
          <div className="flex items-start gap-1.5">
            <AlertTriangle
              className="mt-0.5 h-3.5 w-3.5 shrink-0 text-amber-600 dark:text-amber-400"
              aria-hidden
            />
            <div className="min-w-0">
              <p className="text-xs font-medium text-amber-700 dark:text-amber-400">
                Cannot be called
              </p>
              <p className="truncate text-xs text-muted-foreground" title={row.unreachable_reason}>
                {row.phone_raw || 'No number'}
              </p>
            </div>
          </div>
        ),
    },
    { key: 'email', header: 'Email', render: (row) => row.email || '—' },
    {
      key: 'source',
      header: 'Source',
      render: (row) => <Badge>{row.source}</Badge>,
    },
    {
      key: 'last_contacted_at',
      header: 'Last called',
      render: (row) => (
        <span className="text-xs text-muted-foreground">
          {row.last_contacted_at ? formatDateTime(row.last_contacted_at) : 'Never'}
        </span>
      ),
    },
    ...(hasRole('admin')
      ? [
          {
            key: 'actions',
            header: '',
            align: 'right',
            render: (row) => <DeleteContactButton contact={row} onDeleted={query.refetch} />,
          },
        ]
      : []),
  ];

  return (
    <>
      <PageHeader
        title="Contacts"
        description="People your campaigns can call."
        actions={
          <>
            <Button variant="outline" onClick={() => setImportOpen(true)}>
              <Upload className="h-4 w-4" aria-hidden /> Import
            </Button>
            <Button onClick={() => setCreateOpen(true)}>
              <Plus className="h-4 w-4" aria-hidden /> Add contact
            </Button>
          </>
        }
      />

      <Card>
        <CardHeader
          title={query.data ? `${formatNumber(query.data.total)} contacts` : 'Contacts'}
          actions={
            <div className="flex w-full min-w-0 flex-wrap items-center gap-2 sm:w-auto">
              <div className="relative w-full sm:w-64">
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
                  placeholder="Search name, phone or reference"
                  aria-label="Search contacts"
                  className="w-full pl-9"
                />
              </div>
              <Button
                variant={unreachableOnly ? 'primary' : 'outline'}
                size="sm"
                onClick={() => {
                  setSearchParams(unreachableOnly ? {} : { unreachable: '1' });
                  page.reset();
                }}
              >
                Cannot be called
              </Button>
            </div>
          }
        />

        {query.error ? (
          <div className="p-4">
            <ErrorState error={query.error} onRetry={query.refetch} />
          </div>
        ) : query.isInitialLoad ? (
          <Spinner label="Loading contacts" />
        ) : (
          <>
            <DataTable
              columns={columns}
              rows={rows}
              onRowClick={setEditing}
              emptyState={
                <EmptyState
                  icon={Users}
                  title={
                    debouncedSearch || unreachableOnly
                      ? 'No contacts match that filter'
                      : 'No contacts yet'
                  }
                  description={
                    debouncedSearch || unreachableOnly
                      ? 'Try a different search, or clear the filter.'
                      : 'Import a spreadsheet to get started. Every row that cannot be used is reported back with the reason.'
                  }
                  action={
                    !debouncedSearch &&
                    !unreachableOnly && (
                      <Button onClick={() => setImportOpen(true)}>
                        <Upload className="h-4 w-4" aria-hidden /> Import contacts
                      </Button>
                    )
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

      <ImportDialog
        open={importOpen}
        onClose={() => setImportOpen(false)}
        onImported={query.refetch}
      />
      <CreateContactDialog
        open={createOpen}
        onClose={() => setCreateOpen(false)}
        onCreated={query.refetch}
      />
      <EditContactDialog
        contact={editing}
        onClose={() => setEditing(null)}
        onSaved={query.refetch}
      />
    </>
  );
}

const CONTACT_TABS = [
  { key: 'details', label: 'Details' },
  { key: 'history', label: 'History' },
  { key: 'notes', label: 'Notes' },
];

function EditContactDialog({ contact, onClose, onSaved }) {
  const [tab, setTab] = useState('details');
  // The form holds only what the operator has typed; untouched fields are not
  // sent, so an edit to a name cannot re-parse (and re-classify) the phone.
  const [form, setForm] = useState({});
  const [result, setResult] = useState(null);

  const { mutate, isPending, error, reset } = useMutation(
    () =>
      contactsApi.update(contact.id, {
        ...form,
        country: form.country || undefined,
      }),
    {
      onSuccess: (saved) => {
        setResult(saved);
        onSaved();
      },
    },
  );

  const close = () => {
    setForm({});
    setResult(null);
    reset();
    onClose();
  };

  if (!contact) return null;
  const value = (key) => (key in form ? form[key] : contact[key] ?? '');
  const changed = Object.keys(form).length > 0;

  return (
    <Dialog
      open={Boolean(contact)}
      onClose={close}
      size="lg"
      title={`${contact.first_name} ${contact.last_name}`.trim() || 'Edit contact'}
      description={contact.external_id}
      footer={
        tab !== 'details' ? (
          <Button variant="outline" onClick={close}>
            Close
          </Button>
        ) : result ? (
          <Button onClick={close}>Done</Button>
        ) : (
          <>
            <Button variant="outline" onClick={close}>
              Cancel
            </Button>
            <Button
              isPending={isPending}
              disabled={!changed}
              onClick={() => mutate().catch(() => {})}
            >
              Save changes
            </Button>
          </>
        )
      }
    >
      {contact.phone_e164 && isModuleEnabled('human_calling') && (
        <Button
          as={Link}
          to={`/dialer?to=${encodeURIComponent(contact.phone_e164)}&contact=${contact.id}`}
          variant="outline"
          size="sm"
          className="mb-4"
        >
          <PhoneOutgoing className="h-4 w-4" aria-hidden /> Call {formatPhone(contact.phone_e164)} yourself
        </Button>
      )}

      <div className="mb-4 flex gap-1 border-b border-border" role="tablist">
        {CONTACT_TABS.map((item) => (
          <button
            key={item.key}
            type="button"
            role="tab"
            aria-selected={tab === item.key}
            onClick={() => setTab(item.key)}
            className={cn(
              '-mb-px border-b-2 px-3 py-2 text-sm transition-colors',
              tab === item.key
                ? 'border-primary font-medium text-foreground'
                : 'border-transparent text-muted-foreground hover:text-foreground',
            )}
          >
            {item.label}
          </button>
        ))}
      </div>

      {tab === 'history' ? (
        <ContactHistory contactId={contact.id} />
      ) : tab === 'notes' ? (
        <ContactNotes contactId={contact.id} />
      ) : result ? (
        <div className="space-y-3 text-sm">
          <p className="font-medium">Contact updated.</p>
          {result.phone_e164 ? (
            <p className="text-muted-foreground">
              Their number reads as{' '}
              <span className="font-medium tabular-nums text-foreground">
                {formatPhone(result.phone_e164)}
              </span>{' '}
              ({result.phone_country}).
            </p>
          ) : (
            <p className="text-amber-700 dark:text-amber-400">{result.unreachable_reason}</p>
          )}
        </div>
      ) : (
        <div className="space-y-4">
          <ErrorState error={error} />
          <div className="grid gap-4 sm:grid-cols-2">
            <Field label="First name" required>
              <Input
                required
                value={value('first_name')}
                onChange={(event) => setForm({ ...form, first_name: event.target.value })}
              />
            </Field>
            <Field label="Last name">
              <Input
                value={value('last_name')}
                onChange={(event) => setForm({ ...form, last_name: event.target.value })}
              />
            </Field>
          </div>
          <Field
            label="Phone"
            hint={
              contact.phone_e164
                ? `Currently ${formatPhone(contact.phone_e164)}`
                : 'This contact cannot be dialled until the number is corrected.'
            }
          >
            <Input
              value={'phone' in form ? form.phone : contact.phone_raw}
              onChange={(event) => setForm({ ...form, phone: event.target.value })}
            />
          </Field>
          {'phone' in form && (
            <Field label="Country" hint="Only needed for a number written in local format.">
              <Select
                value={form.country || ''}
                onChange={(event) => setForm({ ...form, country: event.target.value })}
              >
                {COUNTRY_OPTIONS.map((option) => (
                  <option key={option.code} value={option.code}>
                    {option.label}
                  </option>
                ))}
              </Select>
            </Field>
          )}
          <Field label="Email">
            <Input
              type="email"
              value={value('email')}
              onChange={(event) => setForm({ ...form, email: event.target.value })}
            />
          </Field>
          <Field label="Timezone" hint="Where the contact is. Calls are timed to it.">
            <Input
              value={value('timezone')}
              placeholder="Australia/Sydney"
              onChange={(event) => setForm({ ...form, timezone: event.target.value })}
            />
          </Field>
        </div>
      )}
    </Dialog>
  );
}

function DeleteContactButton({ contact, onDeleted }) {
  const [confirming, setConfirming] = useState(false);
  const { mutate, isPending, error } = useMutation(() => contactsApi.remove(contact.id), {
    onSuccess: () => {
      setConfirming(false);
      onDeleted();
    },
  });

  return (
    <>
      <Button
        variant="ghost"
        size="sm"
        onClick={(event) => {
          event.stopPropagation();
          setConfirming(true);
        }}
        aria-label={`Erase ${contact.first_name}`}
      >
        <Trash2 className="h-4 w-4 text-muted-foreground" aria-hidden />
      </Button>

      <Dialog
        open={confirming}
        onClose={() => setConfirming(false)}
        title="Erase this contact?"
        description="This cannot be undone."
        footer={
          <>
            <Button variant="outline" onClick={() => setConfirming(false)}>
              Cancel
            </Button>
            <Button variant="danger" isPending={isPending} onClick={() => mutate().catch(() => {})}>
              Erase contact
            </Button>
          </>
        }
      >
        <ErrorState error={error} />
        <p className="text-sm text-muted-foreground">
          {[contact.first_name, contact.last_name].filter(Boolean).join(' ')} will be
          removed. Their call records are kept for billing and caller-ID reputation, but
          the recordings, transcripts and phone number are erased from them.
        </p>
      </Dialog>
    </>
  );
}

function ImportDialog({ open, onClose, onImported }) {
  const fileRef = useRef(null);
  const [file, setFile] = useState(null);
  const [country, setCountry] = useState('');
  const [report, setReport] = useState(null);

  const { mutate, isPending, error, reset } = useMutation(
    () => contactsApi.import(file, country || undefined),
    {
      onSuccess: (result) => {
        setReport(result);
        onImported();
      },
    },
  );

  const close = () => {
    setFile(null);
    setReport(null);
    reset();
    onClose();
  };

  return (
    <Dialog
      open={open}
      onClose={close}
      title="Import contacts"
      description="CSV or Excel. Columns are matched by name."
      footer={
        report ? (
          <Button onClick={close}>Done</Button>
        ) : (
          <>
            <Button variant="outline" onClick={close}>
              Cancel
            </Button>
            <Button
              isPending={isPending}
              disabled={!file}
              onClick={() => mutate().catch(() => {})}
            >
              Import
            </Button>
          </>
        )
      }
    >
      {report ? (
        <ImportReport report={report} />
      ) : (
        <div className="space-y-4">
          <ErrorState error={error} />

          <Field
            label="File"
            required
            hint="Needs a first name and a phone number column. Customer ID, last name, email, address and timezone are used when present."
          >
            <input
              ref={fileRef}
              type="file"
              accept=".csv,.xlsx,.xls"
              onChange={(event) => setFile(event.target.files?.[0] || null)}
              className="block w-full text-sm file:mr-3 file:rounded-lg file:border-0 file:bg-secondary file:px-3 file:py-2 file:text-sm file:font-medium"
            />
          </Field>

          <Field
            label="Country for local-format numbers"
            hint="Numbers written as 0491 570 156 need a country. Numbers already in +61… format ignore this."
          >
            <Select value={country} onChange={(event) => setCountry(event.target.value)}>
              {COUNTRY_OPTIONS.map((option) => (
                <option key={option.code} value={option.code}>
                  {option.label}
                </option>
              ))}
            </Select>
          </Field>
        </div>
      )}
    </Dialog>
  );
}

/** Shows exactly which rows could not be used and why. */
function ImportReport({ report }) {
  return (
    <div className="space-y-4">
      <div className="grid grid-cols-3 gap-3 text-center">
        <div className="rounded-xl bg-muted p-3">
          <p className="text-lg font-semibold tabular-nums">{formatNumber(report.imported)}</p>
          <p className="text-xs text-muted-foreground">Added</p>
        </div>
        <div className="rounded-xl bg-muted p-3">
          <p className="text-lg font-semibold tabular-nums">{formatNumber(report.updated)}</p>
          <p className="text-xs text-muted-foreground">Updated</p>
        </div>
        <div className="rounded-xl bg-muted p-3">
          <p className="text-lg font-semibold tabular-nums">{formatNumber(report.skipped)}</p>
          <p className="text-xs text-muted-foreground">Skipped</p>
        </div>
      </div>

      {report.unreachable > 0 && (
        <div className="rounded-xl border border-amber-500/30 bg-amber-500/5 p-3 text-sm">
          <p className="font-medium text-amber-700 dark:text-amber-400">
            {formatNumber(report.unreachable)} contact
            {report.unreachable === 1 ? '' : 's'} imported but cannot be called
          </p>
          <p className="mt-1 text-xs text-muted-foreground">
            They are saved so you can correct them. Campaigns will skip them until their
            number can be read.
          </p>
        </div>
      )}

      {report.problems?.length > 0 && (
        <div>
          <p className="mb-2 text-xs font-medium uppercase tracking-wide text-muted-foreground">
            Rows needing attention
          </p>
          <ul className="max-h-56 space-y-1.5 overflow-y-auto text-xs">
            {report.problems.map((problem) => (
              <li
                key={`${problem.row}-${problem.external_id}`}
                className="rounded-lg bg-muted px-3 py-2"
              >
                <span className="font-medium">Row {problem.row}</span>
                {problem.external_id && (
                  <span className="text-muted-foreground"> · {problem.external_id}</span>
                )}
                <p className="mt-0.5 text-muted-foreground">{problem.error}</p>
              </li>
            ))}
          </ul>
          {report.problems_truncated > 0 && (
            <p className="mt-2 text-xs text-muted-foreground">
              And {formatNumber(report.problems_truncated)} more.
            </p>
          )}
        </div>
      )}
    </div>
  );
}

function CreateContactDialog({ open, onClose, onCreated }) {
  const [form, setForm] = useState({ first_name: '', last_name: '', phone: '', email: '', country: '' });
  const [result, setResult] = useState(null);

  const { mutate, isPending, error, reset } = useMutation(
    () =>
      contactsApi.create({
        ...form,
        country: form.country || undefined,
        email: form.email || undefined,
      }),
    {
      onSuccess: (created) => {
        setResult(created);
        onCreated();
      },
    },
  );

  const close = () => {
    setForm({ first_name: '', last_name: '', phone: '', email: '', country: '' });
    setResult(null);
    reset();
    onClose();
  };

  return (
    <Dialog
      open={open}
      onClose={close}
      title="Add a contact"
      footer={
        result ? (
          <Button onClick={close}>Done</Button>
        ) : (
          <>
            <Button variant="outline" onClick={close}>
              Cancel
            </Button>
            <Button isPending={isPending} onClick={() => mutate().catch(() => {})}>
              Add contact
            </Button>
          </>
        )
      }
    >
      {result ? (
        <div className="space-y-3 text-sm">
          <p className="font-medium">Contact added.</p>
          {result.phone_e164 ? (
            <p className="text-muted-foreground">
              Their number reads as{' '}
              <span className="font-medium tabular-nums text-foreground">
                {formatPhone(result.phone_e164)}
              </span>{' '}
              ({result.phone_country}).
            </p>
          ) : (
            <p className="text-amber-700 dark:text-amber-400">{result.unreachable_reason}</p>
          )}
        </div>
      ) : (
        <div className="space-y-4">
          <ErrorState error={error} />
          <div className="grid gap-4 sm:grid-cols-2">
            <Field label="First name" required>
              <Input
                required
                value={form.first_name}
                onChange={(event) => setForm({ ...form, first_name: event.target.value })}
              />
            </Field>
            <Field label="Last name">
              <Input
                value={form.last_name}
                onChange={(event) => setForm({ ...form, last_name: event.target.value })}
              />
            </Field>
          </div>
          <Field label="Phone" required hint="International format is safest: +61 491 570 156">
            <Input
              required
              value={form.phone}
              onChange={(event) => setForm({ ...form, phone: event.target.value })}
            />
          </Field>
          <Field label="Country" hint="Only needed for a number written in local format.">
            <Select
              value={form.country}
              onChange={(event) => setForm({ ...form, country: event.target.value })}
            >
              {COUNTRY_OPTIONS.map((option) => (
                <option key={option.code} value={option.code}>
                  {option.label}
                </option>
              ))}
            </Select>
          </Field>
          <Field label="Email">
            <Input
              type="email"
              value={form.email}
              onChange={(event) => setForm({ ...form, email: event.target.value })}
            />
          </Field>
        </div>
      )}
    </Dialog>
  );
}
