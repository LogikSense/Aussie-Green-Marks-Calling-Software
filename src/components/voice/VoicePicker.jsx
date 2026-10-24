import React, { useEffect, useMemo, useRef, useState } from 'react';
import { Check, Info, Pause, Play, Search, Volume2 } from 'lucide-react';
import { voices as voicesApi } from '../../api/endpoints';
import { useDebounced, useQuery } from '../../hooks/useApi';
import { PROVIDER_LABELS, labelFor } from '../../lib/format';
import { cn } from '../../lib/utils';
import {
  Badge,
  Button,
  ErrorState,
  Field,
  Input,
  Select,
  Spinner,
} from '../ui';

/**
 * Choosing how the agent sounds.
 *
 * Two things this has to get right, both of which are properties of the
 * *engine* the campaign dials through rather than of the voice:
 *
 *   - **Which voices are offered.** SignalWire renders only ElevenLabs' stock
 *     catalogue; a voice the organisation cloned itself plays on Vapi and not
 *     there. The server narrows the list, and the notice below says why, so
 *     nobody picks a voice that would fail on the first lead.
 *   - **Which controls are offered.** ElevenLabs states per model whether style
 *     and speaker boost apply, so the form follows the chosen model instead of
 *     showing sliders that do nothing.
 *
 * Previews play ElevenLabs' own sample, so hearing a voice costs no quota and
 * places no call.
 */

const TUNING = [
  {
    key: 'stability',
    label: 'Stability',
    hint: 'Lower is more expressive and varies more between takes; higher is steadier.',
  },
  {
    key: 'similarity_boost',
    label: 'Similarity',
    hint: 'How closely to hold to the original recording.',
  },
  {
    key: 'style',
    label: 'Style',
    hint: 'Exaggerates the speaker’s delivery. Costs latency.',
    requires: 'can_use_style',
  },
];

export default function VoicePicker({ provider, value, onChange, disabled = false }) {
  const [search, setSearch] = useState('');
  const debouncedSearch = useDebounced(search, 300);

  const catalogue = useQuery(
    ({ signal }) =>
      voicesApi.list({ provider, search: debouncedSearch || undefined }, { signal }),
    { deps: [provider, debouncedSearch], enabled: Boolean(provider) },
  );
  const models = useQuery(({ signal }) => voicesApi.models({ signal }), {
    enabled: Boolean(provider),
  });

  const voiceList = catalogue.data?.voices || [];
  const modelList = models.data || [];
  const selectedModel = useMemo(
    () => modelList.find((model) => model.model_id === value?.model) || null,
    [modelList, value?.model],
  );

  const set = (patch) => onChange({ ...(value || {}), ...patch });

  if (!provider) {
    return (
      <p className="text-sm text-muted-foreground">
        Choose a voice provider first — the voices available depend on it.
      </p>
    );
  }

  return (
    <div className="space-y-4">
      {catalogue.error ? (
        <ErrorState error={catalogue.error} onRetry={catalogue.refetch} />
      ) : (
        <>
          <EngineNotice page={catalogue.data} provider={provider} />

          <Field label="Voice">
            <div className="relative">
              <Search
                className="pointer-events-none absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-muted-foreground"
                aria-hidden
              />
              <Input
                className="pl-9"
                value={search}
                disabled={disabled}
                placeholder="Search by name, accent or use case"
                onChange={(event) => setSearch(event.target.value)}
                aria-label="Search voices"
              />
            </div>
          </Field>

          {catalogue.isLoading && voiceList.length === 0 ? (
            <Spinner label="Loading voices" />
          ) : (
            <VoiceGrid
              voices={voiceList}
              selectedId={value?.voice_id || null}
              disabled={disabled}
              onSelect={(voice) => set({ voice_id: voice.voice_id })}
            />
          )}

          {voiceList.length === 0 && !catalogue.isLoading && (
            <p className="text-sm text-muted-foreground">
              {search
                ? `No voices match “${search}”.`
                : 'No voices are available on this account.'}
            </p>
          )}
        </>
      )}

      {value?.voice_id && (
        <div className="space-y-4 rounded-2xl border border-border bg-muted/30 p-4">
          <Field
            label="Speech model"
            hint="Leave as the provider default unless you need a specific one."
          >
            <Select
              value={value.model || ''}
              disabled={disabled}
              onChange={(event) => set({ model: event.target.value || undefined })}
            >
              <option value="">Provider default</option>
              {modelList.map((model) => (
                <option key={model.model_id} value={model.model_id}>
                  {model.name}
                </option>
              ))}
            </Select>
          </Field>

          {TUNING.filter(
            (control) => !control.requires || selectedModel?.[control.requires],
          ).map((control) => (
            <Slider
              key={control.key}
              label={control.label}
              hint={control.hint}
              disabled={disabled}
              value={value[control.key]}
              onChange={(next) => set({ [control.key]: next })}
            />
          ))}

          {selectedModel?.can_use_speaker_boost && (
            <label className="flex items-start gap-3 text-sm">
              <input
                type="checkbox"
                className="mt-0.5 h-4 w-4 rounded border-border"
                disabled={disabled}
                checked={Boolean(value.speaker_boost)}
                onChange={(event) => set({ speaker_boost: event.target.checked })}
              />
              <span>
                <span className="font-medium">Speaker boost</span>
                <span className="block text-muted-foreground">
                  Holds closer to the original speaker. Costs a little latency.
                </span>
              </span>
            </label>
          )}

          <Field
            label="Language"
            hint="The language the agent speaks. Required by SignalWire; Vapi infers it."
          >
            <Select
              value={value.language || ''}
              disabled={disabled}
              onChange={(event) => set({ language: event.target.value || undefined })}
            >
              <option value="">Provider default</option>
              {(selectedModel?.languages || []).map((language) => (
                <option key={language.code} value={language.code}>
                  {language.name}
                </option>
              ))}
            </Select>
          </Field>

          <Button
            type="button"
            variant="ghost"
            size="sm"
            disabled={disabled}
            onClick={() => onChange(null)}
          >
            Clear voice
          </Button>
        </div>
      )}
    </div>
  );
}

