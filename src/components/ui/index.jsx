import React from 'react';
import { AlertCircle, ChevronLeft, ChevronRight, Info, Loader2 } from 'lucide-react';
import { cn } from '../../lib/utils';

/**
 * Shared interface primitives.
 *
 * One implementation each of the things every screen needs. Previously each
 * page wrote its own table markup, its own "no results" block and its own
 * error banner, which is why the same states looked different depending on
 * where you hit them — and why several screens had no error state at all.
 */

// ------------------------------------------------------------------ surfaces
export function Card({ className, children, ...props }) {
  return (
    <div
      className={cn(
        'min-w-0 max-w-full bg-card text-card-foreground rounded-2xl border border-border shadow-sm',
        className,
      )}
      {...props}
    >
      {children}
    </div>
  );
}

export function CardHeader({ title, description, actions, className }) {
  return (
    <div
      className={cn(
        'flex flex-col gap-3 border-b border-border px-4 py-4 sm:flex-row sm:flex-wrap sm:items-start sm:justify-between sm:px-6',
        className,
      )}
    >
      <div className="min-w-0">
        <h2 className="text-base font-semibold tracking-tight">{title}</h2>
        {description && (
          <p className="mt-1 text-sm text-muted-foreground">{description}</p>
        )}
      </div>
      {actions && (
        <div className="flex w-full min-w-0 flex-wrap items-center gap-2 sm:w-auto sm:max-w-full [&>*]:min-w-0 [&>*]:max-w-full">
          {actions}
        </div>
      )}
    </div>
  );
}

export function PageHeader({ title, description, actions }) {
  return (
    <div className="flex flex-col gap-3 sm:flex-row sm:flex-wrap sm:items-end sm:justify-between">
      <div className="min-w-0">
        <h1 className="text-xl font-bold tracking-tight sm:text-2xl">{title}</h1>
        {description && (
          <p className="mt-1 text-sm text-muted-foreground">{description}</p>
        )}
      </div>
      {actions && (
        <div className="flex w-full min-w-0 flex-wrap items-center gap-2 sm:w-auto [&>*]:min-w-0">
          {actions}
        </div>
      )}
    </div>
  );
}

// ------------------------------------------------------------------ controls
const BUTTON_VARIANTS = {
  primary: 'bg-primary text-primary-foreground hover:bg-primary/90',
  secondary: 'bg-secondary text-secondary-foreground hover:bg-secondary/80',
  outline: 'border border-border bg-transparent hover:bg-accent',
  ghost: 'bg-transparent hover:bg-accent',
  danger: 'bg-destructive text-destructive-foreground hover:bg-destructive/90',
};

const BUTTON_SIZES = {
  sm: 'h-8 px-3 text-xs',
  md: 'h-10 px-4 text-sm',
  lg: 'h-11 px-6 text-sm',
};

/**
 * A button, or a link that looks like one.
 *
 * `as` exists so navigation renders a real anchor: an anchor nested inside a
 * button is invalid markup, and a button that navigates cannot be opened in a
 * new tab or middle-clicked.
 */
export function Button({
  as: Component = 'button',
  variant = 'primary',
  size = 'md',
  isPending = false,
  disabled,
  className,
  children,
  ...props
}) {
  const isNative = Component === 'button';
  const isDisabled = disabled || isPending;

  return (
    <Component
      // Prevented while pending, so a slow action cannot be submitted twice —
      // which for a dial button means two calls to the same person.
      {...(isNative ? { disabled: isDisabled } : { 'aria-disabled': isDisabled || undefined })}
      className={cn(
        'inline-flex items-center justify-center gap-2 rounded-xl font-medium transition-colors',
        'focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2',
        'disabled:pointer-events-none disabled:opacity-50',
        isDisabled && !isNative && 'pointer-events-none opacity-50',
        BUTTON_VARIANTS[variant],
        BUTTON_SIZES[size],
        className,
      )}
      {...props}
    >
      {isPending && <Loader2 className="h-4 w-4 animate-spin" aria-hidden />}
      {children}
    </Component>
  );
}

export function Field({ label, hint, error, required, children, className }) {
  return (
    <label className={cn('block space-y-1.5', className)}>
      <span className="text-sm font-medium">
        {label}
        {required && <span className="ml-0.5 text-destructive">*</span>}
      </span>
      {children}
      {error ? (
        <span className="block text-xs font-medium text-destructive">{error}</span>
      ) : (
        hint && <span className="block text-xs text-muted-foreground">{hint}</span>
      )}
    </label>
  );
}

