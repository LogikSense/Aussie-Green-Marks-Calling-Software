import React, { useState } from 'react';
import { Link } from 'react-router-dom';
import { Inbox, MessageSquare, Send } from 'lucide-react';
import { inbox as inboxApi } from '../api/endpoints';
import { useMutation, useQuery } from '../hooks/useApi';
import {
  Badge,
  Button,
  Card,
  EmptyState,
  ErrorState,
  Input,
  PageHeader,
  Select,
  Spinner,
} from '../components/ui';
import { CHANNEL_LABELS, formatPhone, formatRelative, initials, labelFor } from '../lib/format';
import { cn } from '../lib/utils';

/**
 * Shared inbox, backed by the organisation's own Chatwoot account.
 *
 * The previous version of this screen rendered three hardcoded conversations —
 * Marcus Vance, Elena Rostova, David Chen — with invented message threads, and
 * its reply button POSTed to Chatwoot using the fake local id. Sending then
 * appended the text to the local array whether or not the request had
 * succeeded, so an agent saw "sent" for a message that was never delivered.
 *
 * Here, an organisation that has not connected Chatwoot sees a connect prompt.
 * That is the honest answer: an inbox with no inbox behind it has nothing to
 * show.
 */

const POLL_MS = 15_000;

export default function InboxPage() {
  const [status, setStatus] = useState('open');
  const [selectedId, setSelectedId] = useState(null);

  const conversations = useQuery(
    ({ signal }) => inboxApi.conversations({ status }, { signal }),
    { deps: [status], pollMs: POLL_MS },
  );

  const list = conversations.data || [];
  const selected = list.find((item) => item.id === selectedId) || list[0] || null;

  if (conversations.error?.isNotConfigured) {
    return (
      <>
        <PageHeader title="Shared inbox" description="WhatsApp, Messenger, Instagram and web chat." />
        <Card>
          <EmptyState
            icon={Inbox}
            title="Chatwoot is not connected"
            description={conversations.error.message}
            action={
              <Button as={Link} to="/settings">
                Open settings
              </Button>
            }
          />
        </Card>
      </>
    );
  }

  return (
    <>
      <PageHeader
        title="Shared inbox"
        description="Conversations from your connected Chatwoot account."
        actions={
          <Select
            value={status}
            onChange={(event) => setStatus(event.target.value)}
            aria-label="Filter conversations"
            className="w-full sm:w-auto"
          >
            <option value="open">Open</option>
            <option value="pending">Pending</option>
            <option value="resolved">Resolved</option>
            <option value="all">All</option>
          </Select>
        }
      />

      <ErrorState error={conversations.error} onRetry={conversations.refetch} />

      {conversations.isInitialLoad ? (
        <Spinner label="Loading conversations" />
      ) : list.length === 0 ? (
        <Card>
          <EmptyState
            icon={MessageSquare}
            title={`No ${status === 'all' ? '' : status} conversations`}
            description="Conversations appear here as they arrive in Chatwoot."
          />
        </Card>
      ) : (
        <div className="grid gap-4 lg:grid-cols-[320px_1fr]">
          <Card className="overflow-hidden">
            <ul className="max-h-72 divide-y divide-border overflow-y-auto lg:max-h-[70vh]">
              {list.map((conversation) => (
                <li key={conversation.id}>
                  <button
                    type="button"
                    onClick={() => setSelectedId(conversation.id)}
                    className={cn(
                      'w-full px-4 py-3 text-left transition-colors hover:bg-accent/50',
                      selected?.id === conversation.id && 'bg-accent',
                    )}
                  >
                    <div className="flex items-center justify-between gap-2">
                      <span className="truncate text-sm font-medium">
                        {conversation.contact_name}
                      </span>
                      <span className="shrink-0 text-[11px] text-muted-foreground">
                        {formatRelative(conversation.last_activity_at)}
                      </span>
                    </div>
                    <div className="mt-1 flex items-center gap-2">
                      <Badge>{labelFor(CHANNEL_LABELS, conversation.channel)}</Badge>
                      {conversation.unread_count > 0 && (
                        <Badge tone="info">{conversation.unread_count} unread</Badge>
                      )}
                    </div>
                    {conversation.last_message && (
                      <p className="mt-1.5 line-clamp-2 text-xs text-muted-foreground">
                        {conversation.last_message}
                      </p>
                    )}
                  </button>
                </li>
              ))}
            </ul>
          </Card>

          {selected ? (
            <ConversationPanel
              conversation={selected}
              onSent={() => conversations.refetch()}
            />
          ) : (
            <Card>
              <EmptyState title="Choose a conversation" />
            </Card>
          )}
        </div>
      )}
    </>
  );
}

