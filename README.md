# Outcalling Platform

AI voice calling for outbound and inbound campaigns. Organisations connect a
voice provider, bring phone numbers, import contacts, and run campaigns that
call those contacts with an AI agent — within the hours they set, at the pace
they set, honouring their own do-not-call list.

---

## Running it locally

**Requirements:** Python 3.11, Node 20+, PostgreSQL 14+.

### Backend

```bash
cd backend
python3.11 -m venv venv && source venv/bin/activate
pip install -r requirements-dev.txt

cp .env.example .env          # then fill in the required values below
alembic upgrade head          # build the schema
uvicorn app.main:app --reload --port 8000
```

Four values are required, and the process refuses to start without them rather
than booting into a state where every request returns 401:

| Setting | How to produce it |
|---|---|
| `DATABASE_URL` | `postgresql://user:password@localhost:5432/outcalling` |
| `JWT_SECRET` | `openssl rand -hex 32` |
| `CREDENTIAL_ENCRYPTION_KEYS` | `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"` |
| `CORS_ALLOWED_ORIGINS` | The frontend origin, e.g. `http://localhost:8080` |

Everything else is optional and degrades explicitly rather than silently.
`python -m app.cli check` reports exactly what the current configuration can
and cannot do.

Two worth understanding:

- **`PUBLIC_BASE_URL`** lets providers call back the moment something happens.
  Without it, outbound call results are reconciled by polling instead — they
  arrive within about a minute rather than instantly, and nothing is lost.
  Inbound calls do need it, because there is nothing to poll for a call that
  has not been placed yet.
- **`REDIS_URL`** makes rate limits hold across instances. On a single process
  the in-memory fallback is equivalent; on more than one it is not a limit.

### Frontend

```bash
npm install
npm run dev                   # http://localhost:8080, proxying /api to :8000
```

### Operator commands

```bash
cd backend && source venv/bin/activate

python -m app.cli check                       # what this deployment can and cannot do
python -m app.cli list-users
python -m app.cli set-password you@example.com   # prompted, never an argument
python -m app.cli create-admin
python -m app.cli set-role them@example.com supervisor
```

A password is always prompted for and never echoed: anything on a command line
is kept in shell history and visible to other processes through `ps`.

### Tests

```bash
cd backend && pytest          # 244 tests
npm test                      # 30 tests
```

---

## How it fits together

```
                    ┌──────────────┐
   browser ────────▶│   API (web)  │──────▶ PostgreSQL
                    │  app.main    │
                    │              │──────▶ Redis      (shared rate limits)
                    │  + dialer    │
                    └──────┬───────┘
                           │
              ┌────────────┼────────────┬─────────────┐
              ▼            ▼            ▼             ▼
            Vapi      SignalWire     Twilio        Telnyx
         (AI agent)  (AI + numbers) (numbers,    (numbers)
                                    conferences)
```

The dialer runs inside the API process by default, so a small deployment is one
service. Set `DIALER_ENABLED=false` to run API-only instances alongside
dedicated workers (`python -m app.workers.dialer`); leads are claimed with
`SELECT … FOR UPDATE SKIP LOCKED`, so any mix of the two is safe.

### Backend layout

| Path | Responsibility |
|---|---|
| `app/core/` | Config, security, tenancy and role dependencies, egress guard, rate limiting, logging |
| `app/models/` | SQLAlchemy models, one module per domain |
| `app/providers/` | One adapter per provider behind two narrow protocols, plus markup builders and webhook signature checks |
| `app/services/` | Business logic — dialer, reputation, billing, calls, supervision, contacts |
| `app/api/v1/` | HTTP routes; thin, and always tenant-scoped |
| `app/workers/` | The dialer worker loop |
| `alembic/` | Migrations. Schema changes are a deploy step, never applied at boot |

### Frontend layout

| Path | Responsibility |
|---|---|
| `src/api/` | The single HTTP client (auth, refresh-on-401, error normalisation) and the endpoint surface |
| `src/auth/` | Session state and role helpers |
| `src/hooks/` | `useQuery` / `useMutation` / pagination |
| `src/components/` | Shared interface primitives, layout, charts |
| `src/pages/` | One module per screen |

---

## Principles this codebase holds to

These are not aspirations; they are enforced by tests, and each exists because
its opposite was previously shipped.

**Nothing is reported that was not measured.** A number with fewer than thirty
scored calls has no health score, and the interface shows an em dash rather
than inventing one. An answer rate with no delivered attempts behind it is
`null`, not `0%`. Sentiment appears only when the voice provider supplied it.

**Provider faults are never charged to the customer or the caller ID.** A call
that fails because a provider had an outage is excluded from answer-rate
denominators and is not billed.

**Tenancy is structural, not remembered.** Routes receive a `TenantScope` and
query through it; a route that forgets is a missing argument at import time
rather than a cross-tenant read at runtime. A record belonging to another
organisation reports "not found", never "forbidden".

**Credit is held before the provider is contacted and settled on real
duration.** A call that never reached the recipient costs nothing.

**Calling is lawful by construction.** Every attempt passes a suppression check
and a calling-window check in the *recipient's* timezone, derived from their
own number when the import carries none.

**Nothing dials itself.** Only a campaign an operator explicitly started is
claimed from; creating one is never a destructive act.

**A call always resolves.** Webhooks are the fast path, not the only path. Any
call that goes quiet is polled and folded in through the same code a callback
would have taken, so billing settles, the lead advances and the caller ID is
scored whether or not the event was ever delivered.

---

## Deploying

`render.yaml` describes the full stack: managed PostgreSQL, a Redis instance
for shared rate limits, the API, and the static frontend.

Two things must be set by hand in the dashboard, because generating them
automatically would be wrong:

- **`CREDENTIAL_ENCRYPTION_KEYS`** — regenerating it makes every stored
  provider credential undecryptable. To rotate, put the new key first and keep
  the previous one listed until every credential has been re-saved.
- **`OUTBOUND_HTTP_ALLOWED_HOSTS`** — the allowlist for URLs tenants can point
  the server at. Empty denies everything, which is the safe default; a tenant's
  CRM endpoint will not be called until its host is listed.

Migrations run as `preDeployCommand`, so two instances starting together cannot
race to alter the same tables.
