/**
 * The least capable voice engine the organisation has.
 *
 * A definition shared across engines — the organisation default, a call
 * process — must be something every engine it might run on can do. The
 * server applies the same rule (`strictest_voice_engine`); this mirrors it so
 * the editors offer only what will be accepted.
 */
export function strictestEngine(engines, available) {
  const usable = (engines || []).filter((engine) => (available || []).includes(engine.provider));
  if (!usable.length) return null;
  return [...usable].sort(
    (a, b) =>
      Number(a.supports_custom_voices) - Number(b.supports_custom_voices) ||
      Number(a.supports_warm_handoff) - Number(b.supports_warm_handoff),
  )[0];
}
