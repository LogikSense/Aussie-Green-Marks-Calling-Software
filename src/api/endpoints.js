/**
 * The API surface, in one place.
 *
 * No component builds a URL or picks a method. When an endpoint moves, it moves
 * here once — previously each screen hardcoded its own paths, which is how
 * `/api/trigger-manual-call` and `/api/manual-call-trigger` both came to exist.
 */
import { api } from './client';

export const auth = {
  register: (payload) => api.post('/auth/register', payload),
  login: (email, password) => api.post('/auth/login', { email, password }),
  refresh: (refreshToken) => api.post('/auth/refresh', { refresh_token: refreshToken }),
  logout: (refreshToken) => api.post('/auth/logout', { refresh_token: refreshToken }),
  me: (options) => api.get('/auth/me', options),
  updateMe: (payload) => api.patch('/auth/me', payload),
  changePassword: (currentPassword, newPassword) =>
    api.post('/auth/change-password', {
      current_password: currentPassword,
      new_password: newPassword,
    }),
  forgotPassword: (email) => api.post('/auth/forgot-password', { email }),
  resetPassword: (token, newPassword) =>
    api.post('/auth/reset-password', { token, new_password: newPassword }),
  listUsers: (options) => api.get('/auth/users', options),
  inviteUser: (payload) => api.post('/auth/users', payload),
  deactivateUser: (userId) => api.post(`/auth/users/${userId}/deactivate`),
};

export const contacts = {
  list: (query, options) => api.get('/contacts', { ...options, query }),
  get: (id, options) => api.get(`/contacts/${id}`, options),
  create: (payload) => api.post('/contacts', payload),
  update: (id, payload) => api.patch(`/contacts/${id}`, payload),
  statuses: (options) => api.get('/contacts/statuses', options),
  history: (id, query, options) => api.get(`/contacts/${id}/history`, { ...options, query }),
  notes: (id, query, options) => api.get(`/contacts/${id}/notes`, { ...options, query }),
  addNote: (id, body) => api.post(`/contacts/${id}/notes`, { body }),
  removeNote: (id, noteId) => api.delete(`/contacts/${id}/notes/${noteId}`),
  remove: (id) => api.delete(`/contacts/${id}`),
  import: (file, country) => {
    const formData = new FormData();
    formData.append('file', file);
    return api.upload('/contacts/import', formData, {
      query: country ? { country } : undefined,
    });
  },
};

export const suppressions = {
  list: (query, options) => api.get('/suppressions', { ...options, query }),
  add: (payload) => api.post('/suppressions', payload),
  remove: (phone) => api.delete(`/suppressions/${encodeURIComponent(phone)}`),
};

export const campaigns = {
  list: (query, options) => api.get('/campaigns', { ...options, query }),
  get: (id, options) => api.get(`/campaigns/${id}`, options),
  create: (payload) => api.post('/campaigns', payload),
  update: (id, payload) => api.patch(`/campaigns/${id}`, payload),
  start: (id) => api.post(`/campaigns/${id}/start`),
  pause: (id) => api.post(`/campaigns/${id}/pause`),
  archive: (id) => api.post(`/campaigns/${id}/archive`),
  listLeads: (id, query, options) => api.get(`/campaigns/${id}/leads`, { ...options, query }),
  addLeads: (id, payload) => api.post(`/campaigns/${id}/leads`, payload),
  removeLead: (id, leadId) => api.delete(`/campaigns/${id}/leads/${leadId}`),
};

export const calls = {
  list: (query, options) => api.get('/calls', { ...options, query }),
  get: (id, options) => api.get(`/calls/${id}`, options),
  sync: (id) => api.post(`/calls/${id}/sync`),
  cancel: (id) => api.post(`/calls/${id}/cancel`),
  dial: (payload) => api.post('/calls/dial', payload),
  human: (payload) => api.post('/calls/human', payload),
};

export const numbers = {
  list: (query, options) => api.get('/numbers', { ...options, query }),
  providers: (options) => api.get('/numbers/providers', options),
  /** What a carrier can be asked, and what it needs first. */
  capabilities: (provider, options) =>
    api.get(`/numbers/providers/${provider}/capabilities`, options),
  available: (query, options) => api.get('/numbers/available', { ...options, query }),
  purchase: (payload) => api.post('/numbers', payload),
  sync: (provider) => api.post('/numbers/sync', undefined, { query: { provider } }),
  connect: (id) => api.post(`/numbers/${id}/connect`),
  assign: (id, payload) => api.post(`/numbers/${id}/assign`, payload),
  setInbound: (id, policy, processId = null) =>
    api.post(`/numbers/${id}/inbound`, { policy, process_id: processId }),
  setSpare: (id, isSpare) => api.post(`/numbers/${id}/spare`, undefined, { query: { is_spare: isSpare } }),
  reportComplaint: (id, note) => api.post(`/numbers/${id}/complaint`, { note }),
  refreshAttestation: (id) => api.post(`/numbers/${id}/attestation`),
  rotate: (id, force = false) => api.post(`/numbers/${id}/rotate`, undefined, { query: { force } }),
  release: (id) => api.delete(`/numbers/${id}`),
};

