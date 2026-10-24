import React, { StrictMode, useState } from 'react';
import { render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it } from 'vitest';

import HandoffEditor, { handoffComplete, handoffPayload } from '../components/handoff/HandoffEditor';

/**
 * Where the agent may hand a call to a person.
 *
 * The one thing this editor must not do is let an operator ask for something
 * the engine cannot deliver and find out at save time. Whether a person can be
 * briefed before the caller is connected is a property of the engine, and the
 * switch follows it — disabled with the reason, never allowed and downgraded.
 */

function Harness({ provider = 'vapi', supportsWarm = true, initial = null }) {
  const [value, setValue] = useState(initial);
  return (
    <StrictMode>
      <HandoffEditor provider={provider} supportsWarm={supportsWarm} value={value} onChange={setValue} />
      <output data-testid="value">{JSON.stringify(value)}</output>
    </StrictMode>
  );
}

const SALES = {
  label: 'Sales team',
  target: 'sip:sales@pbx.example.com',
  description: 'The caller asks about pricing or wants to buy.',
  warm: false,
  message: '',
};

describe('the warm switch follows the engine', () => {
  it('is available on an engine that can brief the person', () => {
    render(<Harness provider="vapi" supportsWarm initial={{ destinations: [SALES] }} />);
    expect(screen.getByRole('switch', { name: /Brief the person first/i })).toBeEnabled();
  });

  it('is disabled, with the reason, on an engine that cannot', () => {
    render(<Harness provider="signalwire" supportsWarm={false} initial={{ destinations: [SALES] }} />);
    expect(screen.getByRole('switch', { name: /Brief the person first/i })).toBeDisabled();
    expect(screen.getByText(/connects the caller straight through/i)).toBeInTheDocument();
  });
});

describe('editing', () => {
  it('starts with an honest empty state, not a blank row', () => {
    render(<Harness />);
    expect(screen.getByText(/The agent will finish every call itself/i)).toBeInTheDocument();
  });

  it('adds a destination and reports the value', async () => {
    render(<Harness />);
    await userEvent.click(screen.getByRole('button', { name: /Add a destination/i }));
    await userEvent.type(screen.getByLabelText(/^Name/i), 'Sales team');
    await userEvent.type(screen.getByLabelText(/Destination/i), 'sip:sales@pbx.example.com');
    await userEvent.type(screen.getByLabelText(/When to hand off/i), 'The caller wants to buy.');

    const value = JSON.parse(screen.getByTestId('value').textContent);
    expect(value.destinations[0]).toMatchObject({
      label: 'Sales team',
      target: 'sip:sales@pbx.example.com',
    });
  });

  it('removing the last destination clears the setting rather than leaving an empty list', async () => {
    render(<Harness initial={{ destinations: [SALES] }} />);
    await userEvent.click(screen.getByRole('button', { name: /Remove Sales team/i }));
    expect(screen.getByTestId('value')).toHaveTextContent('null');
  });
});

describe('what is sent', () => {
  it('is complete only when every destination has what the server requires', () => {
    expect(handoffComplete(null)).toBe(false);
    expect(handoffComplete({ destinations: [{ ...SALES, description: 'short' }] })).toBe(false);
    expect(handoffComplete({ destinations: [SALES] })).toBe(true);
  });

  it('omits a blank message instead of sending an empty string', () => {
    const sent = handoffPayload({ destinations: [SALES] });
    expect(sent.destinations[0]).not.toHaveProperty('message');
    expect(handoffPayload({ destinations: [{ ...SALES, message: ' One moment. ' }] }).destinations[0].message).toBe('One moment.');
  });

  it('sends null when there is nothing to send', () => {
    expect(handoffPayload(null)).toBeNull();
    expect(handoffPayload({ destinations: [] })).toBeNull();
  });
});
