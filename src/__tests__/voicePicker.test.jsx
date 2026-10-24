import React, { StrictMode, useState } from 'react';
import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { beforeEach, describe, expect, it, vi } from 'vitest';

/**
 * The voice picker.
 *
 * What is worth protecting here is not that a list renders — it is that the
 * picker tells the truth about the engine. SignalWire speaks only ElevenLabs'
 * stock voices, so a picker that offers a cloned voice for a SignalWire
 * campaign produces a campaign that saves, starts, and fails on every lead.
 * The server narrows the list; these tests hold the interface to saying why,
 * and to only showing tuning controls the chosen model actually supports.
 */

vi.mock('../api/endpoints', () => ({
  voices: { list: vi.fn(), models: vi.fn() },
}));

import { voices as voicesApi } from '../api/endpoints';
import VoicePicker from '../components/voice/VoicePicker';

const STOCK = {
  voice_id: 'EXAVITQu4vr4xnSDxMaL',
  name: 'Sarah',
  category: 'premade',
  preview_url: 'https://example.test/sarah.mp3',
  labels: { accent: 'american', gender: 'female' },
  stock: true,
};
const CLONED = {
  voice_id: 'ownclone00000000000a',
  name: 'Priya',
  category: 'cloned',
  preview_url: null,
  labels: {},
  stock: false,
};

const FLASH = {
  model_id: 'eleven_flash_v2_5',
  name: 'Flash v2.5',
  can_use_style: true,
  can_use_speaker_boost: true,
  languages: [{ code: 'en', name: 'English' }],
};
const PLAIN = {
  model_id: 'eleven_monolingual_v1',
  name: 'Monolingual v1',
  can_use_style: false,
  can_use_speaker_boost: false,
  languages: [],
};

function Harness({ provider = 'vapi', initial = null }) {
  const [value, setValue] = useState(initial);
  return (
    <StrictMode>
      <VoicePicker provider={provider} value={value} onChange={setValue} />
    </StrictMode>
  );
}

beforeEach(() => {
  vi.clearAllMocks();
  // jsdom has no media pipeline; without this, pressing preview rejects.
  window.HTMLMediaElement.prototype.play = vi.fn().mockResolvedValue(undefined);
  window.HTMLMediaElement.prototype.pause = vi.fn();
  voicesApi.models.mockResolvedValue([FLASH, PLAIN]);
});

function catalogue(voices, { supportsCustom = true } = {}) {
  voicesApi.list.mockResolvedValue({
    voices,
    next_page_token: null,
    has_more: false,
    total_count: voices.length,
    supports_custom_voices: supportsCustom,
    credential_owner: 'tenant',
  });
}

describe('which voices are offered', () => {
  it('asks the server for the engine the campaign will dial through', async () => {
    catalogue([STOCK]);
    render(<Harness provider="signalwire" />);

    await waitFor(() =>
      expect(voicesApi.list).toHaveBeenCalledWith(
        expect.objectContaining({ provider: 'signalwire' }),
        expect.anything(),
      ),
    );
  });

  it('explains why an engine is limited, rather than silently showing fewer voices', async () => {
    catalogue([STOCK], { supportsCustom: false });
    render(<Harness provider="signalwire" />);

    expect(await screen.findByText(/stock voices only/i)).toBeInTheDocument();
  });

  it('says nothing about limits on an engine that has none', async () => {
    catalogue([STOCK, CLONED]);
    render(<Harness provider="vapi" />);

    await screen.findByText('Sarah');
    expect(screen.queryByText(/stock voices only/i)).not.toBeInTheDocument();
  });

  it('marks the organisation’s own voices as its own', async () => {
    catalogue([STOCK, CLONED]);
    render(<Harness provider="vapi" />);

    const own = (await screen.findByText('Priya')).closest('button');
    expect(within(own).getByText('Yours')).toBeInTheDocument();
  });
});

describe('choosing a voice', () => {
  it('reports the selection to the form', async () => {
    catalogue([STOCK, CLONED]);
    render(<Harness provider="vapi" />);

    await userEvent.click(await screen.findByText('Sarah'));

    expect(screen.getByRole('button', { pressed: true })).toHaveTextContent('Sarah');
    // The tuning panel only appears once something is selected.
    expect(screen.getByLabelText(/Speech model/i)).toBeInTheDocument();
  });

  it('offers no preview control for a voice with no sample', async () => {
    catalogue([CLONED]);
    render(<Harness provider="vapi" />);

    await screen.findByText('Priya');
    expect(screen.queryByRole('button', { name: /Play preview/i })).not.toBeInTheDocument();
  });

  it('plays a sample without placing a call', async () => {
    catalogue([STOCK]);
    render(<Harness provider="vapi" />);

    await userEvent.click(await screen.findByRole('button', { name: /Play preview of Sarah/i }));
    expect(window.HTMLMediaElement.prototype.play).toHaveBeenCalled();
  });
});

describe('tuning follows the model', () => {
  it('offers style and speaker boost only when the model supports them', async () => {
    catalogue([STOCK]);
    render(<Harness provider="vapi" initial={{ voice_id: STOCK.voice_id }} />);

    await screen.findByLabelText(/Speech model/i);
    await userEvent.selectOptions(screen.getByLabelText(/Speech model/i), FLASH.model_id);

    expect(await screen.findByRole('slider', { name: 'Style' })).toBeInTheDocument();
    expect(screen.getByRole('checkbox', { name: /Speaker boost/i })).toBeInTheDocument();
  });

  it('hides them for a model that does not', async () => {
    catalogue([STOCK]);
    render(<Harness provider="vapi" initial={{ voice_id: STOCK.voice_id }} />);

    await screen.findByLabelText(/Speech model/i);
    await userEvent.selectOptions(screen.getByLabelText(/Speech model/i), PLAIN.model_id);

    await waitFor(() =>
      expect(screen.queryByRole('slider', { name: 'Style' })).not.toBeInTheDocument(),
    );
    expect(screen.queryByRole('checkbox', { name: /Speaker boost/i })).not.toBeInTheDocument();
    // Stability and similarity apply to every model, so they stay.
    expect(screen.getByRole('slider', { name: 'Stability' })).toBeInTheDocument();
  });

  it('clears back to the organisation default', async () => {
    catalogue([STOCK]);
    render(<Harness provider="vapi" initial={{ voice_id: STOCK.voice_id }} />);

    await userEvent.click(await screen.findByRole('button', { name: /Clear voice/i }));

    await waitFor(() =>
      expect(screen.queryByLabelText(/Speech model/i)).not.toBeInTheDocument(),
    );
  });
});

describe('failure', () => {
  it('shows the error rather than an empty list', async () => {
    voicesApi.list.mockRejectedValue(
      Object.assign(new Error('x'), { message: 'The ElevenLabs API key was rejected.' }),
    );
    render(<Harness provider="vapi" />);

    expect(
      await screen.findByText('The ElevenLabs API key was rejected.'),
    ).toBeInTheDocument();
  });

  it('asks for a provider before it asks the server for anything', () => {
    render(<Harness provider="" />);

    expect(screen.getByText(/Choose a voice provider first/i)).toBeInTheDocument();
    expect(voicesApi.list).not.toHaveBeenCalled();
  });
});
