import React, { useState } from 'react';
import { Link } from 'react-router-dom';
import { ArrowDownLeft, ArrowUpRight, FileText, MessageSquare, PhoneForwarded, Trash2 } from 'lucide-react';
import { contacts as contactsApi } from '../../api/endpoints';
import { useAuth } from '../../auth/AuthProvider';
import { useMutation, usePagination, useQuery } from '../../hooks/useApi';
import {
  CALL_DIRECTION_LABELS,
  OUTCOME_LABELS,
  OUTCOME_TONES,
  formatDateTime,
  formatRelative,
  formatTalkTime,
  labelFor,
} from '../../lib/format';
import { Badge, Button, EmptyState, ErrorState, Pagination, Spinner, Textarea } from '../ui';

/**
 * What has happened with a contact, and what people have written about them.
 *
 * The history is one list — calls, hand-offs and notes in time order — paged
 * by the server as one list, so page two is the next slice of the timeline
 * and not three lists stitched together. Notes are data about the customer,
 * never instruction to the agent; the server never puts them in a prompt.
 */

export function ContactHistory({ contactId }) {
  const page = usePagination(20);
  const query = useQuery(
    ({ signal }) =>
      contactsApi.history(contactId, { limit: page.limit, offset: page.offset }, { signal }),
    { deps: [contactId, page.limit, page.offset] },
  );

  if (query.error) return <ErrorState error={query.error} onRetry={query.refetch} />;
  if (query.isInitialLoad) return <Spinner label="Loading history" />;

  const items = query.data?.items || [];
  if (items.length === 0) {
    return (
      <EmptyState
        icon={FileText}
        title="Nothing yet"
        description="Calls, hand-offs and notes will appear here as they happen."
      />
    );
  }

  return (
    <div className="space-y-3">
      <ol className="space-y-2">
        {items.map((item) => (
          <li key={`${item.kind}-${item.call_id || item.note_id || item.at}`} className="flex gap-3 rounded-xl border border-border p-3 text-sm">
            <HistoryIcon item={item} />
            <div className="min-w-0 flex-1">
              <HistoryLine item={item} />
              <p className="mt-0.5 text-xs text-muted-foreground" title={formatDateTime(item.at)}>
                {formatRelative(item.at)}
              </p>
            </div>
          </li>
        ))}
      </ol>
      <Pagination
        total={query.data?.total || 0}
        limit={page.limit}
        offset={page.offset}
        onNext={page.next}
        onPrevious={page.previous}
      />
    </div>
  );
}

function HistoryIcon({ item }) {
  const className = 'mt-0.5 h-4 w-4 shrink-0 text-muted-foreground';
  if (item.kind === 'note') return <MessageSquare className={className} aria-hidden />;
  if (item.kind === 'handoff') return <PhoneForwarded className={className} aria-hidden />;
  return item.direction === 'inbound' ? (
    <ArrowDownLeft className={className} aria-hidden />
  ) : (
    <ArrowUpRight className={className} aria-hidden />
  );
}

function HistoryLine({ item }) {
  if (item.kind === 'note') {
    return (
      <>
        <p className="whitespace-pre-wrap">{item.body}</p>
        {item.author_name && <p className="text-xs text-muted-foreground">— {item.author_name}</p>}
      </>
    );
  }
  if (item.kind === 'handoff') {
    return (
      <p>
        {item.transfer_by_agent ? 'The agent handed the call' : 'A colleague transferred the call'} to{' '}
        <span className="font-medium">{item.transfer_target || 'a colleague'}</span>
        {item.transfer_type === 'warm' ? ' after a briefing' : ''}.
      </p>
    );
  }
  return (
    <div className="flex flex-wrap items-center gap-2">
      <span className="font-medium">{labelFor(CALL_DIRECTION_LABELS, item.direction)} call</span>
      {item.outcome ? (
        <Badge tone={OUTCOME_TONES[item.outcome] || 'neutral'}>{labelFor(OUTCOME_LABELS, item.outcome)}</Badge>
      ) : (
        <Badge>In progress</Badge>
      )}
      {item.duration_seconds != null && (
        <span className="text-xs text-muted-foreground tabular-nums">{formatTalkTime(item.duration_seconds)}</span>
      )}
      {item.has_transcript && <span className="text-xs text-muted-foreground">Transcript</span>}
      {item.has_recording && <span className="text-xs text-muted-foreground">Recording</span>}
      <Link to={`/calls/${item.call_id}`} className="text-xs font-medium text-primary underline">
        Open
      </Link>
      {item.summary && <p className="w-full text-xs text-muted-foreground">{item.summary}</p>}
    </div>
  );
}

export function ContactNotes({ contactId }) {
  const { user, hasRole } = useAuth();
  const [draft, setDraft] = useState('');
  const query = useQuery(
    ({ signal }) => contactsApi.notes(contactId, { limit: 50, offset: 0 }, { signal }),
    { deps: [contactId] },
  );
  const add = useMutation(() => contactsApi.addNote(contactId, draft), {
    onSuccess: () => {
      setDraft('');
      query.refetch();
    },
  });
  const remove = useMutation((noteId) => contactsApi.removeNote(contactId, noteId), {
    onSuccess: query.refetch,
  });

  const notes = query.data?.items || [];

  return (
    <div className="space-y-4">
      <ErrorState error={add.error || remove.error || query.error} />
      <form
        className="space-y-2"
        onSubmit={(event) => {
          event.preventDefault();
          if (draft.trim()) add.mutate().catch(() => {});
        }}
      >
        <Textarea
          value={draft}
          placeholder="Write a note about this contact"
          aria-label="New note"
          onChange={(event) => setDraft(event.target.value)}
        />
        <div className="flex justify-end">
          <Button type="submit" size="sm" isPending={add.isPending} disabled={!draft.trim()}>
            Add note
          </Button>
        </div>
      </form>

      {query.isInitialLoad ? (
        <Spinner label="Loading notes" />
      ) : notes.length === 0 ? (
        <p className="text-sm text-muted-foreground">No notes yet.</p>
      ) : (
        <ul className="space-y-2">
          {notes.map((note) => {
            const mine = note.author_user_id === user?.id;
            return (
              <li key={note.id} className="rounded-xl border border-border p-3 text-sm">
                <p className="whitespace-pre-wrap">{note.body}</p>
                <div className="mt-2 flex items-center justify-between gap-2 text-xs text-muted-foreground">
                  <span title={formatDateTime(note.created_at)}>
                    {note.author_name || 'Unknown'} · {formatRelative(note.created_at)}
                  </span>
                  {(mine || hasRole('admin')) && (
                    <Button
                      type="button"
                      variant="ghost"
                      size="sm"
                      onClick={() => remove.mutate(note.id).catch(() => {})}
                      aria-label="Remove note"
                    >
                      <Trash2 className="h-3.5 w-3.5" aria-hidden />
                    </Button>
                  )}
                </div>
              </li>
            );
          })}
        </ul>
      )}
    </div>
  );
}
