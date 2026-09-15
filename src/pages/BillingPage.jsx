import React from 'react';
import { ArrowDownRight, ArrowUpRight, Info, Wallet } from 'lucide-react';
import { billing as billingApi } from '../api/endpoints';
import { usePagination, useQuery } from '../hooks/useApi';
import {
  Badge,
  Card,
  CardHeader,
  DataTable,
  EmptyState,
  ErrorState,
  PageHeader,
  Pagination,
  Spinner,
  Stat,
} from '../components/ui';
import { formatCurrency, formatDateTime, formatNumber } from '../lib/format';

/**
 * Billing.
 *
 * This screen previously displayed "Payments are processed securely via Stripe.
 * Your financial data never touches our servers", with PCI Compliant and
 * AES-256 SSL badges, above a top-up button that added credit with no payment
 * provider involved anywhere in the system.
 *
 * There is no payment integration yet, so this page does not claim one. It
 * shows the balance, what calling actually costs, and the usage ledger — and
 * says plainly how to add credit.
 */

const TRANSACTION_LABELS = {
  topup: 'Credit added',
  usage: 'Call',
  refund: 'Refund',
  adjustment: 'Adjustment',
};

const STATUS_TONES = {
  completed: 'positive',
  pending: 'caution',
  failed: 'critical',
  reversed: 'neutral',
};

const STATUS_LABELS = {
  completed: 'Charged',
  pending: 'Held',
  failed: 'Failed',
  reversed: 'Not charged',
};

export default function BillingPage() {
  const page = usePagination(25);

  const wallet = useQuery(({ signal }) => billingApi.wallet({ signal }));
  const transactions = useQuery(
    ({ signal }) =>
      billingApi.transactions({ limit: page.limit, offset: page.offset }, { signal }),
    { deps: [page.limit, page.offset] },
  );

  const balance = wallet.data;
  const isLow =
    balance && Number(balance.balance) < Number(balance.price_per_minute) * 20;

  return (
    <>
      <PageHeader title="Billing" description="Your calling balance and what it has been spent on." />

      <ErrorState error={wallet.error} onRetry={wallet.refetch} />

      {wallet.isInitialLoad ? (
        <Spinner label="Loading balance" />
      ) : (
        <>
          <div className="grid gap-4 sm:grid-cols-3">
            <Stat
              label="Balance"
              value={formatCurrency(balance?.balance, balance?.currency)}
              tone={isLow ? 'critical' : 'neutral'}
            />
            <Stat
              label="Rate"
              // From the server's configuration, not a number typed into the
              // page — the old screen said "$0.50 / call" regardless.
              value={`${formatCurrency(balance?.price_per_minute, balance?.currency)} / min`}
              hint="Charged on connected time, rounded up to the minute"
            />
            <Stat
              label="Roughly"
              value={
                balance?.estimated_minutes_remaining != null
                  ? `${formatNumber(balance.estimated_minutes_remaining)} min`
                  : null
              }
              hint="Of connected calling left"
            />
          </div>

          <Card className="flex items-start gap-3 p-4">
            <Info className="mt-0.5 h-4 w-4 shrink-0 text-muted-foreground" aria-hidden />
            <div className="text-sm">
              <p className="font-medium">How charging works</p>
              <ul className="mt-1 space-y-1 text-muted-foreground">
                <li>
                  Credit is held when a call is placed and settled when it ends, on the
                  call&rsquo;s real duration.
                </li>
                <li>
                  A call that never reached the recipient — no answer, busy, a carrier
                  failure — is not charged, and its hold is returned.
                </li>
                <li>
                  Campaigns pause on their own when the balance runs out, rather than
                  failing calls silently.
                </li>
              </ul>
            </div>
          </Card>

          {isLow && (
            <Card className="border-amber-500/30 bg-amber-500/5 p-4">
              <p className="text-sm font-medium text-amber-700 dark:text-amber-400">
                Your balance is low
              </p>
              <p className="mt-1 text-sm text-muted-foreground">
                Self-service top-up is not available yet. Contact your account manager to add
                credit, and campaigns will resume automatically once it lands.
              </p>
            </Card>
          )}

          <Card>
            <CardHeader
              title="Usage"
              description="Every charge, with the call it belongs to."
            />

            {transactions.error ? (
              <div className="p-4">
                <ErrorState error={transactions.error} onRetry={transactions.refetch} />
              </div>
            ) : transactions.isInitialLoad ? (
              <Spinner label="Loading usage" />
            ) : (
              <>
                <DataTable
                  columns={[
                    {
                      key: 'type',
                      header: 'Type',
                      render: (row) => (
                        <div className="flex items-center gap-2">
                          {Number(row.amount) >= 0 ? (
                            <ArrowUpRight
                              className="h-4 w-4 text-emerald-600 dark:text-emerald-400"
                              aria-hidden
                            />
                          ) : (
                            <ArrowDownRight className="h-4 w-4 text-muted-foreground" aria-hidden />
                          )}
                          <span>{TRANSACTION_LABELS[row.type] || row.type}</span>
                        </div>
                      ),
                    },
                    {
                      key: 'description',
                      header: 'Detail',
                      render: (row) => (
                        <span className="text-muted-foreground">{row.description || '—'}</span>
                      ),
                    },
                    {
                      key: 'status',
                      header: 'Status',
                      render: (row) => (
                        <Badge tone={STATUS_TONES[row.status] || 'neutral'}>
                          {STATUS_LABELS[row.status] || row.status}
                        </Badge>
                      ),
                    },
                    {
                      key: 'created_at',
                      header: 'When',
                      render: (row) => (
                        <span className="text-xs text-muted-foreground">
                          {formatDateTime(row.created_at)}
                        </span>
                      ),
                    },
                    {
                      key: 'amount',
                      header: 'Amount',
                      align: 'right',
                      render: (row) => (
                        <span
                          className={`tabular-nums font-medium ${
                            Number(row.amount) >= 0
                              ? 'text-emerald-600 dark:text-emerald-400'
                              : ''
                          }`}
                        >
                          {formatCurrency(row.amount, balance?.currency)}
                        </span>
                      ),
                    },
                  ]}
                  rows={transactions.data?.items || []}
                  emptyState={
                    <EmptyState
                      icon={Wallet}
                      title="Nothing charged yet"
                      description="Charges appear here once calls are placed."
                    />
                  }
                />
                <Pagination
                  total={transactions.data?.total || 0}
                  limit={page.limit}
                  offset={page.offset}
                  onNext={page.next}
                  onPrevious={page.previous}
                />
              </>
            )}
          </Card>
        </>
      )}
    </>
  );
}
