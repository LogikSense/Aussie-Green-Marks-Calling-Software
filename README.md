# Outcalling — AI voice calling platform

A multi-tenant platform for outbound and inbound AI calling: campaigns dialled
by an AI agent, hand-off to people on the organisation's own PBX, a browser
softphone, contact CRM, phone-number inventory with reputation-based rotation,
recordings and transcripts, reporting, signed webhooks and event rules.

Every organisation (tenant) has its own users, numbers, contacts, campaigns,
settings and credentials. Nothing is shared across organisations except the
platform's own carrier accounts.

## How it fits together

```
 web (React, nginx) ──/api──▶ api (FastAPI) ──▶ PostgreSQL
                                   │             Redis (shared rate limits)
                                   ▼
                              worker (same image)
                          dial · reconcile · rotate · deliver webhooks

 voice engines : Vapi (tenant key), SignalWire (platform)
 carriers      : Twilio, Telnyx, SignalWire (platform) · Crazytel (tenant key)
 voices        : ElevenLabs   inbox: Chatwoot   PBX hand-off: any SIP (e.g. FreePBX)
```

* **api** serves HTTP only. It never dials.
* **worker** runs the campaign dialer, chases calls whose callback never arrived,
  rotates caller IDs on reputation, and delivers webhooks. **Without a worker
  nothing is called and nothing is delivered.**
* Migrations run as an explicit step, never on container start — two API
  replicas starting together must not race to migrate.

## Run it

### With Docker (recommended)

```sh
cp backend/.env.example backend/.env    # then set the REQUIRED values (below)
docker compose up --build
```

Open http://localhost:8080. The API is on http://localhost:8000; the web
container proxies `/api` to it, so the browser sees one origin.

`docker compose` starts PostgreSQL and Redis, runs `alembic upgrade head` once,
then the API, the worker and the web client. Data lives in the `postgres-data`
volume.

### Locally, for development

Backend (Python 3.11 — see `backend/runtime.txt`):

```sh
cd backend
python -m venv venv && source venv/bin/activate
pip install -r requirements-dev.txt
cp .env.example .env                    # set the REQUIRED values
alembic upgrade head
python -m app.cli check                 # says what this deployment can and cannot do
uvicorn app.main:app --reload --port 8000
```

Web (Node 20 — see `.nvmrc`):

```sh
npm ci
npm run dev                             # http://localhost:8080, proxies /api to :8000
```

In development the API process also runs the worker (`DIALER_ENABLED=true` by
default). In production run it as its own process: `python -m app.workers.dialer`.

## Configuration

Everything is in `backend/.env.example`, with what each value does and what
happens without it. The application **refuses to start** if a required value is
missing, rather than booting into a state where every login returns 401.

Required:

| Variable | What it is |
|---|---|
| `DATABASE_URL` | PostgreSQL (SQLite is for the test suite only) |
| `JWT_SECRET` | ≥ 32 random characters: `openssl rand -hex 32` |
| `CREDENTIAL_ENCRYPTION_KEYS` | Fernet key(s), newest first, for tenant credentials at rest |
| `CORS_ALLOWED_ORIGINS` | Exact origins of the web client (required in production) |

Worth knowing:

* `PUBLIC_BASE_URL` — the HTTPS origin providers call back to. **Required for
  calls a person makes or takes themselves** (the carrier asks it what to do
  when their device answers). Optional for
  outbound (results are then polled, arriving within about a minute), **required
  for inbound AI transcripts and for answering inbound calls at all**.
* `OUTBOUND_HTTP_ALLOWED_HOSTS` — the only hosts the server will call at a
  tenant's request (contact-source imports, **webhook endpoints**, each
  organisation's **Chatwoot** host such as `app.chatwoot.com`). Empty denies
  all; that is the safe default, not a misconfiguration.
* `REDIS_URL` — shared rate limits across instances. Without it limits are per
  process, which is fine for one process and not for production.
* `ENV_FILE` — which dotenv file to read; set empty to read none (the test suite
  and the containers do).

`python -m app.cli check` reports all of this against the live configuration
and flags only genuine problems.

## Database migrations

Alembic, expand/contract. `alembic upgrade head` forward; every migration is
rehearsed reversible except `0002_drop_legacy`, which is the contract step for
the pre-Alembic schema and deliberately does not recreate what it dropped.

CI applies the whole chain to a fresh PostgreSQL, runs `alembic check` (models
and migrations must agree), reverses to `0002` and re-applies.

## Tests

```sh
cd backend && python -m pytest       # SQLite, pins its own environment, no .env needed
npm test                              # vitest, jsdom, StrictMode
```

The backend suite covers the tenancy boundary, provider adapters with only their
transport replaced, billing, reputation, the dialer, inbound, hand-offs,
webhooks and rules. It must pass on a clean checkout: it reads no developer
`.env`.

## Operating it

* **Operator commands:** `python -m app.cli --help` — list users, set roles,
  enable/disable accounts, `check`.
* **Probes:** `/api/v1/health` (liveness, no dependencies) and
  `/api/v1/health/ready` (503 until the database answers).
* **Webhooks:** signed `X-Webhook-Signature: t=<ts>,v1=<HMAC-SHA256(secret, "ts.body")>`
  over the exact bytes sent; retried with backoff; every attempt visible under
  Settings → Webhooks with *Send again*.
* **Rotating credential keys:** put the new Fernet key first in
  `CREDENTIAL_ENCRYPTION_KEYS`, keep the old one listed until every stored
  credential has been re-saved.
* **Providers:** each organisation enters its own Vapi, ElevenLabs and Crazytel
  keys under Settings. Twilio, Telnyx and SignalWire are platform accounts set
  in the environment.

## Repository layout

```
backend/app/api/v1      routes (one module per resource)
backend/app/services    the product's behaviour — dialer, billing, reputation, calls, …
backend/app/providers   voice engines and carriers behind two small contracts
backend/app/models      SQLAlchemy models · alembic/versions migrations
backend/tests           pytest
src/                    React client · src/__tests__ vitest
deploy/                 nginx configuration for the web image
docs/                   proposal gap analysis and build list
```