/**
 * A titled group of controls — several buttons, a row of selects.
 *
 * Not a `Field`: `Field` is a `<label>`, and a label names its first labelable
 * descendant, so a button inside one is announced by the field's title rather
 * than its own text. Screen readers and the tests both heard "Saved
 * destinations" for a button that said "Sales team". A `<fieldset>` with a
 * legend groups without renaming.
 */
export function FieldGroup({ label, hint, children, className }) {
  return (
    <fieldset className={cn('space-y-1.5 border-0 p-0', className)}>
      <legend className="text-sm font-medium">{label}</legend>
      {children}
      {hint && <span className="block text-xs text-muted-foreground">{hint}</span>}
    </fieldset>
  );
}

export const inputClass = cn(
  'w-full rounded-xl border border-border bg-background px-3 py-2 text-sm',
  'placeholder:text-muted-foreground',
  'focus:border-primary focus:outline-none focus:ring-2 focus:ring-ring/30',
  'disabled:cursor-not-allowed disabled:opacity-60',
);

export function Input({ className, ...props }) {
  return <input className={cn(inputClass, className)} {...props} />;
}

export function Select({ className, children, ...props }) {
  return (
    <select className={cn(inputClass, 'pr-8', className)} {...props}>
      {children}
    </select>
  );
}

export const Textarea = React.forwardRef(function Textarea({ className, ...props }, ref) {
  return <textarea ref={ref} className={cn(inputClass, 'min-h-[96px]', className)} {...props} />;
});

export function Toggle({ checked, onChange, label, description, disabled }) {
  return (
    <div className="flex items-start justify-between gap-4">
      <div className="min-w-0">
        <p className="text-sm font-medium">{label}</p>
        {description && <p className="text-xs text-muted-foreground">{description}</p>}
      </div>
      <button
        type="button"
        role="switch"
        aria-checked={checked}
        aria-label={label}
        disabled={disabled}
        onClick={() => onChange(!checked)}
        className={cn(
          'relative h-6 w-11 shrink-0 rounded-full transition-colors disabled:opacity-50',
          'focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2',
          checked ? 'bg-primary' : 'bg-muted',
        )}
      >
        <span
          className={cn(
            'absolute top-0.5 h-5 w-5 rounded-full bg-white shadow transition-transform',
            checked ? 'translate-x-[22px]' : 'translate-x-0.5',
          )}
        />
      </button>
    </div>
  );
}

// -------------------------------------------------------------------- status
const BADGE_TONES = {
  neutral: 'bg-muted text-muted-foreground',
  positive: 'bg-emerald-500/10 text-emerald-600 dark:text-emerald-400',
  caution: 'bg-amber-500/10 text-amber-600 dark:text-amber-400',
  critical: 'bg-destructive/10 text-destructive',
  info: 'bg-primary/10 text-primary',
};

export function Badge({ tone = 'neutral', className, children }) {
  return (
    <span
      className={cn(
        'inline-flex max-w-full items-center gap-1 whitespace-normal break-words rounded-full px-2 py-0.5 text-left text-xs font-medium',
        BADGE_TONES[tone],
        className,
      )}
    >
      {children}
    </span>
  );
}

export function Spinner({ label = 'Loading', className }) {
  return (
    <div className={cn('flex items-center justify-center gap-2 py-12', className)}>
      <Loader2 className="h-5 w-5 animate-spin text-muted-foreground" aria-hidden />
      <span className="text-sm text-muted-foreground">{label}…</span>
    </div>
  );
}

/**
 * Error display.
 *
 * Shows the message the API wrote for the user. Where the server supplied a
 * support reference, it is shown too — that is the string that joins this
 * screen to the server log entry.
 */
