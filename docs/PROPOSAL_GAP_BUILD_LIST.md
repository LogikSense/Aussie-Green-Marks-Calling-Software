# Proposal gap — prioritised build list

Source: `docs/AGM Voice CRM Proposal 2.pdf` checked line-by-line against the code on 2026-09-20.
Every item below was verified in the repository, not inferred from the document.

Sizes: **S** ≤ 1 day · **M** 2–3 days · **L** 4–6 days (one engineer, tests included).
"Depends on" refers to items in this list.

---

## Tier 0 — Defects in features the proposal marks ✅ delivered

Fix these before any new feature. Each one is a claim the client can test on day one and watch fail.

An earlier draft of 0.1 had the browser ringing on inbound. That was the wrong model for this product and has been replaced: inbound is answered by the AI agent; a person gets the call only when the agent hands off or the number is deliberately set to a person.

### 0.1 Inbound calls are answered but never recorded — **M**
- **Status (2026-09-20): DONE.** Separate `POST /webhooks/signalwire/inbound` (signed JSON) and Twilio `POST /webhooks/voice/inbound` (signed form); the call is recorded at answer with the caller matched or created as a contact; the inbound agent comes from `dialer.resolve_tenant_agent` (prompt, voice, hand-offs — one resolver for campaigns, manual dials and inbound); SignalWire's real end-of-call report (`call_log`, `post_prompt_data`, microsecond timestamps) is now parsed, which also fixes outbound SWML reports that were arriving with no transcript; per-number `inbound_policy` (AI / person / none) with `POST /numbers/{id}/inbound`, refused with the reason where nothing can run the agent; bridged Vapi numbers get inbound gateways + assistant binding + carrier routing via `carriers.enable_inbound`; `/calls?direction=` and a badge. **Caveats:** inbound transcripts need `PUBLIC_BASE_URL` (there is nothing to poll for an AI report); Crazytel's `uri` route destination format is documented only as a route type and must be confirmed on a live account; migration `0007` sets the two live numbers to `person` because they are assigned to a user — set them to *AI agent answers* under Numbers once that is the intent.
- **State.** Inbound is an *AI* conversation in this product, not a browser one; nobody sits at a softphone waiting. Today:
  - **SignalWire numbers:** the AI answers (correct) but **no `Call` row is created** for the inbound leg — `create_call` only ever writes `OUTBOUND`. When SignalWire posts the transcript and outcome back, the report webhook finds no call and drops it. Inbound conversations happen and vanish: no history, no transcript, no recording, no hand-off record, no contact match.
  - The inbound SWML is built from the prompt alone — **no voice, no hand-off destinations** — so an inbound caller gets the default voice and cannot be passed to a person.
  - **Twilio numbers:** routed to the assigned user's browser softphone. Wrong design for this product, and Twilio cannot run the agent.
  - **Vapi / CrazyTel numbers:** the trunk is registered outbound-only (`inboundEnabled: false`); inbound is not answered at all.
  - Callers are not matched to contacts, and `/calls` has no direction filter — inbound would be invisible in the list even if recorded.
- **Build.**
  - Record the inbound leg at answer time: `create_call(direction=INBOUND, from=caller, to=our number, provider_call_id=<inbound call id>)`, contact matched by `phone_e164` (create a contact when unknown, flagged `source=inbound`). The existing report/status webhooks then land on a real row — transcript, recording, outcome, billing and reputation all work unchanged.
  - Build the inbound SWML through the same resolver the dialer uses (`resolve_agent`), so the organisation's voice and hand-off destinations apply to inbound exactly as to outbound. Hand-off from an inbound call to the PBX is then already built.
  - Per-number inbound policy in the numbers screen: **AI agent** (default) / **a person** (ring a user, or a SIP address on the PBX) / **not in service**. Replaces the implicit "assigned user gets it".
  - Engines: SignalWire native. **Vapi via CrazyTel:** register the trunk with `inboundEnabled: true` and route the DID at the carrier to Vapi's inbound SIP URI, assistant bound on the number — a real but bounded piece of work, and the only way an AU DID takes inbound AI. **Twilio:** cannot host the agent; a Twilio number with the AI policy forwards to a SignalWire/CrazyTel number, or the policy is refused for it with the reason.
  - Call history: direction filter and an Inbound / Outbound badge in the list; inbound calls appear on the contact's timeline (1.3).
