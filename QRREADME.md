# QR Payment Mock — Kiosk Integration

YooKassa-style **async SBP-QR** payment mock. Create a payment, show the returned QR,
the user approves/declines in Telegram (or it auto-resolves), then poll and/or receive a
callback. Configure it from Telegram: **[QRCONFIG.md](QRCONFIG.md)**. Full design:
[docs/QR_PAYMENT_SPEC.md](docs/QR_PAYMENT_SPEC.md).

---

## Base URL

| Environment | Base URL |
|---|---|
| **Production (Railway)** | `https://unified-mocks-service-production.up.railway.app` |
| Local | `http://localhost:8000` |

> ⚠️ The `/mocks/QRFirtsProvider/payments` endpoints go live on Railway **after this
> branch is committed & auto-deployed**. Until then use a local run.

All QR endpoints are under: **`/mocks/QRFirtsProvider`**

---

## Authentication (test-grade)

Real YooKassa uses **HTTP Basic auth on every request** (stateless, no session):
`Authorization: Basic base64("<shopId>:<secretKey>")`. The mock accepts that, so your
kiosk can authenticate exactly as it will against real YooKassa.

Accepted (any one of):

| Method | How | curl |
|---|---|---|
| **HTTP Basic** (YooKassa) | `Authorization: Basic base64(shopId:secret)` — any shopId, secret must match | `-u any_shop:test-secret` |
| X-Api-Key (convenience) | `X-Api-Key: test-secret` | `-H "X-Api-Key: test-secret"` |
| Bearer | `Authorization: Bearer test-secret` | `-H "Authorization: Bearer test-secret"` |

- Test secret: **`test-secret`** (default `QR_API_KEY`). Any `shopId` is accepted; only the
  secret is checked.
- Stateless / per-request (like YooKassa) — no login, no session, no token refresh.
- Missing/wrong secret → `401 { "type":"error", "code":"unauthorized", ... }`
- Outbound callbacks the mock sends to **you** are **not** authenticated.

---

## 1. Create payment  →  get the QR

**`POST /mocks/QRFirtsProvider/payments`**

```bash
# -u <shopId>:<secret> sends Authorization: Basic — the YooKassa way
curl -X POST "https://unified-mocks-service-production.up.railway.app/mocks/QRFirtsProvider/payments" \
  -u any_shop:test-secret \
  -H "Content-Type: application/json" \
  -d '{
        "amount": { "value": "200.00", "currency": "RUB" },
        "capture": true,
        "confirmation": { "type": "qr" },
        "payment_method_data": { "type": "sbp" },
        "description": "Order #30416",
        "metadata": { "order_id": 30416 }
      }'
```

**Response `200` (pending):**
```json
{
  "id": "2419a771-000f-5000-9000-1edaf29243f2",
  "status": "pending",
  "paid": false,
  "amount": { "value": "200.00", "currency": "RUB" },
  "confirmation": {
    "type": "qr",
    "confirmation_data": "https://t.me/<bot>?start=2419a771-000f-5000-9000-1edaf29243f2"
  },
  "created_at": "...",
  "expires_at": "...",
  "metadata": { "order_id": 30416 },
  "test": true
}
```

👉 **Render `confirmation.confirmation_data` as a QR code.** Scanning it opens the Telegram
bot where the payment is approved/declined. Keep the returned **`id`** — you need it to poll.

- **Tolerant:** only the amount is used (from `amount.value`, or your `sum` field, or a
  numeric `amount`; defaults to `"0.00"` if absent). Extra/unknown fields are ignored and
  never cause an error. `currency` defaults to `RUB`.
- `Idempotence-Key` header is accepted but **ignored** (test mock, no DB).

---

## 2. Poll status

**`GET /mocks/QRFirtsProvider/payments/{id}`**

```bash
curl "https://unified-mocks-service-production.up.railway.app/mocks/QRFirtsProvider/payments/2419a771-000f-5000-9000-1edaf29243f2" \
  -u any_shop:test-secret
```