export function ErrorState({ error, onRetry, className }) {
  if (!error) return null;
  const isConfiguration = error.isNotConfigured;

  return (
    <div
      role="alert"
      className={cn(
        'flex items-start gap-3 rounded-2xl border p-4 text-sm',
        isConfiguration
          ? 'border-amber-500/30 bg-amber-500/5 text-amber-700 dark:text-amber-400'
          : 'border-destructive/30 bg-destructive/5 text-destructive',
        className,
      )}
    >
      {isConfiguration ? (
        <Info className="mt-0.5 h-4 w-4 shrink-0" aria-hidden />
      ) : (
        <AlertCircle className="mt-0.5 h-4 w-4 shrink-0" aria-hidden />
      )}
      <div className="min-w-0 flex-1">
        <p className="font-medium">{error.message}</p>
        {Array.isArray(error.details?.fields) && error.details.fields.length > 0 && (
          <ul className="mt-1 list-disc space-y-0.5 pl-4 text-xs">
            {error.details.fields.map(({ field, message }) => (
              <li key={`${field}:${message}`}>
                {field ? <span className="font-medium">{field}: </span> : null}
                {message}
              </li>
            ))}
          </ul>
        )}
        {error.reference && (
          <p className="mt-1 text-xs opacity-80">
            Reference <code className="font-mono">{error.reference}</code>
          </p>
        )}
      </div>
      {onRetry && (
        <Button variant="outline" size="sm" onClick={onRetry}>
          Try again
        </Button>
      )}
    </div>
  );
}

export function EmptyState({ icon: Icon, title, description, action, className }) {
  return (
    <div
      className={cn(
        'flex flex-col items-center justify-center gap-3 px-6 py-16 text-center',
        className,
      )}
    >
      {Icon && (
        <div className="flex h-12 w-12 items-center justify-center rounded-2xl bg-muted">
          <Icon className="h-6 w-6 text-muted-foreground" aria-hidden />
        </div>
      )}
      <div>
        <p className="font-medium">{title}</p>
        {description && (
          <p className="mx-auto mt-1 max-w-sm text-sm text-muted-foreground">{description}</p>
        )}
      </div>
      {action}
    </div>
  );
}

// --------------------------------------------------------------------- table
const NARROW_TABLE = '(max-width: 1023px)';

function useNarrowTable() {
  const [narrow, setNarrow] = React.useState(() => {
    if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') return false;
    return window.matchMedia(NARROW_TABLE).matches;
  });

  React.useEffect(() => {
    if (typeof window.matchMedia !== 'function') return undefined;
    const query = window.matchMedia(NARROW_TABLE);
    const apply = () => setNarrow(query.matches);
    apply();
    query.addEventListener('change', apply);
    return () => query.removeEventListener('change', apply);
  }, []);

  return narrow;
}

function cellValue(column, row) {
  return column.render ? column.render(row) : row[column.key];
}

