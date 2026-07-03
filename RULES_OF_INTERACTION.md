# Rules of Interaction — Kiosk ↔ QR Payment Service (YooKassa-style)

How the kiosk must authenticate and communicate with the QR payment provider, so the same
code works against **this mock** and **real YooKassa** in production. Contract details:
[QRREADME.md](QRREADME.md) · config: [QRCONFIG.md](QRCONFIG.md) · spec:
[docs/QR_PAYMENT_SPEC.md](docs/QR_PAYMENT_SPEC.md).

---

## 1. Credentials & the mock → production swap

Authentication is **HTTP Basic** (`Authorization: Basic base64("<shopId>:<secretKey>")`).
The **algorithm is identical** for the mock and real YooKassa — only the credentials and
base URL change:

| | Base URL | shopId (username) | secretKey (password) |
|---|---|---|---|
| **Mock (now)** | `https://unified-mocks-service-production.up.railway.app/mocks/QRFirtsProvider` | any value | `test-secret` |
| **Real YooKassa (prod)** | `https://api.yookassa.ru/v3` | your real shopId | your real secret key |

- The mock's secret is `QR_API_KEY` (default `test-secret`; overridable via env). Any
  `shopId` is accepted by the mock; only the secret is checked.
- Going to production = **replace the secret with the real YooKassa key + switch the base
  URL**. No change to the auth logic. Keep the key in secrets/env, never in code.

## 2. Kiosk → service (outbound requests): authenticate EVERY request

YooKassa is **stateless** — no login, no session, no token/refresh. Send the Basic auth
header on **every single call**:

- `POST /payments` (create), `GET /payments/{id}` (poll), `POST /refunds` — **all** carry
  `Authorization: Basic …`.
- One credential pair, re-sent per request. There is no "authenticate once then reuse a
  session" — treat each request as independently authenticated.
- Also send `Content-Type: application/json` on POSTs. `Idempotence-Key` (UUID v4) is
  recommended for real YooKassa POSTs (the mock accepts but ignores it).

## 3. Service → kiosk (inbound webhooks): NOT authenticated — defend your endpoint

YooKassa does **not** authenticate to your server. Webhook POSTs arrive **without** any
secret or signature (the mock's callback is the same — unauthenticated). Therefore the
kiosk must protect its webhook endpoint itself:

1. **IP allowlist** — accept webhook POSTs only from YooKassa's published notification IP
   ranges: https://yookassa.ru/developers/using-api/webhooks#ip
2. **Never trust the webhook body — re-fetch.** Treat the webhook as only a "something
   changed" ping. On receipt, call `GET /payments/{id}` (authenticated, §2) and act on
   **that** authoritative status — not on the payload you were sent.
3. Serve the endpoint over **HTTPS**; an unguessable path helps but is not the real
   defense. IP allowlist + re-fetch is.
4. Reply **2xx** quickly and **ignore unknown / already-processed** payment ids
   (idempotent handling — the same event may arrive more than once).

## 4. Source of truth: polling

Because webhooks are unauthenticated and best-effort, **polling `GET /payments/{id}` is the
source of truth**:

- After create (`pending`), poll (~every 2s) until a terminal status (`succeeded` /
  `canceled`), or handle the webhook by re-fetching (§3.2).
- Do **not** finalize an order based solely on a received webhook body.
- Build the kiosk to work **with or without** webhooks — polling alone is sufficient.

## 5. Summary

| Direction | Auth | Rule |
|---|---|---|
| Kiosk → service | **HTTP Basic on every request** | create / poll / refund all authenticated; stateless, no session |
| Service → kiosk (webhook) | **none** (unauthenticated) | defend with IP allowlist + re-fetch via `GET`; never trust the body |
| Production swap | same Basic algorithm | swap `test-secret` → real YooKassa key, and base URL → `api.yookassa.ru/v3` |
| Source of truth | — | **poll `GET /payments/{id}`**; webhooks are only a hint |
