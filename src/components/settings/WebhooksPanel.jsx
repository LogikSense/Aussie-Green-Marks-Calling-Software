import React, { useState } from 'react';
import { RefreshCw, Send } from 'lucide-react';
import { settings as settingsApi } from '../../api/endpoints';
import { useMutation, usePagination, useQuery } from '../../hooks/useApi';
import {
  DELIVERY_STATUS_LABELS,
  DELIVERY_STATUS_TONES,
  formatDateTime,
  formatRelative,
  labelFor,
} from '../../lib/format';
import { Badge, Button, DataTable, ErrorState, Field, Pagination, Spinner } from '../ui';

/**
 * Which events an organisation hears about, and whether they arrived.
 *
 * The picker is the server's catalogue, not a list kept here: an event added
 * to the platform appears without this file changing. The delivery log is
 * the truth about what happened — every attempt, its answer, and a way to
 * send it again once the endpoint is fixed.
 */

export function WebhookEventPicker({ value, onChange, disabled }) {
  const catalogue = useQuery(({ signal }) => settingsApi.webhookEvents({ signal }));
  const all = catalogue.data || [];
  // null means "everything", which is also what a never-configured
  // organisation gets; an explicit list means exactly those.
  const everything = value == null;
  const chosen = new Set(value || []);

  if (catalogue.error) return <ErrorState error={catalogue.error} onRetry={catalogue.refetch} />;
  if (catalogue.isInitialLoad) return <Spinner label="Loading events" />;

  return (
    <Field label="Events to send" hint="Untick to stop receiving an event. Everything is sent until you choose.">
      <div className="space-y-1.5">
        {all.map((item) => (
          <label key={item.event} className="flex items-start gap-2 text-sm">
            <input
              type="checkbox"
              className="mt-0.5 h-4 w-4 rounded border-border"
              disabled={disabled}
              checked={everything || chosen.has(item.event)}
              onChange={(event) => {
                const next = new Set(everything ? all.map((i) => i.event) : chosen);
                if (event.target.checked) next.add(item.event);
                else next.delete(item.event);
                onChange([...next]);
              }}
            />
            <span>
              <span className="font-mono text-xs">{item.event}</span>
              <span className="block text-xs text-muted-foreground">{item.description}</span>
            </span>
          </label>
        ))}
      </div>
    </Field>
  );
}

export function WebhookDeliveries({ canEdit }) {
  const page = usePagination(20);
  const [status, setStatus] = useState('');
  const query = useQuery(
    ({ signal }) =>
      settingsApi.webhookDeliveries(
        { limit: page.limit, offset: page.offset, status: status || undefined },
        { signal },
      ),
    { deps: [page.limit, page.offset, status], pollMs: 15_000 },
  );
  const redeliver = useMutation((id) => settingsApi.redeliverWebhook(id), { onSuccess: query.refetch });
  const test = useMutation(() => settingsApi.testWebhook(), { onSuccess: query.refetch });

  const rows = query.data?.items || [];

  return (
    <div className="space-y-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex gap-1">
          {['', 'pending', 'delivered', 'failed'].map((item) => (
            <Button
              key={item || 'all'}
              type="button"
              size="sm"
              variant={status === item ? 'primary' : 'outline'}
              onClick={() => {
                setStatus(item);
                page.reset();
              }}
            >
              {item ? labelFor(DELIVERY_STATUS_LABELS, item) : 'All'}
            </Button>
          ))}
        </div>
        {canEdit && (
          <Button type="button" size="sm" variant="outline" isPending={test.isPending} onClick={() => test.mutate().catch(() => {})}>
            <Send className="h-4 w-4" aria-hidden /> Send a test event
          </Button>
        )}
      </div>

      <ErrorState error={redeliver.error || test.error || query.error} />

      {test.data && (
        <p className={test.data.delivered ? 'text-sm text-emerald-600 dark:text-emerald-400' : 'text-sm text-destructive'}>
          {test.data.delivered
            ? `Delivered — the endpoint answered ${test.data.status_code}.`
            : test.data.error || `The endpoint answered ${test.data.status_code}.`}
        </p>
      )}

      {query.isInitialLoad ? (
        <Spinner label="Loading deliveries" />
      ) : (
        <>
          <DataTable
            columns={[
              {
                key: 'event',
                header: 'Event',
                render: (row) => (
                  <div className="min-w-0">
                    <p className="font-mono text-xs">{row.event}</p>
                    <p className="text-xs text-muted-foreground" title={formatDateTime(row.created_at)}>
                      {formatRelative(row.created_at)}
                    </p>
                  </div>
                ),
              },
              {
                key: 'status',
                header: 'Status',
                render: (row) => (
                  <div className="min-w-0">
                    <Badge tone={DELIVERY_STATUS_TONES[row.status] || 'neutral'}>
                      {labelFor(DELIVERY_STATUS_LABELS, row.status)}
                    </Badge>
                    <p className="mt-0.5 text-xs text-muted-foreground">
                      {row.attempts} attempt{row.attempts === 1 ? '' : 's'}
                      {row.last_status_code != null ? ` · last answer ${row.last_status_code}` : ''}
                    </p>
                    {row.last_error && (
                      <p className="mt-0.5 truncate text-xs text-destructive" title={row.last_error}>
                        {row.last_error}
                      </p>
                    )}
                  </div>
                ),
              },
              {
                key: 'actions',
                header: '',
                render: (row) =>
                  canEdit && row.status !== 'pending' ? (
                    <Button
                      type="button"
                      size="sm"
                      variant="ghost"
                      isPending={redeliver.isPending}
                      onClick={() => redeliver.mutate(row.id).catch(() => {})}
                      aria-label={`Send ${row.event} again`}
                    >
                      <RefreshCw className="h-4 w-4" aria-hidden /> Send again
                    </Button>
                  ) : null,
              },
            ]}
            rows={rows}
            emptyState={
              <p className="p-4 text-sm text-muted-foreground">
                {status ? 'No deliveries with that status.' : 'Nothing has been sent yet.'}
              </p>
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
    </div>
  );
}