- **Files.** `api/v1/webhooks.py` (`inbound_voice`), `services/calls.py` (`create_call` direction), `services/contacts.py` (lookup-or-create by phone), `providers/vapi.py` (`register_trunk` inbound), `providers/crazytel.py` (`route_number` → URI), `models/telephony.py` + migration (inbound policy), `api/v1/numbers.py`, `CallsPage.jsx`, `NumbersPage.jsx`, tests.
- **Accept.** Ring a SignalWire number → the AI answers in the chosen voice → the call appears in history as Inbound with transcript and recording, matched to the contact → asking for a person hands the call to the PBX and a transfer row is written. A Vapi/CrazyTel number does the same once its DID is routed. A number set to "a person" rings that person's device or SIP address; the browser is one of the possible devices, not the design.

### 0.2 AI campaigns dial from humans' assigned numbers — **S**
- **Status (2026-09-20): DONE.** `NumberAssignment` (agent / ai); the dialling pool is AI-assigned or unassigned numbers only; assign control on the numbers screen (person / AI agents / unassigned); supervisors can read the team to do it; migration `0006` renames the live `primary` value. **Note:** the client's two numbers are assigned to user #1 and so leave the AI pool — assign one to *AI agents* before running a campaign.
- **State.** `dialer.select_caller_id` filters on status/spare/health only. A number assigned to an agent's softphone is in the AI pool, so a customer can be rung by the AI from the number they then call back to reach a person.
- **Build.** Make the pool explicit: `assignment_type = "ai"` as a first-class assignment (alongside `"primary"` for a user). `select_caller_id` selects `assignment_type = "ai" OR (assigned_to_user_id IS NULL AND assignment_type IS NULL)`. Numbers UI: assign to a user *or* to "AI agents". Migration: data fix that leaves current rows unchanged (unassigned stays in pool).
- **Files.** `services/dialer.py`, `api/v1/numbers.py`, `schemas` (`AssignNumberRequest`), `NumbersPage.jsx`, `tests/test_dialer.py`.
- **Accept.** A number assigned to a user is never chosen by `select_caller_id`; one assigned to AI is; rotation preserves the assignment.

### 0.3 Automatic number rotation never runs — **S**
- **Status (2026-09-20): DONE.** `numbers.run_rotation_pass` on the worker's own cadence (`ROTATION_INTERVAL_SECONDS`, default 15 min) using the same `should_rotate` judgement as the manual button; capped per organisation per day (`ROTATION_MAX_PER_TENANT_PER_DAY`, default 2) counted from the audit trail so manual rotations count too; one failure does not stop the pass.
- **State.** `numbers.should_rotate` and the `auto_rotation_enabled` / `min_health_threshold` settings exist and are read by the *manual* `POST /numbers/{id}/rotate` only. No worker evaluates numbers on a schedule.
- **Build.** A reputation pass in `workers/dialer.py` (same loop, its own interval): for each tenant with auto-rotation on, evaluate active numbers, rotate those `should_rotate` says are due, at most N per tenant per day (rotation spends money) — N as a setting, default 2. Audit row per rotation (already exists in `rotate`).
- **Files.** `workers/dialer.py`, `services/numbers.py` (a `run_rotation_pass`), `core/config.py`, tests.
- **Accept.** A number pushed below threshold by recorded outcomes is replaced without operator action; a healthy one never is; the daily cap holds.

---

## Tier 1 — Small features the proposal marks ✅ that do not exist

### 1.1 Edit a contact — **S**
- **Status (2026-09-20): DONE.** `PATCH /contacts/{id}` and an edit dialog on row click; a changed number is parsed like a new one and saved with the reason when unreachable, so a typo can be fixed a digit at a time; the import key is not editable.
- **State.** Contacts: create, import, delete. No `PATCH`, no edit screen. A misspelt name is permanent.
- **Build.** `PATCH /contacts/{id}` (name, phone, email, address, timezone, status, attributes). Phone changes re-normalise through `core/phone` and re-check the do-not-call list. Edit dialog on `ContactsPage`.
- **Files.** `api/v1/contacts.py`, `services/contacts.py`, `schemas` (`ContactUpdateRequest`), `ContactsPage.jsx`, tests.
- **Depends on.** —