export const carriers = {
  registration: (provider, options) =>
    api.get(`/carriers/${provider}/registration`, options),
  addAddress: (provider, payload) => api.post(`/carriers/${provider}/addresses`, payload),
  addOwner: (provider, payload) => api.post(`/carriers/${provider}/owners`, payload),
  select: (provider, payload) => api.put(`/carriers/${provider}/registration`, payload),
  states: (provider, country, options) =>
    api.get(`/carriers/${provider}/states`, { ...options, query: { country } }),
  balance: (provider, options) => api.get(`/carriers/${provider}/balance`, options),
};

export const automations = {
  events: (options) => api.get('/automations/events', options),
  list: (query, options) => api.get('/automations', { ...options, query }),
  create: (payload) => api.post('/automations', payload),
  update: (id, payload) => api.patch(`/automations/${id}`, payload),
  remove: (id) => api.delete(`/automations/${id}`),
  runs: (query, options) => api.get('/automations/runs', { ...options, query }),
};

export const billing = {
  wallet: (options) => api.get('/billing/wallet', options),
  transactions: (query, options) => api.get('/billing/transactions', { ...options, query }),
};

export const settings = {
  get: (options) => api.get('/settings', options),
  /** What each voice engine can do, so controls disable with a reason. */
  engines: (options) => api.get('/settings/engines', options),
  update: (payload) => api.put('/settings', payload),
  testVapi: (apiKey) =>
    api.post('/settings/test/vapi', apiKey ? { api_key: apiKey } : {}),
  webhookEvents: (options) => api.get('/settings/webhooks/events', options),
  webhookDeliveries: (query, options) => api.get('/settings/webhooks/deliveries', { ...options, query }),
  webhookDelivery: (id, options) => api.get(`/settings/webhooks/deliveries/${id}`, options),
  redeliverWebhook: (id) => api.post(`/settings/webhooks/deliveries/${id}/redeliver`),
  testWebhook: () => api.post('/settings/webhooks/test'),
  testChatwoot: () => api.post('/settings/test/chatwoot'),
};

export const apiKeys = {
  list: (options) => api.get('/api-keys', options),
  create: (payload) => api.post('/api-keys', payload),
  revoke: (id) => api.delete(`/api-keys/${id}`),
};

export const stats = {
  overview: (days, options) => api.get('/stats/overview', { ...options, query: { days } }),
  callSeries: (query, options) => api.get('/stats/calls/series', { ...options, query }),
  outcomes: (days, options) => api.get('/stats/calls/outcomes', { ...options, query: { days } }),
  agents: (days, options) => api.get('/stats/agents', { ...options, query: { days } }),
};

export const supervision = {
  liveCalls: (options) => api.get('/supervision/live', options),
  sessions: (options) => api.get('/supervision/sessions', options),
  start: (callId, mode) => api.post('/supervision/start', { call_id: callId, mode }),
  end: (sessionId) => api.post(`/supervision/${sessionId}/end`),
  setHold: (callId, onHold) => api.post('/supervision/hold', { call_id: callId, on_hold: onHold }),
  blindTransfer: (payload) => api.post('/supervision/transfer/blind', payload),
  warmTransfer: (payload) => api.post('/supervision/transfer/warm', payload),
  completeWarmTransfer: (transferId, bridge) =>
    api.post('/supervision/transfer/warm/complete', { transfer_id: transferId, bridge }),
};

export const inbox = {
  conversations: (query, options) => api.get('/inbox/conversations', { ...options, query }),
  messages: (conversationId, options) =>
    api.get(`/inbox/conversations/${conversationId}/messages`, options),
  send: (conversationId, content) =>
    api.post(`/inbox/conversations/${conversationId}/messages`, { content }),
};

export const voices = {
  /** The catalogue, narrowed by the engine the campaign will dial through. */
  list: (query, options) => api.get('/voices', { ...options, query }),
  models: (options) => api.get('/voices/models', options),
};

export const processes = {
  list: (options) => api.get('/processes', options),
  variables: (options) => api.get('/processes/variables', options),
  get: (id, options) => api.get(`/processes/${id}`, options),
  create: (payload) => api.post('/processes', payload),
  update: (id, payload) => api.put(`/processes/${id}`, payload),
  sync: (id) => api.post(`/processes/${id}/sync`),
  remove: (id) => api.delete(`/processes/${id}`),
};

export const telephony = {
  token: () => api.post('/telephony/token'),
  callerIds: (options) => api.get('/telephony/caller-ids', options),
  testDevice: () => api.post('/telephony/device/test'),
};

export const health = {
  readiness: (options) => api.get('/health/ready', options),
};