Poll (~every 2s) until terminal. **Three outcomes, two statuses:**

| Outcome | `status` | `cancellation_details.reason` |
|---|---|---|
| Success | `succeeded` (`paid:true`, `refundable:true`) | — |
| Declined | `canceled` | `general_decline` |
| Timeout (20s) | `canceled` | `expired_on_confirmation` |

`404 not_found` after the retention window (default **5 min** from creation,
settable via `/qr_ttl`) — poll/refund before then.

---

## 3. Refund (full only)

**`POST /mocks/QRFirtsProvider/refunds`** — only for a `succeeded` payment.

```bash
curl -X POST "https://unified-mocks-service-production.up.railway.app/mocks/QRFirtsProvider/refunds" \
  -u any_shop:test-secret \
  -H "Content-Type: application/json" \
  -d '{
        "payment_id": "2419a771-000f-5000-9000-1edaf29243f2",
        "amount": { "value": "200.00", "currency": "RUB" }
      }'
```
Returns a refund object (`status:"succeeded"`, own `id`, `payment_id`). Refunding a
non-succeeded payment → `400 invalid_request`; unknown id → `404 not_found`.

---

## 4. Callbacks (mock → kiosk, optional)

When a payment goes terminal, the mock **POSTs** a webhook to each configured kiosk URL
(no auth header):

```json
{
  "event": "payment.succeeded",
  "type": "notification",
  "object": { "id": "...", "status": "succeeded", "paid": true,
              "amount": { "value": "200.00", "currency": "RUB" },
              "metadata": { "order_id": 30416 }, "cancellation_details": null }
}
```
- `event`: `payment.succeeded` | `payment.canceled` | `refund.succeeded`.
- Best-effort, no retries — **polling stays the source of truth**.
- Your endpoint should reply `2xx` and ignore payment ids it doesn't know.

**Set your callback URL(s) via Telegram** (they change per session, e.g. ngrok):
```
/callbacks https://<ngrok>.ngrok.io/qr/callback https://<hetzner-ip>/qr/callback
/callbacks              # show current
/callbacks clear        # remove all (polling only)
```

---

## 5. Behaviour control (Telegram bot)

Configure the QR service (`📲 QR (async·SBP)`) in the bot:

| Command | Purpose |
|---|---|
| `/config` → QR | Mode: ✅ Always success / ❌ Always decline / 👤 Manual (scan→approve/decline) / 🔄 Sequence |
| `/delay` → QR | **Auto-resolve delay** — how long a payment stays `pending` before auto-resolving in AUTO/SEQUENCE modes (simulates scan-and-pay). Default 0s |
| `/qr_timeout` | **Manual confirmation timeout** — how long to wait for Approve/Decline in MANUAL before auto-declining. Default 20s |
| `/qr_ttl` | **Record retention** — how long a payment stays queryable & refundable in memory. Default 5 min |
| `/callbacks` | View/set/clear kiosk callback URLs |
| `/status`, `/logs` | Inspect state and recent traffic |

**Two separate QR timers** (never active at once): `/delay` → QR is the *auto-resolve
delay* (auto modes); `/qr_timeout` is the *manual confirmation window* (manual mode).

**Manual mode:** the QR opens the bot showing the sum + **✅ Approve / ❌ Decline** (admins
only). **Auto modes** resolve after the auto-resolve delay without scanning.

---

## Errors

YooKassa-style body: `{ "type":"error", "code":"...", "description":"..." }`

| HTTP | code | When |
|---|---|---|
| 401 | `unauthorized` | Missing/wrong credentials (Basic secret / `X-Api-Key` / Bearer) |
| 404 | `not_found` | Unknown payment/refund id (or purged after TTL) |
| 400 | `invalid_request` | Refund with no `payment_id`; refund of non-succeeded payment; refund > amount |

> The endpoints are **tolerant** — missing optional fields never error; only genuine
> problems (above) do. Create never rejects on a missing/odd amount.