export function DataTable({ columns, rows, keyField = 'id', onRowClick, emptyState }) {
  const narrow = useNarrowTable();
  if (!rows?.length) return emptyState || null;

  if (narrow) {
    const lead = columns.filter((column) => !column.header && column.align !== 'right');
    const body = columns.filter((column) => column.header);
    const trail = columns.filter((column) => !column.header && column.align === 'right');

    return (
      <ul className="divide-y divide-border">
        {rows.map((row) => (
          <li key={row[keyField]}>
            <div
              className={cn('space-y-3 px-4 py-4', onRowClick && 'cursor-pointer')}
              onClick={onRowClick ? () => onRowClick(row) : undefined}
            >
              {lead.length > 0 && (
                <div className="flex flex-wrap gap-1">
                  {lead.map((column) => (
                    <div key={column.key} className="min-w-0 max-w-full">
                      {cellValue(column, row)}
                    </div>
                  ))}
                </div>
              )}
              {body.map((column) => (
                <div key={column.key} className="flex flex-wrap items-start justify-between gap-x-3 gap-y-1">
                  <span className="text-xs font-medium uppercase tracking-wide text-muted-foreground">
                    {column.header}
                  </span>
                  <div className="min-w-0 max-w-full break-words text-right">{cellValue(column, row)}</div>
                </div>
              ))}
              {trail.length > 0 && (
                <div
                  className="flex flex-wrap justify-end gap-2"
                  onClick={(event) => event.stopPropagation()}
                >
                  {trail.map((column) => (
                    <div key={column.key}>{cellValue(column, row)}</div>
                  ))}
                </div>
              )}
            </div>
          </li>
        ))}
      </ul>
    );
  }

  return (
    <div className="max-w-full overflow-x-auto">
      <table className="w-full min-w-[36rem] text-left text-sm">
        <thead>
          <tr className="border-b border-border">
            {columns.map((column) => (
              <th
                key={column.key}
                scope="col"
                className={cn(
                  'px-3 py-3 text-xs font-medium uppercase tracking-wide text-muted-foreground sm:px-6',
                  column.align === 'right' && 'text-right',
                  column.className,
                )}
              >
                {column.header}
              </th>
            ))}
          </tr>
        </thead>
        <tbody className="divide-y divide-border">
          {rows.map((row) => (
            <tr
              key={row[keyField]}
              onClick={onRowClick ? () => onRowClick(row) : undefined}
              className={cn(
                'transition-colors',
                onRowClick && 'cursor-pointer hover:bg-accent/50',
              )}
            >
              {columns.map((column) => (
                <td
                  key={column.key}
                  className={cn(
                    'px-3 py-3 align-middle sm:px-6',
                    column.align === 'right' && 'text-right',
                    column.cellClassName,
                  )}
                >
                  {column.render ? column.render(row) : row[column.key]}
                </td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

export function Pagination({ total, limit, offset, onNext, onPrevious }) {
  if (!total) return null;

  const from = offset + 1;
  const to = Math.min(offset + limit, total);
  const hasPrevious = offset > 0;
  const hasNext = to < total;

  if (!hasPrevious && !hasNext) {
    return (
      <div className="border-t border-border px-4 py-3 text-xs text-muted-foreground sm:px-6">
        {total.toLocaleString()} {total === 1 ? 'result' : 'results'}
      </div>
    );
  }

  return (
    <div className="flex flex-col gap-3 border-t border-border px-4 py-3 sm:flex-row sm:items-center sm:justify-between sm:px-6">
      <p className="text-xs text-muted-foreground tabular-nums">
        {from.toLocaleString()}–{to.toLocaleString()} of {total.toLocaleString()}
      </p>
      <div className="flex gap-2">
        <Button variant="outline" size="sm" onClick={onPrevious} disabled={!hasPrevious}>
          <ChevronLeft className="h-4 w-4" aria-hidden /> Previous
        </Button>
        <Button variant="outline" size="sm" onClick={onNext} disabled={!hasNext}>
          Next <ChevronRight className="h-4 w-4" aria-hidden />
        </Button>
      </div>
    </div>
  );
}

// -------------------------------------------------------------------- dialog
export function Dialog({ open, onClose, title, description, children, footer, size = 'md' }) {
  React.useEffect(() => {
    if (!open) return undefined;
    const onKeyDown = (event) => {
      if (event.key === 'Escape') onClose();
    };
    document.addEventListener('keydown', onKeyDown);
    // Stops the page behind the dialog scrolling under it.
    const { overflow } = document.body.style;
    document.body.style.overflow = 'hidden';
    return () => {
      document.removeEventListener('keydown', onKeyDown);
      document.body.style.overflow = overflow;
    };
  }, [open, onClose]);

  if (!open) return null;

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center p-4">
      <div
        className="absolute inset-0 bg-background/80 backdrop-blur-sm"
        onClick={onClose}
        aria-hidden
      />
      <Card
        role="dialog"
        aria-modal="true"
        aria-label={title}
        className={cn(
          'relative z-10 flex max-h-[90vh] w-full flex-col overflow-hidden',
          size === 'lg' ? 'max-w-3xl' : 'max-w-lg',
        )}
      >
        <CardHeader title={title} description={description} />
        <div className="flex-1 overflow-y-auto px-4 py-4 sm:px-6">{children}</div>
        {footer && (
          <div className="flex flex-wrap justify-end gap-2 border-t border-border px-4 py-4 sm:px-6 [&>*]:min-w-0">
            {footer}
          </div>
        )}
      </Card>
    </div>
  );
}

// ------------------------------------------------------------------ metrics
/**
 * A single figure.
 *
 * `value` of `null` renders an em dash rather than a zero: "we have not
 * measured this" and "this is zero" are different statements, and the previous
 * dashboard showed them identically.
 */
export function Stat({ label, value, hint, tone = 'neutral' }) {
  const isUnknown = value === null || value === undefined;

  return (
    <Card className="p-5">
      <p className="text-xs font-medium uppercase tracking-wide text-muted-foreground">
        {label}
      </p>
      <p
        className={cn(
          'mt-2 break-words text-xl font-semibold tabular-nums sm:text-2xl',
          isUnknown && 'text-muted-foreground',
          tone === 'positive' && 'text-emerald-600 dark:text-emerald-400',
          tone === 'critical' && 'text-destructive',
        )}
      >
        {isUnknown ? '—' : value}
      </p>
      {hint && <p className="mt-1 text-xs text-muted-foreground">{hint}</p>}
    </Card>
  );
}
