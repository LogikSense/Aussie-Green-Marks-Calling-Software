# AGM Voice CRM — what is delivered, against the proposal

Source: `docs/AGM Voice CRM Proposal 2.pdf`. Same sections, same order, same bullets.
Each line was checked in the code on 2026-09-21, not taken from the document.

Legend: ✅ built and covered by tests · ⚠️ built with a qualification stated on the line · ❌ not built

---

## 1. Human Calling System

- ✅ Make outbound calls — a person calls from **their own device**: their mobile or landline, a desk phone / PBX extension, or the browser softphone. Their device rings first from the business number ("connecting you to Priya Nair, press 1"), then the customer is rung; both legs sit in a recorded bridge, so the call is in history, recorded, billed, and can be held, transferred and supervised like an AI call. Built 2026-09-24 on Twilio; the customer sees a Twilio number the organisation owns (see `docs/HUMAN_CALLING_ANALYSIS.md` for using Crazytel numbers via BYOC).
- ✅ Receive inbound calls — an inbound call is answered by the **AI agent** by default (see §2). A Twilio number set to *rings the assigned person* rings that person's device (phone, desk phone or browser) into a recorded bridge, with a spoken message to the caller if nobody accepts within the ring timeout; recorded and in history either way. SignalWire numbers cannot yet ring a person (they answer with a message).
- ✅ Hold and resume calls — a real carrier hold on the conference leg; the other party hears hold music.
- ✅ Mute and unmute calls.
- ✅ Blind (cold) call transfers — to a colleague, a phone number, or a SIP address (PBX extension/queue), from the live-calls screen and from the agent's own call.
- ✅ Warm (consult) call transfers — consult first, then connect the caller or take them back; same three kinds of destination.
- ✅ Multiple business phone numbers — per organisation, each assigned to a person, to the AI pool, or held spare.

## 2. AI Voice Agents