function ConversationPanel({ conversation, onSent }) {
  const [draft, setDraft] = useState('');

  const messages = useQuery(
    ({ signal }) => inboxApi.messages(conversation.id, { signal }),
    { deps: [conversation.id], pollMs: POLL_MS },
  );

  const send = useMutation((content) => inboxApi.send(conversation.id, content), {
    onSuccess: () => {
      setDraft('');
      // Refetched rather than optimistically appended: the thread shows what
      // Chatwoot actually stored.
      messages.refetch();
      onSent();
    },
  });

  return (
    <Card className="flex max-h-[70vh] flex-col">
      <div className="flex flex-wrap items-center justify-between gap-3 border-b border-border px-5 py-3">
        <div className="flex min-w-0 items-center gap-3">
          <div className="flex h-9 w-9 shrink-0 items-center justify-center rounded-full bg-primary/10 text-sm font-semibold text-primary">
            {initials(conversation.contact_name)}
          </div>
          <div className="min-w-0">
            <p className="truncate text-sm font-medium">{conversation.contact_name}</p>
            <p className="truncate text-xs text-muted-foreground">
              {conversation.contact_phone ? formatPhone(conversation.contact_phone) : ''}
              {conversation.contact_email && ` · ${conversation.contact_email}`}
            </p>
          </div>
        </div>
        <div className="flex items-center gap-2">
          <Badge>{labelFor(CHANNEL_LABELS, conversation.channel)}</Badge>
          {/* Only offered when the contact is one of ours; otherwise there is
              nothing to link to. */}
          {conversation.contact_id && (
            <Button as={Link} to={`/contacts/${conversation.contact_id}`} variant="outline" size="sm">
              View contact
            </Button>
          )}
        </div>
      </div>

      <div className="flex-1 space-y-3 overflow-y-auto p-5">
        {messages.error ? (
          <ErrorState error={messages.error} onRetry={messages.refetch} />
        ) : messages.isInitialLoad ? (
          <Spinner label="Loading messages" />
        ) : (messages.data || []).length === 0 ? (
          <EmptyState title="No messages in this conversation yet" />
        ) : (
          messages.data.map((message) => (
            <MessageBubble key={message.id} message={message} />
          ))
        )}
      </div>

      <form
        className="space-y-2 border-t border-border p-4"
        onSubmit={(event) => {
          event.preventDefault();
          if (draft.trim()) send.mutate(draft).catch(() => {});
        }}
      >
        <ErrorState error={send.error} />
        <div className="flex gap-2">
          <Input
            value={draft}
            onChange={(event) => setDraft(event.target.value)}
            placeholder={`Reply on ${labelFor(CHANNEL_LABELS, conversation.channel)}`}
            aria-label="Reply"
          />
          <Button type="submit" isPending={send.isPending} disabled={!draft.trim()}>
            <Send className="h-4 w-4" aria-hidden />
            <span className="sr-only sm:not-sr-only">Send</span>
          </Button>
        </div>
      </form>
    </Card>
  );
}

function MessageBubble({ message }) {
  const isContact = message.author === 'contact';
  const isBot = message.author === 'bot';

  return (
    <div className={cn('flex flex-col', isContact ? 'items-start' : 'items-end')}>
      <div
        className={cn(
          'max-w-[75%] rounded-2xl px-3.5 py-2 text-sm leading-relaxed',
          isContact
            ? 'rounded-tl-sm bg-muted'
            : isBot
              ? 'rounded-tr-sm border border-emerald-500/20 bg-emerald-500/10'
              : 'rounded-tr-sm bg-primary text-primary-foreground',
        )}
      >
        {/* Labelled from Chatwoot's own sender type, so an automated reply is
            never presented as a person's. */}
        {isBot && (
          <p className="mb-0.5 text-[11px] font-semibold text-emerald-700 dark:text-emerald-400">
            Automated reply
          </p>
        )}
        {message.content}
      </div>
      <span className="mt-1 px-1 text-[11px] text-muted-foreground">
        {message.author_name || (isContact ? 'Contact' : 'Agent')} ·{' '}
        {formatRelative(message.created_at)}
      </span>
    </div>
  );
}
