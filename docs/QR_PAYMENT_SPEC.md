# QR Payment Mock Specification (YooKassa-style SBP QR)

**Status:** Draft v1
**Service key:** `qr_first_provider`
**Base path:** `/mocks/QRFirtsProvider`
**Models after:** [YooKassa (ЮKassa) Checkout API](https://yookassa.ru/developers/api) — SBP payment with `confirmation.type = qr`

---

## 1. Overview & scope

This spec describes a **stateful, asynchronous** mock of a QR-based payment provider,
modelled on the YooKassa SBP-QR flow. Unlike the existing `/mocks/payment` endpoint
(which blocks and returns a slip in a single call), the QR flow:

1. **Creates** a payment that returns *immediately* with `status: "pending"` and a
   `confirmation_data` string the kiosk encodes into a QR code.
2. Is **confirmed or declined out-of-band** — via the Telegram channel (mock's manual
   mode), or automatically per the configured service mode.
3. On reaching a terminal status, the mock **pushes a status notification to the kiosk**
   (webhook/callback) **and** remains **pollable** by the kiosk
   (`GET .../payments/{id}`) — the kiosk can rely on either or both.
4. Can be **refunded** after it succeeds.
5. Payments live **in memory only** and are **auto-purged after a retention window
   (default 5 min, Telegram-settable)** (no DB).

### In scope (minimal, v1)
- One-stage payments only (`capture: true` semantics — no hold/capture step).
- States: `pending → succeeded | canceled`.
- Endpoints: create payment, get payment (poll), create refund.
- **Outbound status callback** to the kiosk on every terminal transition
  (succeeded / canceled), in addition to polling.
- `Idempotence-Key` header accepted but **ignored** (no DB — test service; see §6).
- Two Telegram-settable timers: **manual confirmation timeout** (default 20s → auto-cancel)
  and **auto-resolve delay** (default 0s, auto modes) — see §4.
- In-memory store with a **Telegram-settable retention (default 5 min)** per payment.
- Telegram control reused from existing services (AUTO_SUCCESS / AUTO_FAILURE /
  MANUAL / SEQUENCE + delay).
- **Pure YooKassa-shaped** payment/refund objects (no legacy `field_90_raw` slip).

### Out of scope (future work)
- Two-stage payments (`waiting_for_capture`, capture/cancel endpoints).
- Real SBP/NSPK QR payloads, receipts (54-FZ), partial captures.
- Persistence across restarts / beyond the retention window (in-memory only).

---

## 2. State model

A new in-memory store holds QR payments keyed by their UUID.

### Payment object (fields as returned by the API — see §3 for exact per-status shapes)
| Field | Type | When present | Notes |
|---|---|---|---|
| `id` | UUID (str) | always | Server-generated on create. Primary key. |
| `status` | enum | always | `pending` \| `succeeded` \| `canceled` |
| `paid` | bool | always | `true` only when `succeeded`. |
| `amount` | object | always | `{ "value": "200.00", "currency": "RUB" }` (currency defaults `RUB`). |
| `created_at` | ISO-8601 | always | UTC. |
| `description` | str \| null | always | Echoed from request; `null` if absent. |
| `metadata` | object | always | Echoed passthrough; `{}` if none. |
| `test` | bool | always | `true`. |
| `confirmation` | object | `pending` | `{ "type": "qr", "confirmation_data": "https://t.me/<bot>?start=<id>" }` (§4). |
| `expires_at` | ISO-8601 | `pending` | `created_at + qr_confirmation_timeout`. |
| `captured_at` | ISO-8601 | `succeeded` | When approved/auto-succeeded. |
| `refundable` | bool | `succeeded`/`canceled` | `true` on succeeded, `false` on canceled. |
| `cancellation_details` | object | `canceled` | `{ "party": "yoo_kassa", "reason": "general_decline" \| "expired_on_confirmation" }`. |

*Internal-only (not returned):* `confirmation_data` (raw string), `refunds` (list of refund
ids), `order_id` (extracted from `metadata.order_id`).

### State transitions
```
             ┌────────────── confirm (Telegram ✅ / AUTO_SUCCESS / SEQUENCE) ──────────────┐
             │                                                                             ▼
        [pending] ──── decline (Telegram ❌ / AUTO_FAILURE) ────────────────────────► [canceled]
             │                                                                             ▲
             └──── 20s timeout, no decision ── reason = expired_on_confirmation ───────────┘

        [succeeded] ──── POST /refunds ────► refund object (payment stays succeeded)
```

- `pending` is the only non-terminal state.
- `succeeded` and `canceled` are terminal and immutable.
- Refunds do **not** change the payment status in v1 (they are separate objects).

---

## 2a. Kiosk backends & authentication

The mock talks to **one logical kiosk backend, reachable at two environments**: a local
dev instance (via an **ngrok** tunnel) and a **Hetzner** instance (via a white/static IP).
Either can send requests, and both are notified of results. A **single shared secret**
(test-grade — no real security) authenticates inbound calls.

### Configuration — **no new Railway env vars required**
All new QR settings have **in-code defaults** (or are derived at runtime / set via
Telegram), so the service runs unchanged on Railway without adding any environment
variables. Env vars, if ever set, only override the defaults.
```
QR_API_KEY          = "test-secret"   # in-code default; single shared inbound secret
QR_REQUIRE_AUTH     = true            # in-code default; toggle inbound auth
KIOSK_CALLBACK_URLS = []              # in-code default empty; set at runtime via Telegram
                                      #   e.g. https://<ngrok>.ngrok.io/qr/callback (local)
                                      #        https://<hetzner-white-ip>/qr/callback
```
- `TELEGRAM_BOT_USERNAME` for the deep link is **derived at runtime** from
  `bot.get_me().username` — **not** an env var.
- `KIOSK_CALLBACK_URLS` change per test (the ngrok URL rotates every session), so they are
  **managed live via the Telegram `/callbacks` command** (§5), not baked into deploy config:
  - `/callbacks` — show current URLs
  - `/callbacks <url1> <url2>` — replace the list (set both, or just one)
  - `/callbacks clear` — remove all (→ polling only)
  Both point at the same kiosk backend in different environments; populate whichever
  you're testing from.
- Existing env vars (`PORT`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_ADMIN_IDS`,
  `TELEGRAM_CHAT_ID`) are untouched.

### Inbound (kiosk → mock) — authenticated
Real YooKassa uses **HTTP Basic auth on every request** (stateless — no session/token):
`Authorization: Basic base64("<shopId>:<secretKey>")`. The mock mirrors this so the kiosk
can authenticate exactly as it would against real YooKassa.

- Either environment may call every endpoint (`/payments`, `/payments/{id}`, `/refunds`).
- Accepted credentials (any of):
  1. **`Authorization: Basic base64(shopId:secretKey)`** — the YooKassa way. Any `shopId`
     is accepted; the `secretKey` must equal `QR_API_KEY`. (`curl -u shop:secret`)
  2. `X-Api-Key: <secret>` — convenience header for quick curl tests.
  3. `Authorization: Bearer <secret>` — also accepted.
- Wrong/missing credentials → **`401 unauthorized`** (see §7). This exists so you can test
  the kiosk's auth wiring.
- `QR_REQUIRE_AUTH` (default `true`) disables the check for quick local testing.
- Stateless & per-request (like YooKassa) — no sessions. The mock doesn't care *which*
  environment sent the request (both get every callback anyway); `shopId` is not validated.

### Outbound (mock → kiosk) — NOT authenticated
- Status callbacks are pushed to **every** URL in `KIOSK_CALLBACK_URLS`, regardless of
  which environment created the payment.
- Outbound callbacks carry **no** auth header (per requirement) — the mock does not
  authenticate itself to the kiosk. *(An environment that doesn't recognise a payment id
  simply ignores that callback.)*

---

## 3. Endpoints

All under `/mocks/QRFirtsProvider`.

### 3.1 Create payment — `POST /mocks/QRFirtsProvider/payments`

**Headers**
| Header | Required | Notes |
|---|---|---|
| `Content-Type: application/json` | yes | |
| `Authorization` | yes* | `Basic base64(shopId:secretKey)` (YooKassa) — or `X-Api-Key: <secret>` / `Bearer <secret>`. Secret must equal `QR_API_KEY` (§2a). Applies to **all** QR endpoints. |
| `Idempotence-Key` | optional | Accepted but **ignored** — no dedup (test mock, no DB; see §6). |

**Request body**
```json
{
  "amount": { "value": "200.00", "currency": "RUB" },
  "capture": true,
  "confirmation": { "type": "qr" },
  "payment_method_data": { "type": "sbp" },
  "description": "Order #30416",
  "metadata": { "order_id": 30416 }
}
```
- **Tolerant** — no strict schema validation. Only the amount matters, and even that is
  best-effort: read from `amount.value`, else the kiosk's `sum` field, else a numeric
  `amount`, else defaults to `"0.00"`. Never returns `400` for a missing/odd amount.
- `amount.currency` defaults to `"RUB"`.
- `capture`, `confirmation.type`, `payment_method_data.type` accepted but ignored (only
  the QR/one-stage path is emulated). Unknown extra fields are ignored.
- `metadata` / `description` echoed back when present.

**Response `200`** — payment in `pending`:
```json
{
  "id": "2419a771-000f-5000-9000-1edaf29243f2",
  "status": "pending",
  "paid": false,
  "amount": { "value": "200.00", "currency": "RUB" },
  "confirmation": {
    "type": "qr",
    "confirmation_data": "https://t.me/zc_edge_connector_bot?start=2419a771-000f-5000-9000-1edaf29243f2"
  },
  "created_at": "2026-07-02T11:10:41.802Z",
  "expires_at": "2026-07-02T11:11:01.802Z",
  "description": "Order #30416",
  "metadata": { "order_id": 30416 },
  "test": true
}
```
> `description` is `null` and `metadata` is `{}` when not supplied. The `start=` payload is
> the full payment UUID (hyphens included).
The kiosk renders `confirmation.confirmation_data` as a QR code. Here it is a **Telegram
deep link** (§4) — scanning it opens the bot to approve/decline the payment.

> **Note on modes:** In AUTO_SUCCESS / AUTO_FAILURE / SEQUENCE, the payment may resolve
> to a terminal status very quickly (or on first poll). In MANUAL mode it stays
> `pending` until a Telegram decision or timeout. Behaviour is driven by the
> `qr_first_provider` service config, identical to other mocks.

### 3.2 Get / poll payment — `GET /mocks/QRFirtsProvider/payments/{id}`

Returns the current payment object. Kiosk polls (~every 2s) until terminal.
**Auth required** (same as §3.1 — Basic / `X-Api-Key` / Bearer).

Every payment object always includes: `id`, `status`, `paid`, `amount{value,currency}`,
`created_at`, `description` (may be `null`), `metadata` (`{}` if none), `test`. Plus, by
status: `pending` → `confirmation{type,confirmation_data}` + `expires_at`; `succeeded` →
`captured_at` + `refundable:true`; `canceled` → `cancellation_details{party,reason}` +
`refundable:false`.

**Response `200` — succeeded:**
```json
{
  "id": "2419a771-000f-5000-9000-1edaf29243f2",
  "status": "succeeded",
  "paid": true,
  "amount": { "value": "200.00", "currency": "RUB" },
  "created_at": "2026-07-02T11:10:41.802Z",
  "captured_at": "2026-07-02T11:10:49.120Z",
  "description": "Order #30416",
  "metadata": { "order_id": 30416 },
  "refundable": true,
  "test": true
}
```

**Response `200` — canceled (fail / admin declined):**
```json
{
  "id": "2419a771-000f-5000-9000-1edaf29243f2",
  "status": "canceled",
  "paid": false,
  "amount": { "value": "200.00", "currency": "RUB" },
  "created_at": "2026-07-02T11:10:41.802Z",
  "cancellation_details": { "party": "yoo_kassa", "reason": "general_decline" },
  "description": "Order #30416",
  "metadata": { "order_id": 30416 },
  "refundable": false,
  "test": true
}
```

**Response `200` — canceled (timeout):**
```json
{
  "id": "2419a771-000f-5000-9000-1edaf29243f2",
  "status": "canceled",
  "paid": false,
  "amount": { "value": "200.00", "currency": "RUB" },
  "created_at": "2026-07-02T11:10:41.802Z",
  "cancellation_details": { "party": "yoo_kassa", "reason": "expired_on_confirmation" },
  "description": "Order #30416",
  "metadata": { "order_id": 30416 },
  "refundable": false,
  "test": true
}
```

> **Three outcomes, two statuses.** `succeeded` = OK. Both **fail** and **timeout** are
> `canceled` — the kiosk reads `cancellation_details.reason` to tell them apart:
> `general_decline` (declined) vs `expired_on_confirmation` (timeout). This matches real
> YooKassa exactly.

**Response `404`** — unknown `id`:
```json
{ "type": "error", "code": "not_found", "description": "Payment not found" }
```

### 3.3 Create refund — `POST /mocks/QRFirtsProvider/refunds`

**Headers:** Auth required (Basic / `X-Api-Key` / Bearer, same as §3.1). `Idempotence-Key`
optional, accepted but **ignored** (see §6). Refunds are **full-amount only** in v1;
`amount` is optional and defaults to the payment's full amount.

**Request body**
```json
{
  "payment_id": "2419a771-000f-5000-9000-1edaf29243f2",
  "amount": { "value": "200.00", "currency": "RUB" }
}
```

**Response `200`**
```json
{
  "id": "216749f7-0016-5000-9000-01aa1e4a1c1e",
  "status": "succeeded",
  "payment_id": "2419a771-000f-5000-9000-1edaf29243f2",
  "amount": { "value": "200.00", "currency": "RUB" },
  "created_at": "2026-07-02T11:15:02.000Z",
  "test": true
}
```

**Errors**
- `404` — `payment_id` unknown.
- `400 invalid_request` — payment not in `succeeded` state (only succeeded payments are
  refundable), or refund amount exceeds payment amount.

---

## 4. Confirmation & timeout

The QR code is **not** an NSPK/bank payload — it is a **Telegram deep link**. Scanning it
opens the bot, which shows the payment sum and two buttons. This is how the "user scans QR
→ confirms in Telegram" flow works.

### confirmation_data = Telegram deep link
On create, `confirmation.confirmation_data` is:
```
https://t.me/<TELEGRAM_BOT_USERNAME>?start=<payment_id>
```
- The kiosk encodes this string into the QR code shown on screen.
- `<payment_id>` is the payment UUID (Telegram `start` payload allows `[A-Za-z0-9_-]`,
  ≤64 chars — a UUID fits). The **sum is not embedded**; the bot reads it from the stored
  payment, so the QR stays short and can't be tampered with.
- Requires `TELEGRAM_BOT_USERNAME` in config.

### MANUAL mode — scan-to-confirm flow
1. Kiosk shows the QR (the deep link).
2. Tester scans it → phone opens Telegram at the bot → taps **Start** →
   bot receives `/start <payment_id>`.
3. Bot looks up the pending payment and replies with its details and inline buttons:
   ```
   📲 QR Payment <payment_id>
   Sum: 200.00 RUB   ·   Order #30416
   [ ✅ Approve ]   [ ❌ Decline ]
   ```
4. Button tap resolves the payment:
   - ✅ → `succeeded` (`paid: true`, `captured_at` set)
   - ❌ → `canceled` (`reason: general_decline`)
   …then the status callback is pushed to the kiosk(s) (§4a).
- If the payment is already terminal/expired when opened, the bot says so instead of
  showing buttons.
- Who may confirm: restricted to `TELEGRAM_ADMIN_IDS` by default (test-grade); can be
  opened to any user via config.

### Two independent QR timers
Create **always returns `pending` immediately** (no response delay). Exactly one timer
then applies, depending on mode:

| Timer | Mode | Meaning | Set via |
|---|---|---|---|
| **Confirmation timeout** (`qr_confirmation_timeout`, default 20s) | MANUAL | wait this long for the Telegram Approve/Decline; if none → `canceled` (`expired_on_confirmation`) | `/qr_timeout` |
| **Auto-resolve delay** (`delay_seconds`, default 0s) | AUTO_SUCCESS / AUTO_FAILURE / SEQUENCE | stay `pending` this long (simulating the user scanning & paying), then resolve to the outcome | `/delay` → QR |

- They never overlap — a payment uses one or the other.
- `expires_at` on the pending object reflects the manual confirmation deadline.
- **AUTO_SUCCESS** → `succeeded`; **AUTO_FAILURE** → `canceled` (`general_decline`);
  **SEQUENCE** alternates per the configured pattern — each after the auto-resolve delay.
- The in-memory TTL is stretched to outlive whichever timer is larger, so there's always
  a poll window after the result.

---

## 4a. Status callback to the kiosk (push)

When a payment reaches a terminal status (`succeeded` or `canceled`, including timeout),
the mock **POSTs a notification to every configured kiosk backend** so they don't have to
wait for the next poll. This mirrors YooKassa webhooks.

**Callback targets** — every URL in `KIOSK_CALLBACK_URLS` (§2a), i.e. **both environments**
(ngrok + Hetzner) are notified for every terminal payment, regardless of origin. No auth
header is sent (see §2a, outbound). If the list is empty, the push is skipped and the
kiosk relies on polling.

**Callback request (mock → kiosk)** — `POST <callback_url>` (sent to each backend):
```json
{
  "event": "payment.succeeded",
  "type": "notification",
  "object": {
    "id": "2419a771-000f-5000-9000-1edaf29243f2",
    "status": "succeeded",
    "paid": true,
    "amount": { "value": "200.00", "currency": "RUB" },
    "created_at": "2026-07-02T11:10:41.802Z",
    "captured_at": "2026-07-02T11:10:49.120Z",
    "description": "Order #30416",
    "metadata": { "order_id": 30416 },
    "refundable": true,
    "test": true
  }
}
```
- **`object` is exactly the payment object from `GET /payments/{id}`** (§3.2) — so a
  `payment.canceled` callback carries `cancellation_details` + `refundable:false` instead of
  `captured_at`. The `refund.succeeded` callback's `object` is the refund object (§3.3).
- `event` is `payment.succeeded` or `payment.canceled` (for both decline and timeout;
  `object.cancellation_details.reason` disambiguates), or `refund.succeeded`.
- Fire-and-forget per URL with a short timeout; delivery is best-effort (no retry/queue in
  v1). Polling remains the source of truth. Each target's failure is logged independently,
  not retried.
- If `KIOSK_CALLBACK_URLS` is empty, the push is skipped and the kiosk relies on polling.

**Telegram mirror (always on).** Independent of any kiosk URL, the mock also sends the
**full payload as-is** to the Telegram bot (zc-edge-connector / `TELEGRAM_ADMIN_IDS`) for
every QR event — **create** (pending), **succeeded**, **canceled** (decline/timeout), and
**refund** — as plain-text JSON. This gives you visibility into the exact webhook body
even when no callback URL is configured. (Other services send a brief summary; QR sends
the whole payload.)

## 4b. Retention (in-memory TTL)

- Payments and refunds are held **in memory only**.
- Retention is **configurable via Telegram (`/qr_ttl`), default 5 min** (`qr_record_ttl`).
  This is how long a payment stays **queryable and refundable** before it's purged.
- Effective TTL is never shorter than the active timer + a poll window:
  **TTL = max(qr_record_ttl, confirmation_timeout + 40s, auto_resolve_delay + 40s)**.
- After purge, `GET /payments/{id}` (and refunds for it) return `404 not_found`.

## 5. Telegram control

The QR service is configurable in Telegram just like the other services (`/config`,
`/config_all`, `/delay`, `/status`), but it is **visually distinct** and carries a **short
description** so it's never confused with the synchronous services.

### Distinct presentation (requirement)
- In every menu the QR service appears with a distinct label + emoji, e.g.
  **`📲 QR (async · SBP)`**, separated from `💳 Payment` / `🧾 Fiscal` / `🖨 Printer` /
  `🍽 KDS`.
- Its config/status screens show a one-line description, e.g.
  *"Async QR payment. Manual = user scans QR → approves/declines in Telegram. Timeout auto-declines."*
- The `/status` line for QR notes it is stateful/async (create → pending → poll/callback),
  unlike the one-shot services.

### Modes (mapped to QR behaviour)
| Mode | Label | QR behaviour |
|---|---|---|
| AUTO_SUCCESS | ✅ Always success | create → `succeeded` immediately (no scan needed) |
| AUTO_FAILURE | ❌ Always decline | create → `canceled` (`general_decline`) immediately |
| MANUAL | 👤 Manual (scan → approve/decline) | stays `pending`; the deep-link/QR opens the bot showing the **sum** + **✅ Approve / ❌ Decline**; confirmation timeout → canceled |
| SEQUENCE | 🔄 Sequence | alternates succeeded/canceled per configured pattern (after the auto-resolve delay) |

### Two QR timers (clearly separated in Telegram)
- **`/delay` → QR — "Auto-resolve delay":** time a QR payment stays `pending` before it
  auto-resolves in AUTO/SEQUENCE modes (simulates scan-and-pay). Default **0s**. Stored as
  `delay_seconds`.
- **`/qr_timeout` — "Manual confirmation timeout":** time to wait for Approve/Decline in
  MANUAL mode before auto-declining (`expired_on_confirmation`). Default **20s** (options
  10/20/30/60s). Stored as `qr_confirmation_timeout`; drives `expires_at`.
- See §4 for the full timer semantics. The two are never active at once.

### Manual approval message
When a scanned deep link opens the bot (`/start <payment_id>`), the bot renders the
approval message described in §4 (sum + Approve/Decline), keyed by payment `id`. Taps
resolve the payment and trigger the kiosk callback (§4a). Restricted to
`TELEGRAM_ADMIN_IDS` by default.

---

## 6. Idempotency (**ignored**)

This is a **test mock with no database**, so it cannot durably deduplicate requests and
does not pretend to. The `Idempotence-Key` header is simply **ignored**:

- Accepted so real kiosk clients that send it don't break — but not read, stored, or
  validated.
- No deduplication: sending the same key twice creates two independent payments.
- No `400` for format/length.

---

## 7. Error model

YooKassa-style error body:
```json
{ "type": "error", "code": "<code>", "description": "<human text>" }
```
| Code | HTTP | When |
|---|---|---|
| `unauthorized` | 401 | Missing/wrong credentials — Basic secret / `X-Api-Key` / Bearer ≠ `QR_API_KEY` (when `QR_REQUIRE_AUTH=true`). See §2a. |
| `not_found` | 404 | Unknown payment/refund id. |
| `invalid_request` | 400 | Refund with no `payment_id`; refund of a non-succeeded payment; refund > payment amount. |
| `internal_server_error` | 500 | Unexpected. |

> **Tolerance:** endpoints do not enforce a strict request schema. Missing *optional*
> fields never raise — only genuine problems do (unknown id, refunding a non-succeeded
> payment, refund exceeding the amount). Create never rejects on a missing/odd amount.

---

## 8. Data / storage changes (implementation notes, non-binding)

- New store in `storage.py`: `qr_payments: Dict[str, PaymentRecord]`,
  `qr_refunds: Dict[str, RefundRecord]`, and TTL bookkeeping. **No** idempotency index —
  the key is ignored (§6).
- New config in `storage.py` with **in-code defaults — no new Railway env vars required**:
  `QR_API_KEY` (default `"test-secret"`), `QR_REQUIRE_AUTH` (default `true`),
  `KIOSK_CALLBACK_URLS` (default `[]`, set via Telegram). Bot username for the deep link is
  **derived at runtime** from `bot.get_me().username`, not an env var. QR confirmation
  timeout stored on the `qr_first_provider` config (Telegram-settable), separate from
  `delay_seconds`. Existing env vars untouched.
- Request/response bodies are **plain dicts** (tolerant) — no dedicated Pydantic models;
  responses are built by `qr_response()` / the refund dict.
- New handlers in `mocks.py`: `handle_qr_create_payment` (builds the
  `https://t.me/<bot>?start=<id>` deep link), `handle_qr_get_payment`,
  `handle_qr_create_refund`, async resolution (`_qr_resolve_after_create`), TTL purge, the
  callback pusher (`notify_kiosks`), and the Telegram payload mirror (`send_qr_telegram`).
- Auth dependency in `main.py` (`require_qr_auth`): accepts HTTP Basic
  (`base64(shopId:secretKey)`), `X-Api-Key`, or `Bearer` — secret must equal `QR_API_KEY`
  (when `QR_REQUIRE_AUTH`).
- New routes in `main.py` under `/mocks/QRFirtsProvider/payments` and `/refunds`.
- **Remove** the old synchronous route `POST /mocks/QRFirtsProvider` and its handler
  `handle_qr_first_provider_request` (+ `get_next_qr_payment_id` counter). Keep the
  `qr_first_provider` config entry, `/status`, and Telegram wiring.
- Telegram (`telegram_bot.py`) — **reuses the existing bot** (`TELEGRAM_BOT_TOKEN`); no
  new bot or channel. Manual confirm happens in the **private DM** the deep link opens:
  - `/start <payment_id>` deep-link handler → renders the approval message (sum +
    ✅ Approve / ❌ Decline), keyed by payment `id`; taps resolve the payment. Restricted
    to `TELEGRAM_ADMIN_IDS`.
  - QR service shown **distinctly** with its own emoji/label + short description in
    `/config`, `/config_all`, `/delay`, `/status`.
  - QR timing commands: **`/qr_timeout`** (manual confirmation timeout →
    `qr_confirmation_timeout`), **`/delay` → QR** (auto-resolve delay → `delay_seconds`),
    **`/qr_ttl`** (record retention → `qr_record_ttl`, default 5 min).
  - **`/callbacks`** command to view/replace/clear the kiosk callback URLs at runtime,
    stored in `storage.kiosk_callback_urls`.
- All request/response logged via existing `LogEntry` / notification path.
- Reference (git-ignored, not deployed): `reference/yookassa-sdk-python/` — actual
  YooKassa SDK used to verify object/field/enum names.

> **Migration:** the existing single-shot `POST /mocks/QRFirtsProvider` (the synchronous
> payment mirror) is **removed** — its route, handler (`handle_qr_first_provider_request`),
> and the QR id counter are deleted, replaced by the async `/payments` sub-resource. The
> `qr_first_provider` **service config, `/status`, and Telegram wiring are kept** and
> repurposed for the async flow.

---

## 9. Open questions

*None — all resolved.*

**Resolved:** async + polling; one-stage only; pure YooKassa objects; fail vs timeout via
`cancellation_details.reason`; push callback **and** polling both supported; **two callback
environments** of one kiosk (local ngrok + Hetzner white IP) — either can call in, both get
every callback; inbound auth via **HTTP Basic (YooKassa `shopId:secretKey`)** plus
`X-Api-Key` / `Bearer` fallbacks (secret = `QR_API_KEY`; outbound callbacks
unauthenticated); in-memory store with **Telegram-settable retention (default 5 min,
`/qr_ttl`)**;
`confirmation_data` = **Telegram deep link** (scan → bot shows sum + Approve/Decline);
**MANUAL** = scan-to-confirm, **AUTO_SUCCESS/AUTO_FAILURE/SEQUENCE/Delay** as usual; QR
confirmation **timeout configurable via Telegram** (default 20s); refunds **full-only**;
QR service shown **distinctly with a short description** in Telegram; **same existing bot**
(deep link opens a private DM — no dedicated channel); old synchronous
`POST /mocks/QRFirtsProvider` **removed** in favour of the async `/payments` flow.
Field/enum names verified against the real YooKassa Python SDK (`reference/`, git-ignored).
```
