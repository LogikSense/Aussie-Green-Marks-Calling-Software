/**
 * Which product modules a signed-in client can open.
 *
 * AI calling is the product being delivered, and it cannot be switched off:
 * overview, campaigns, call processes, call history, a single AI call,
 * contacts, the do-not-call list, phone numbers, and calling settings.
 *
 * Every other module stays in the application. It is left out of navigation
 * and its URL does not render until the module is named in
 * VITE_ENABLED_MODULES. That is the same switch locally, in a container
 * build, and in production.
 */

const AI_CALLING_MODULES = new Set([
  'dashboard',
  'campaigns',
  'processes',
  'calls',
  'place_call',
  'contacts',
  'suppressions',
  'numbers',
  'settings',
]);

/** Names VITE_ENABLED_MODULES accepts. Anything else is ignored. */
export const OPTIONAL_MODULES = [
  'human_calling',
  'inbox',
  'supervision',
  'billing',
  'team',
  'api_keys',
  'automations',
];

const OPTIONAL = new Set(OPTIONAL_MODULES);

function enabledOptional() {
  const raw = import.meta.env.VITE_ENABLED_MODULES;
  if (!raw) return new Set();
  return new Set(
    String(raw)
      .split(',')
      .map((name) => name.trim())
      .filter((name) => OPTIONAL.has(name)),
  );
}

export function isModuleEnabled(module) {
  if (AI_CALLING_MODULES.has(module)) return true;
  return enabledOptional().has(module);
}

/** The single-call screen. It is an AI call unless manual calling is on. */
export function placeCallLabel() {
  return isModuleEnabled('human_calling') ? 'Dialer' : 'Place a call';
}