function EngineNotice({ page, provider }) {
  if (!page) return null;
  if (page.supports_custom_voices) return null;

  return (
    <p className="flex items-start gap-2 rounded-xl border border-border bg-muted/40 px-3 py-2 text-xs text-muted-foreground">
      <Info className="mt-0.5 h-3.5 w-3.5 shrink-0" aria-hidden />
      <span>
        {labelFor(PROVIDER_LABELS, provider)} speaks ElevenLabs’ stock voices only. Voices you cloned or
        designed in your own ElevenLabs account are available on Vapi campaigns.
      </span>
    </p>
  );
}

function VoiceGrid({ voices, selectedId, onSelect, disabled }) {
  return (
    <ul className="grid gap-2 sm:grid-cols-2">
      {voices.map((voice) => (
        <li key={voice.voice_id}>
          <VoiceCard
            voice={voice}
            selected={voice.voice_id === selectedId}
            disabled={disabled}
            onSelect={() => onSelect(voice)}
          />
        </li>
      ))}
    </ul>
  );
}

function VoiceCard({ voice, selected, onSelect, disabled }) {
  const descriptors = Object.entries(voice.labels || {})
    .filter(([key]) => key !== 'description')
    .map(([, label]) => label);

  return (
    <div
      className={cn(
        'flex items-start gap-3 rounded-xl border p-3 text-left transition-colors',
        selected ? 'border-primary bg-primary/5' : 'border-border hover:border-primary/40',
      )}
    >
      <button
        type="button"
        disabled={disabled}
        onClick={onSelect}
        aria-pressed={selected}
        className="min-w-0 flex-1 text-left disabled:opacity-50"
      >
        <span className="flex items-center gap-2">
          <span className="truncate text-sm font-medium">{voice.name}</span>
          {selected && <Check className="h-3.5 w-3.5 shrink-0 text-primary" aria-hidden />}
          {!voice.stock && <Badge tone="info">Yours</Badge>}
        </span>
        {descriptors.length > 0 && (
          <span className="mt-1 block truncate text-xs text-muted-foreground">
            {descriptors.join(' · ')}
          </span>
        )}
      </button>
      <PreviewButton url={voice.preview_url} name={voice.name} />
    </div>
  );
}

function PreviewButton({ url, name }) {
  const audioRef = useRef(null);
  const [playing, setPlaying] = useState(false);

  // One <audio> per card, torn down with the card: a shared element would keep
  // playing after the dialog closed.
  useEffect(() => {
    const audio = audioRef.current;
    return () => {
      audio?.pause();
    };
  }, []);

  if (!url) {
    return (
      <span className="p-2 text-muted-foreground" title="No sample available">
        <Volume2 className="h-4 w-4" aria-hidden />
      </span>
    );
  }

  const toggle = () => {
    const audio = audioRef.current;
    if (!audio) return;
    if (playing) {
      audio.pause();
      audio.currentTime = 0;
      setPlaying(false);
      return;
    }
    // A failed play is not worth an error banner — the button simply resets.
    audio.play().then(() => setPlaying(true)).catch(() => setPlaying(false));
  };

  return (
    <>
      <Button
        type="button"
        variant="ghost"
        size="sm"
        onClick={toggle}
        aria-label={playing ? `Stop preview of ${name}` : `Play preview of ${name}`}
      >
        {playing ? <Pause className="h-4 w-4" aria-hidden /> : <Play className="h-4 w-4" aria-hidden />}
      </Button>
      <audio
        ref={audioRef}
        src={url}
        preload="none"
        onEnded={() => setPlaying(false)}
        onPause={() => setPlaying(false)}
      />
    </>
  );
}

function Slider({ label, hint, value, onChange, disabled }) {
  const current = value ?? 0.5;
  return (
    <Field label={`${label} — ${current.toFixed(2)}`} hint={hint}>
      <input
        type="range"
        min={0}
        max={1}
        step={0.05}
        value={current}
        disabled={disabled}
        onChange={(event) => onChange(Number(event.target.value))}
        className="w-full accent-[hsl(var(--primary))]"
        aria-label={label}
      />
    </Field>
  );
}