- ✅ AI outbound calling — through Vapi (organisation's own key) or SignalWire (platform), with the organisation's prompt.
- ✅ AI voice selection — ElevenLabs voices, chosen from the live catalogue per campaign or as the organisation default; stock voices on any engine, the organisation's own cloned voices on Vapi.
- ✅ Custom AI instructions and prompts — as **call processes** the organisation sets up itself under *Call processes*: purpose, script, opening line, voice, hand-offs and the answers the agent must capture. One process is used by campaigns, single calls and inbound numbers, with an organisation default. On Vapi the platform creates and updates the matching assistant (and its answer output and hand-off tool) on every save and flags an edit made inside Vapi, so nobody uses Vapi's dashboard; on SignalWire it is sent with each call. Contact details, including any extra columns kept from an import, fill `{{placeholders}}` in the script. Captured answers are stored on the call, shown in its detail, sent in webhooks, and testable by rules. Built 2026-10-08 for the client's request to add new AI calling processes without development.
- ✅ Phone number assignment to AI agents — an explicit *AI agents* assignment; a person's number is never dialled by a campaign.
- ✅ AI campaign execution — see §3.
- ⚠️ Inbound conversations — the AI answers inbound calls on SignalWire numbers, in the chosen voice, with hand-off to a person; recorded with transcript and outcome. Crazytel numbers can take inbound AI through Vapi once the number is connected; Twilio numbers cannot host the agent (a Twilio number is set to a person or out of service). Inbound transcripts need `PUBLIC_BASE_URL`.

## 3. Outbound Calling Campaigns

- ✅ Contact list selection — by chosen contacts or all; unreachable contacts reported, not added.
- ✅ Automated call scheduling — the worker claims leads with `SELECT … FOR UPDATE SKIP LOCKED`; several workers never double-dial.
- ✅ AI call dispatching — per-campaign engine, voice and hand-offs.
- ✅ Retry management — attempts, backoff and retryability from the outcome (a disconnected number is not retried; a busy signal is).
- ✅ Timezone-aware calling — the contact's own zone, inferred from the number when not set.
- ✅ Call window scheduling — hours and days, in the contact's zone; a campaign with no days selected dials nobody.
- ✅ Campaign tracking and management — draft / running / paused / completed, progress, lead states with reasons, pacing (concurrency and calls per minute).

## 4. Customer CRM

- ✅ Customer database — per organisation; `external_id` unique per organisation, not globally.
- ✅ Customer profiles.
- ✅ Contact management — add, import, edit, delete; a changed number is parsed like a new one.
- ✅ Customer notes — attributed to their author; removable by the author or an administrator; never read by the agent.
- ✅ Customer interaction history — one timeline per contact: calls (with outcome, duration, transcript/recording), hand-offs, notes. Inbox conversations are on the inbox screen, not in this timeline (they live at Chatwoot).
- ✅ Search and filtering — name, email, phone, reference, status, unreachable-only.
- ✅ Centralised customer records — an inbound caller who is not yet a contact becomes one automatically.

## 5. Customer Communications Inbox

The inbox is the organisation's own **Chatwoot** account. WhatsApp Business, Facebook Messenger and the website widget are connected *inside Chatwoot* (Chatwoot holds the Meta credentials); this platform connects to Chatwoot with the organisation's URL, account ID and access token under Settings, and then reads and answers those conversations from one screen. No platform-level key exists for it, so nothing goes in `.env` beyond adding the Chatwoot host to the outbound allowlist.

- ✅ Website chat — a Chatwoot website inbox.
- ✅ WhatsApp Business integration — a Chatwoot WhatsApp inbox (Meta Cloud API, 360dialog or Twilio, set up in Chatwoot).
- ✅ Facebook Messenger integration — a Chatwoot Facebook inbox.
- ✅ Conversations are read and replied to from one screen, labelled by channel (WhatsApp / Messenger / Instagram / SMS / email / web chat), refreshed every 15 seconds; a conversation whose phone number matches a contact links through to that contact's history.
- ✅ New contacts — Chatwoot's `contact_created` / `contact_updated` webhook (signed by Chatwoot, verified per organisation) creates or enriches the contact here; a number already held is enriched, never duplicated.

Verified on 2026-09-20 against Chatwoot's own serialisers and webhook sender, which found and fixed four faults in the pre-existing integration: the channel was read from the wrong place (every chat showed as "Other channel"), the webhook payload was expected under a `contact` key Chatwoot never sends, the signature check used a scheme Chatwoot does not use, and the webhook secret could not be entered anywhere. The Chatwoot client now goes through the same egress guard as every other tenant-supplied URL. Still true: no live Chatwoot account has been connected from this code yet.

## 6. Phone Number Management

- ✅ Search available phone numbers — Twilio, Telnyx, SignalWire (by area code) and Crazytel (by Australian state, city and number type — the controls follow what the carrier honours).
- ✅ Purchase phone numbers — Crazytel numbers require the registered service address and account holder first (emergency-services registration), collected under Settings.
- ✅ Assign numbers to users.
- ✅ Assign numbers to AI agents.
- ✅ Release unwanted numbers — the voice engine is detached first.
- ✅ Replace numbers when required — see §7.
- ✅ Manage multiple business numbers — with health, assignment, inbound policy and connection state per number.

## 7. Number Reputation Management

- ✅ Mark numbers for replacement — record a complaint, or rotate on demand.
- ✅ Remove numbers from active use — hold as spare.
- ✅ Release numbers through the telecommunications provider.
- ✅ Assign replacement numbers — a spare is used first; otherwise a like-for-like number is bought, registered and connected before the old one is released, so the agent is never left without a caller ID.
- ✅ Continue business operations with minimal disruption.

Beyond the proposal's *Important Note*: the platform **does** score every number from evidence — answer rate (shrunk toward the organisation's baseline), complaints, carrier blocks, attestation — explains each score in words, and rotates automatically on the organisation's threshold, capped per day. The note's caveat still holds: carrier spam *classification* is not detected.

## 8. Call Recordings & Transcripts

- ⚠️ Call recording storage — recordings are linked from the provider, not copied; retention is the provider's. Copying to object storage with a retention policy is designed and awaiting the decision on where to store.
- ✅ Recording playback — in the call detail, with download.
- ✅ Conversation transcripts — from Vapi and from SignalWire's end-of-call report, inbound and outbound.
- ✅ Searchable call history — by number, outcome, status, direction, campaign, contact.
- ✅ Historical customer interactions — the contact timeline (§4).
- ✅ Call review capabilities — outcome in plain language, summary, sentiment when the engine reported one.

## 9. Reporting & Analytics

- ✅ Campaign reporting — progress, connect rate, talk time, leads by state.
- ✅ Call activity reporting — series over time, outcomes.
- ✅ Agent performance reporting.
- ✅ Call outcome tracking — one shared vocabulary; a platform fault is never counted against a number or a contact.
- ⚠️ Customer interaction reporting — per contact (the timeline) and in aggregate (contact summary); there is no separate customer-level report screen.
- ✅ Operational dashboards — figures shown as "not measured" rather than zero when there is no evidence.
- ✅ Historical analytics.

## 10. Integrations & Automation