### 1.2 Customer notes — **M**
- **Status (2026-09-21): DONE.** `customer_notes` table (migration `0008`), `GET/POST /contacts/{id}/notes`, `DELETE` by the author or an administrator; notes panel in the contact dialog. Notes are data about the customer and are never read by any prompt.
- **State.** No notes on `Customer` (the `note` column found is on the do-not-call list).
- **Build.** `customer_notes` table: `tenant_id`, `customer_id`, `author_user_id`, `body`, `created_at`; migration. `GET/POST /contacts/{id}/notes`, `DELETE` (author or admin). Notes panel on the contact screen. Notes are *data*: never passed into an agent prompt.
- **Files.** `models/crm.py`, migration `0006`, `api/v1/contacts.py`, `ContactsPage.jsx`, tests.
- **Depends on.** 1.3 for placement (build together).

### 1.3 Per-contact interaction history — **S**
- **Status (2026-09-21): DONE.** `GET /contacts/{id}/history` — calls, hand-offs and notes as **one** timeline, paged in SQL by a `UNION ALL` over (kind, id, at) so page two is the next slice of the merged list; only the rows on the page are hydrated. Contact dialog gained Details / History / Notes tabs. **Not included:** inbox conversations — they live at Chatwoot and are fetched live, so they cannot be paged with stored rows without a store of our own; the inbox screen remains the place for them.
- **State.** `/calls?contact_id=` exists; the contact screen shows only `last_contacted_at`.
- **Build.** Contact detail drawer: timeline of calls (outcome, duration, recording/transcript link), hand-offs (`call_transfer_logs` by call), notes, inbox conversations if Chatwoot has the contact. One endpoint `GET /contacts/{id}/history` assembling these, paginated.
- **Files.** `api/v1/contacts.py`, `services/contacts.py`, `ContactsPage.jsx`, tests.
- **Depends on.** —

