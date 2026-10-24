# Human manual calling — what exists, what does not, how to build it

Question from management (2026-09-24): can staff make and take ordinary
phone-to-phone calls with customers through the platform — a person on each
end, like calling from a mobile or landline — with the call recorded and in
the customer's history?

Checked in the code on 2026-09-24, not from documents.

> **Built the same day.** Sections A–F below were implemented on Twilio as
> recommended: `services/human_calls.py`, `POST /calls/human`, the
> `/webhooks/voice/human/{id}/…` callbacks, `PATCH /auth/me` for the person's
> device, `POST /telephony/device/test`, the signed recording proxy, migration
> `0012_human_calling`, the Dialer's *Call myself* panel with the browser
> answering as a device, Settings › My device, the Human/AI badge and filter.
> Covered by `tests/test_human_calls.py` and `src/__tests__/dialer.test.jsx`.
> Not yet done: SignalWire parity and the Twilio BYOC trunk to Crazytel; no
> live human call has been placed from this code yet.

## Short answer

**Partially, and less than the status document claimed.** A staff member can
talk to a customer today only through a *browser* softphone on a Twilio number,
and that call is not written to call history, not recorded, and cannot be put
on hold or transferred. A staff member's *own phone* (mobile, landline, desk
phone) is not reachable by the platform in either direction. Nothing lets a
person call from, or be reached on, an Australian Crazytel number.

## What the platform does today

| Path | Exists | Detail |
|---|---|---|
| AI calls a customer (campaign or single dial) | Yes | Vapi or SignalWire places the call; the AI talks; recorded, transcribed, in history. |
| AI answers an inbound call | Yes | SignalWire numbers; Crazytel numbers via Vapi once Crazytel approves the URI route. |
| AI hands a live call to a person | Yes | To a phone number, a colleague's browser, or a PBX SIP address. |
| Staff talks from the **browser** (WebRTC) | Partly | `DialerPage` "Talk yourself": Twilio Voice SDK dials the customer from a Twilio number the organisation owns. |
| Staff talks from **their own phone** | No | No field holds a staff member's phone; no code dials a staff device; no two-leg bridge. |
| Inbound rings a **person** | Broken | Twilio numbers set to "rings the assigned person" dial the person's browser identity, but the browser never registers an incoming-call handler. SignalWire numbers answer "not set up to reach a person yet". |
| Hold / transfer / supervision on a human call | No | The conference-based hold, transfer, listen, whisper and barge only work on a call that has a row; the browser call has none, so the dialer's Hold and Transfer buttons are permanently disabled (`activeCallId` is never set). |

### The browser softphone, precisely

- Placing: `POST /telephony/token` mints a Twilio Voice SDK token for the
  signed-in user; the browser connects with `To` and `CallerId`; Twilio asks
  `POST /webhooks/voice/outbound`, which validates the destination and that the
  caller ID is an owned active number, then returns `<Dial><Number>`.
- Not done on that path: no `Call` row is created, so the call is absent from
  history, the contact timeline, reporting and billing; `record` is left off
  the `<Dial>`, so there is no recording; the status callback finds no row and
  drops the events. The proposal status line "recorded like any other" was
  wrong and is corrected in `PROPOSAL_STATUS.md`.
- Requires the **platform's** Twilio account (account SID, API key, TwiML app),
  and a **Twilio** number as caller ID. This deployment has those credentials.
  It cannot use Crazytel, SignalWire or Telnyx numbers.

## What "phone-to-phone" means in market terms

Every contact-centre product that offers this (Aircall, JustCall, RingCentral,
Twilio Flex, Dialpad) does it the same way, and the customer never knows:

1. The staff member has a **device**: their mobile/landline number, a desk-phone
   SIP extension, or the browser. Stored on their user record; they pick which
   is active.
2. **Click-to-call**: the staff member presses *Call* on a contact. The platform
   rings the staff device first (leg A), from the organisation's number, and
   plays a whisper ("Connecting you to Priya Nair, press 1"). On accept it dials
   the customer (leg B) with the organisation's caller ID and joins both legs in
   a recorded bridge. The customer sees the business number, never the staff
   member's personal number.
3. **Inbound to a person**: a number whose policy is *rings a person* dials
   that person's device (or several, in order, with a timeout), from the
   caller's number as caller ID; unanswered goes to a fallback (AI agent,
   voicemail, or a message).
4. Because both legs sit in a bridge/conference, **hold, transfer, listen,
   whisper, barge, recording and history** work exactly as for AI calls, and
   the call is billed and scored like any other outbound call.