- ✅ API key generation — shown once, stored as a hash.
- ✅ API management — list, expiry, revoke, last used.
- ✅ Webhook support — ten events, signed (`X-Webhook-Signature`, HMAC-SHA256 over timestamp and body), retried with backoff, every attempt visible with *Send again*, test event from Settings.
- ✅ Workflow automation — as **rules**: when *event*, if *conditions*, then add to campaign / set contact status / add to do-not-call / send to webhook. Each rule reads as one sentence; a run log answers "why didn't it fire?".
- ✅ Third-party integrations — Vapi, SignalWire, Twilio, Telnyx, Crazytel, ElevenLabs, Chatwoot, any SIP PBX (FreePBX) for hand-off, contact-source endpoint import.
- ✅ Event-based triggers — the same events drive both webhooks and rules.
- ✅ Data synchronisation — contact import from spreadsheet or the organisation's own endpoint; outbound sync through webhooks.

## 11. Security & Access Management

- ✅ Secure user authentication — bcrypt, short-lived access tokens, rotating refresh tokens; a replayed refresh token ends the session everywhere.
- ✅ Encrypted user sessions.
- ✅ Organisation-level data separation — every query is tenant-scoped; a cross-organisation id is *not found*, never *forbidden*.
- ✅ Secure API access — rate limits shared across instances; provider webhooks verified before anything is done with them.
- ✅ Multi-tenant architecture.
- ✅ User management — invite, roles, deactivate.
- ✅ Role-based permissions — **complete**, not in progress: Administrator, Supervisor (the proposal's "Manager"), Agent, enforced on every route that needs it.

Also delivered here: tenant credentials encrypted at rest with key rotation; a server-side egress allowlist so a tenant-supplied URL can never reach internal addresses; SIP hand-off targets refused if they carry parameters or point at private space.

## Deliverables

- ✅ Human Calling System — phone-to-phone calling in both directions, on Twilio numbers (§1).
- ✅ AI Voice Agents
- ✅ Outbound Calling Campaigns
- ✅ Customer CRM
- ✅ WhatsApp Business Integration
- ✅ Facebook Messenger Integration
- ✅ Phone Number Management
- ✅ Number Replacement Management
- ✅ Supervisor Dashboard — live calls; listen, whisper, barge in; hold; transfer.
- ⚠️ Call Recordings & Transcripts — recordings linked, not stored (§8).
- ✅ Reporting & Analytics
- ✅ Integrations & Automation
- ✅ Security & Authentication
- ⚠️ Deployment & Configuration — Docker images, `docker compose`, CI (tests, the full migration chain on PostgreSQL, builds) and README are written; the image builds have not yet been run on a machine with Docker available. No cloud-specific deploy, pending the hosting decision.
- ❌ User Training & Handover Documentation — the README covers running and operating the platform; user and administrator guides are not written yet.
- — Post-Deployment Support — a service, not a build item.

## Delivered but not in the proposal

- ElevenLabs voices, chosen per campaign or organisation.
- Crazytel as an Australian carrier, including the SIP trunk connection that lets Vapi dial from Australian numbers.
- Hand-off from the AI to a person on the organisation's own PBX, blind or with a spoken briefing.
- Automatic, evidence-based caller-ID scoring and rotation.
- Inbound policy per number: AI agent, a person, or out of service.
- Signed, retried, inspectable webhooks; event rules with a run log.

## Live verification, 2026-09-23

The first real Crazytel number was bought, trunked and connected to Vapi from this code, which found and fixed six things the documentation alone did not show: purchased numbers count as verified caller IDs; the state list must be the carrier's published codes; an unreadable inventory row must not empty a search; Vapi inbound must be addressed to the trunk-specific host `<credential>.sip.vapi.ai` from all of Crazytel's signalling addresses; Crazytel spells a URI destination `user@host:port` with no `sip:`; and Vapi has to be handed the callback address on the number. **Inbound still does not connect**: by elimination (Crazytel's own echo test answers, Vapi never sees a call on any address) Crazytel is not delivering calls to an external SIP URI. Its documentation says a number may be sent to "an *approved* external SIP URI", and there is no API for that approval. Waiting on Crazytel support for account R108147.

## What has not happened yet

- **No real call has been placed through the current code**, and no ElevenLabs, Crazytel or PBX has been reached: every provider adapter is tested with only its transport replaced, against the providers' documented shapes. The first live campaign is the proof.
- Migrations `0005`–`0010` are written and rehearsed on clones of the production database; they are **not applied** to it.
- The Docker images have not been built (no Docker daemon on the build machine at the time of writing).
