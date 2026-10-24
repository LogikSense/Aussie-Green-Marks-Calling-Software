import React from 'react';
import { Link } from 'react-router-dom';
import { processes as processesApi } from '../../api/endpoints';
import { useQuery } from '../../hooks/useApi';
import { Select } from '../ui';

/**
 * Choose a call process.
 *
 * One picker for every place an AI agent runs — a campaign, a single call, an
 * inbound number, the organisation default — so they all read the same list.
 * `emptyLabel` names what choosing nothing means in that place: "Use the
 * default process", or "None" where there is nothing to fall back to.
 */
export default function ProcessSelect({ value, onChange, emptyLabel, disabled = false, id, ariaLabel }) {
  const list = useQuery(({ signal }) => processesApi.list({ signal }));
  const items = list.data || [];

  return (
    <div className="space-y-1">
      <Select
        id={id}
        aria-label={ariaLabel || 'Call process'}
        value={value ?? ''}
        disabled={disabled || list.isInitialLoad}
        onChange={(event) => onChange(event.target.value ? Number(event.target.value) : null)}
      >
        <option value="">{emptyLabel}</option>
        {items.map((item) => (
          <option key={item.id} value={item.id}>
            {item.name}
            {item.vapi_status === 'error' ? ' — Vapi sync failed' : ''}
          </option>
        ))}
      </Select>
      {!list.isInitialLoad && items.length === 0 && (
        <p className="text-xs text-muted-foreground">
          No call processes yet.{' '}
          <Link to="/processes" className="font-medium underline">
            Create one
          </Link>
          .
        </p>
      )}
    </div>
  );
}