The platform already has most of the pieces for step 4: conference-based
supervision and hold, `TransferDialog`, `Call` rows with direction and
initiator, recording playback, the contact timeline.

## How to build it properly

### A. Model

- `User.phone_e164` (their own phone), `User.sip_uri` (desk phone / PBX
  extension), `User.device` = `browser | phone | sip`. Phone parsed and stored
  E.164 like every other number; SIP validated with the existing `validate_sip_uri`.
- `Call` gains nothing new: `direction=outbound`, `initiated_by_user_id`,
  `customer_id`, `from_number` already exist. A `human: bool` or
  `kind = ai | human` column is needed so reporting can separate the two.

### B. Outbound two-leg call — `POST /calls/human`

1. Suppression check (do-not-call), caller-ID choice via the existing
   `dialer.select_caller_id` (a person's assigned number first), `Call` row
   written before anything is dialled.
2. Provider call to the **staff device** with a callback URL carrying the call
   id. The callback returns markup: whisper + gather; on accept, `<Dial>` the
   customer into a conference named for the call, `record=record-from-answer-dual`,
   status callback to the existing `/webhooks/{provider}/status`.
3. Browser device: the same flow, with leg A being `client:<identity>`; the
   softphone gets an `incoming` handler and answers. SIP device: leg A is
   `<Dial><Sip>`.
4. Status callbacks update the row (ringing → in progress → completed, duration,
   recording URL) through the existing `apply_snapshot`; billing holds credit
   like an AI call.

### C. Inbound to a person

Extend the *rings a person* policy: dial the assigned user's device (phone /
SIP / browser) inside a recorded conference, 25-second timeout, then the
fallback the number chooses (AI agent, message). `record_inbound` already
creates the row and the contact.

### D. Which carrier carries the human legs

This is the real decision, because a human call has to be *originated* by a
carrier the platform controls at both legs:

| Option | Caller ID the customer sees | Effort | Notes |
|---|---|---|---|
| **Twilio** (platform account, already configured) | A Twilio number | Lowest: conference, hold, transfer and supervision already run on Twilio | Twilio sells Australian numbers (regulatory bundle required). Crazytel numbers cannot be used as caller ID here without BYOC. |
| **SignalWire** (platform account) | A SignalWire number | Medium: needs a conference/`connect` path in the SignalWire adapter; supervision is Twilio-only today | Australian inventory is thin. |
| **Twilio BYOC over a Crazytel IP-authenticated trunk** | The organisation's **Crazytel** number | Medium, plus carrier work | Crazytel offers IP-authentication trunks; Twilio BYOC needs the carrier to accept Twilio's IPs and present the DID as caller ID. Would also carry *inbound* human calls from Crazytel numbers if Crazytel forwards to Twilio's SIP domain — subject to the same external-URI approval Crazytel is currently withholding. Unverified until tried. |
| Vapi | — | Not possible | Vapi only runs the AI; it has no human leg. |

Recommendation: build B and C on **Twilio** first (fastest, and everything
around it already exists there), with Australian Twilio numbers for the human
caller ID, and pursue **Twilio BYOC to Crazytel** as the second step so human
and AI calls can share the organisation's Crazytel numbers. Do not wait on the
BYOC question to deliver the feature.

### E. Interface

- Contact drawer and dialer: **Call** button → "Ring my phone / my browser /
  my desk phone", showing which number the customer will see.
- Settings › My device: phone number, desk-phone address, which one is active,
  with a "ring me now" test.
- Number detail › *When someone rings it*: "rings <person>", with a fallback
  choice.
- Calls list: a *Human* / *AI* badge and filter.

### F. Fix the existing softphone in the same change

Give the browser call a `Call` row before the bridge, turn recording on, feed
the status callback, set `activeCallId` so Hold and Transfer work, and add the
`incoming` handler. Two days of the estimate below are this.

## Estimate

| Piece | Days |
|---|---|
| Model, migration, settings UI for staff devices | 1 |
| Outbound two-leg call on Twilio (phone, SIP, browser), rows, recording, callbacks, tests | 3 |
| Inbound to a person with fallback, tests | 1.5 |
| Softphone repairs (row, recording, hold/transfer, incoming) | 1 |
| Calls UI: human/AI badge, filters, contact/dialer buttons | 1 |
| SignalWire parity (optional) | 2–3 |
| Twilio BYOC to Crazytel (depends on carriers) | 1 + carrier lead time |

About 7–8 working days for the Twilio-based feature, tested with the transport
faked and then proven with one live call, as with every other provider path.