### 1.4 Transfer controls on live calls — **M**
- **Status (2026-09-21): DONE.** One `TransferDialog` on every live call (supervision) and on the agent's own call (softphone): colleague / phone number / SIP address, straight-through or warm (consult, then connect or take the caller back). Saved hand-off destinations — the campaign's, then the organisation's — are offered as presets. **Note:** colleagues are listed for supervisors only (the team list is supervisor-readable); an agent transfers to a number or a SIP address.
- **State.** `/supervision/transfer/blind` and `/warm` (+ SIP targets) exist; nothing in the UI calls them. Warm-transfer completion (`/warm/complete`) likewise.
- **Build.** On `SupervisionPage` live-call cards and on the agent's own active call in `DialerPage`: Transfer → colleague (from `/auth/users`), number, or SIP address (with the saved hand-off destinations offered as presets). Warm flow: Consult → Complete / Cancel, driven by transfer status.
- **Files.** `SupervisionPage.jsx`, `DialerPage.jsx`, `api/endpoints.js` (already has the calls), tests.
- **Depends on.** — (0.1 makes it usable from the agent's side)

---

## Tier 2 — Missing and substantial

### 2.1 Outbound webhooks — **L**
- **Status (2026-09-21): DONE.** `WebhookEvent` catalogue (ten events, described once in `services/events.py`); `webhook_deliveries` table (migration `0009`) written inside the transaction that produced the event; delivery through the existing egress guard, signed `X-Webhook-Signature: t=<ts>,v1=<HMAC-SHA256(secret, ts.body)>` over the exact bytes sent (`core/http.fetch` gained `content=`), exponential backoff with jitter, `WEBHOOK_MAX_ATTEMPTS` then failed; a `410` and our own allowlist refusal fail immediately because retrying cannot help; `wallet.low` fires on a downward crossing of a per-organisation threshold, once, and re-arms on top-up. Settings: endpoint, signing secret, event picker from the catalogue, low-balance threshold, delivery log with redeliver, and a test event delivered inline. Raised from: call finalisation, every hand-off (agent or person), campaign start/pause/complete, contact create (manual and inbound) and import, number rotation, wallet. **Caveats:** the receiver's host must be on `OUTBOUND_HTTP_ALLOWED_HOSTS` (the guard refuses otherwise, and the log says so); delivery happens in the dialer worker, so an API-only instance queues and never sends; one endpoint per organisation.
- **State.** `webhook_url` and `webhook_secret` are stored and SSRF-validated; **no event is ever dispatched**. Section 10 of the proposal ("Webhook support", "Event-based triggers") is currently a form field.
- **Build.**
  - Event catalogue as an enum, emitted from the services that already know when things happen: `call.completed`, `call.handed_off`, `campaign.started/completed`, `contact.created/imported`, `number.rotated`, `wallet.low`.
  - `webhook_deliveries` table: event, payload, attempt count, next attempt, last status/response — durable, so a tenant outage does not lose events.
  - Delivery worker: HMAC-SHA256 signature header over the body with the tenant's secret, timestamp header, retries with exponential backoff and a cap, through `core/http.fetch` (host allowlist, resolved-IP checks — already built).
  - Settings UI: event picker, recent deliveries with status, "redeliver".
- **Files.** new `services/events.py`, `workers/webhooks.py`, `models`, migration, `api/v1/settings.py` (+ `/settings/webhooks/deliveries`), `SettingsPage.jsx`, tests.
- **Depends on.** — (unblocks 2.2)

### 2.2 "Workflow automation" — **decide, then M**
- **Status (2026-09-21): DONE, as rules.** `automation_rules` + `automation_runs` (migration `0010`). A rule is one event, a flat list of conditions that must all hold (`eq/neq/in/not_in/gt/gte/lt/lte/contains/exists/not_exists`, dot paths, case-insensitive strings), and one action the product already performs: add to campaign, set contact status, add to do-not-call, send this event to the webhook. Evaluated inside the transaction that raised the event, each rule in a savepoint so a failing rule writes a failed run and the call/campaign/contact operation completes regardless. No rule action raises an event, so a rule cannot trigger a rule (the webhook re-emit is marked not to evaluate). The fields a rule may test are read from each event's data schema (`EVENT_DATA_SCHEMAS`), nested one level, so an event whose payload grows offers its new fields without code; which actions fit an event follows whether it names a contact (`EVENT_CONTACT_FIELD`). Lead-adding was extracted to `services/campaign_leads.py` and is shared by the route and the rule. Contact status vocabulary is the organisation's own (`GET /contacts/statuses`). Rules page: sentence per rule, catalogue-driven editor, run log answering "why didn't my rule fire?". Admins write, supervisors read. Ceiling `AUTOMATION_MAX_RULES_PER_TENANT` (50).
- **State.** Nothing. The proposal's wording implies a rules engine.
- **Recommendation.** Do not build a general workflow engine. Deliver **rules**: *when* `<event>` *if* `<simple condition>` *then* `<action>` — actions limited to what the product already does: add contact to campaign, set contact status, add to do-not-call, send webhook. That covers the plausible client asks ("voicemail twice → move to follow-up campaign") without a designer nobody asked for.
- **Depends on.** 2.1 (events are the trigger source).

### 2.3 Recording retention — **M**, or disclose
- **Status: awaiting decision.** Needs the client to choose hosted object storage (ours or theirs) or a wording change.
- **State.** `recording_url` is a link to the provider's copy. Vapi/SignalWire URLs can expire; audio leaves with the provider account. The proposal says "storage".
- **Build (if retention is required).** On call finalisation, copy the audio to S3-compatible object storage under the tenant prefix; serve via short-lived signed URLs; retention policy per tenant (days) with a purge pass. Env: bucket, credentials, retention default.
- **Alternative.** Change the proposal wording to "recording access" and state the provider's retention.
- **Depends on.** — (needs a storage decision from the client: hosted bucket vs. theirs)

---

## Tier 3 — Deliverables and document corrections

### 3.1 Deployment — **M**
- **Status (2026-09-21): DONE.** `backend/Dockerfile` (multi-stage, wheels built once, non-root, liveness healthcheck; one image for API and worker, chosen by command), web `Dockerfile` (node build → nginx serving the SPA and proxying `/api` same-origin), `docker-compose.yml` (postgres, redis, one-shot `migrate`, `api` with the dialer off, `worker`, `web`, healthchecked dependencies), `.github/workflows/ci.yml` (backend tests; the whole migration chain on a fresh PostgreSQL + `alembic check` + reverse to `0002` and re-apply + `app.cli check`; web tests and build; both images build), `.nvmrc`/`engines`, `README.md`. Fixed on the way: `/api/v1/health/ready` answered 200 while unready — now 503, which is what a load balancer routes on. **Not done:** publishing images to a registry and any cloud-specific deploy — those depend on where the client hosts, which is undecided.
- **State.** `Procfile`, `runtime.txt`, `.env.example`, `python -m app.cli check`. No Dockerfile, no compose, no CI, no README.
- **Build.** `Dockerfile` (backend, frontend static), `docker-compose.yml` (Postgres, Redis, API, worker, web), GitHub Actions: backend tests, frontend tests, build, `alembic check` against a fresh database. README with the exact bring-up steps and the `check` output explained.

### 3.2 Handover documentation — **M**
- **State.** `docs/PRODUCT_AND_TECH_PLAN.md` is an internal engineering plan and partly stale (references a NestJS/Prisma layout that was never built).
- **Build.** User guide per screen (operator-facing), admin guide (Settings: engines, carriers, voices, hand-offs, webhooks), operations runbook (env, migrations, `check`, backups, rotating `CREDENTIAL_ENCRYPTION_KEYS`). Retire or rewrite the plan document.

### 3.3 Proposal corrections (no code)
- **Reputation note is wrong in the client's disfavour.** The platform *does* score numbers from evidence (answer-rate shrinkage, complaints, carrier blocks, attestation) and can rotate on a threshold (after 0.3). Keep the honest caveat that carrier spam *classification* is not detected.
- **"Advanced role-based permissions — In Progress"** is done: admin / supervisor / agent, enforced on 46 routes. The proposal says "Manager"; the product says "Supervisor" — pick one.
- **Not in the proposal but built:** ElevenLabs voices, CrazyTel numbers + trunk bridge, PBX hand-off (FreePBX), caller-ID rotation for Vapi. Add them or they will not be invoiced.
- **"Call recording storage"** → "access" unless 2.3 is built.
- **"Phone number assignment to AI agents"** becomes true only after 0.2.

---

## Suggested order

| Week | Items | Why this order |
|---|---|---|
| 1 | 0.2, 0.3, 1.1, then 0.1 | Everything the client can test on day one and see fail; 0.1 is the one medium item |
| 2 | 1.3 + 1.2, 1.4 | The CRM screen becomes what the proposal describes; transfers become usable |
| 3–4 | 2.1 | The only large item; the whole of §10 hangs on it |
| 5 | 2.2 (rules), 3.1 | Automation on top of events; deployable by someone other than us |
| 6 | 2.3 or wording, 3.2 | Decisions needed from the client first |

Total: roughly 6 engineer-weeks to make every ✅ in the proposal true, excluding 2.3 which needs a client decision.

## Standing caveat that applies to all of it

ElevenLabs, CrazyTel and the PBX hand-off have never run against a real key, carrier or PBX. Migrations `0005_handoffs` is pending on the real database. Those are not in this list because they are not gaps against the proposal — but they are the first things a real client campaign will exercise.

## Added after the list was written

### 3.4 Human calling — phone to phone — **DONE (2026-09-24)**
Management asked whether staff can make and take ordinary phone calls with customers through the platform. They could not: the browser softphone dialled straight to the carrier with no call record, no recording, and no hold or transfer; a person's own phone could not be reached at all. Built: a device per person (phone / desk phone / browser), click-to-call that rings the person first and the customer second into a recorded conference, inbound to a person on the same bridge with a spoken fallback, hold / transfer / supervision on those calls through the existing conference machinery, credit held before dialling and returned when the agent never picked up, a signed proxy for the carrier's recordings, and a Human / AI distinction in history. Carrier: Twilio. See `docs/HUMAN_CALLING_ANALYSIS.md`.

### 3.5 Self-service AI calling processes — **DONE (2026-10-08)**
Client request: set up a new AI calling process from the portal — script, purpose/workflow, configuration — without new development and without Vapi's dashboard. Built as *Call processes*: a reusable definition (purpose, script with contact `{{placeholders}}`, opening line, voice, hand-offs, answers to capture with types) used by campaigns, single calls and inbound numbers, plus an organisation default. Vapi: the platform owns the assistant, structured output and hand-off tool, rewrites them on every save, and reports drift. SignalWire: inline per call, answers via the post-prompt. Imports now keep unrecognised columns as contact details. Answers land on the call (`answers`), in webhooks and as rule fields. Migration `0013_call_processes`. Not yet proven with a live call. Campaigns and settings configured before processes keep working unchanged.
