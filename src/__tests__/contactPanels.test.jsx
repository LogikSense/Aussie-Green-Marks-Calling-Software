import React, { StrictMode } from 'react';
import { MemoryRouter } from 'react-router-dom';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('../api/endpoints', () => ({
  contacts: { history: vi.fn(), notes: vi.fn(), addNote: vi.fn(), removeNote: vi.fn() },
}));
vi.mock('../auth/AuthProvider', async () => {
  const actual = await vi.importActual('../auth/AuthProvider');
  return {
    ...actual,
    useAuth: () => ({ user: { id: 1 }, hasRole: (role) => role !== 'admin' }),
  };
});

import { contacts as contactsApi } from '../api/endpoints';
import { ContactHistory, ContactNotes } from '../components/contacts/ContactPanels';

const page = (items) => ({ items, total: items.length, limit: 20, offset: 0 });

function wrap(ui) {
  return render(
    <StrictMode>
      <MemoryRouter>{ui}</MemoryRouter>
    </StrictMode>,
  );
}

beforeEach(() => vi.clearAllMocks());

describe('history', () => {
  it('renders calls, hand-offs and notes as one list', async () => {
    contactsApi.history.mockResolvedValue(
      page([
        { kind: 'note', at: '2026-09-01T12:00:00Z', note_id: 5, body: 'Wants a callback.', author_name: 'Priya' },
        { kind: 'handoff', at: '2026-09-01T11:00:00Z', transfer_type: 'warm', transfer_target: 'sip:sales@pbx.example.com', transfer_by_agent: true },
        { kind: 'call', at: '2026-09-01T10:00:00Z', call_id: 9, direction: 'inbound', outcome: 'answered_human', duration_seconds: 65, has_transcript: true, has_recording: false },
      ]),
    );
    wrap(<ContactHistory contactId={1} />);

    expect(await screen.findByText('Wants a callback.')).toBeInTheDocument();
    expect(screen.getByText(/The agent handed the call/)).toBeInTheDocument();
    expect(screen.getByText('sip:sales@pbx.example.com')).toBeInTheDocument();
    expect(screen.getByText(/Inbound call/)).toBeInTheDocument();
    expect(screen.getByRole('link', { name: 'Open' })).toHaveAttribute('href', '/calls/9');
  });

  it('says so when nothing has happened', async () => {
    contactsApi.history.mockResolvedValue(page([]));
    wrap(<ContactHistory contactId={1} />);
    expect(await screen.findByText('Nothing yet')).toBeInTheDocument();
  });
});

describe('notes', () => {
  it('adds a note and refreshes', async () => {
    // StrictMode mounts twice, so "first call empty, second call full" would
    // be consumed by the aborted first mount. The list is state the add
    // mutates, exactly as the server's would be.
    let notes = [];
    contactsApi.notes.mockImplementation(async () => page(notes));
    contactsApi.addNote.mockImplementation(async (_id, body) => {
      notes = [{ id: 1, body, author_user_id: 1, author_name: 'Me', created_at: '2026-09-01T10:00:00Z' }];
      return { id: 1 };
    });
    wrap(<ContactNotes contactId={1} />);

    await screen.findByText('No notes yet.');
    await userEvent.type(screen.getByLabelText('New note'), 'Called back');
    await userEvent.click(screen.getByRole('button', { name: 'Add note' }));

    await waitFor(() => expect(contactsApi.addNote).toHaveBeenCalledWith(1, 'Called back'));
    expect(await screen.findByText('Called back')).toBeInTheDocument();
  });

  it('offers removal only for your own notes when you are not an admin', async () => {
    contactsApi.notes.mockResolvedValue(
      page([
        { id: 1, body: 'Mine', author_user_id: 1, author_name: 'Me', created_at: '2026-09-01T10:00:00Z' },
        { id: 2, body: 'Theirs', author_user_id: 2, author_name: 'Them', created_at: '2026-09-01T11:00:00Z' },
      ]),
    );
    wrap(<ContactNotes contactId={1} />);

    await screen.findByText('Theirs');
    expect(screen.getAllByRole('button', { name: 'Remove note' })).toHaveLength(1);
  });
});
