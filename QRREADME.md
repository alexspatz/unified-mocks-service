# QR Payment Mock — Kiosk Integration

YooKassa-style **async SBP-QR** payment mock. Create a payment, show the returned QR,
the user approves/declines in Telegram (or it auto-resolves), then poll and/or receive a
callback. Full design: [docs/QR_PAYMENT_SPEC.md](docs/QR_PAYMENT_SPEC.md).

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

Every request from the kiosk **must** include the shared secret:

```
X-Api-Key: test-secret
```

(Also accepted: `Authorization: Bearer test-secret`.)

- Test key: **`test-secret`**  (default `QR_API_KEY`)
- Missing/wrong key → `401 { "type":"error", "code":"unauthorized", ... }`
- Outbound callbacks the mock sends to **you** are **not** authenticated.

---

## 1. Create payment  →  get the QR

**`POST /mocks/QRFirtsProvider/payments`**

```bash
curl -X POST "https://unified-mocks-service-production.up.railway.app/mocks/QRFirtsProvider/payments" \
  -H "Content-Type: application/json" \
  -H "X-Api-Key: test-secret" \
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
  -H "X-Api-Key: test-secret"
```

Poll (~every 2s) until terminal. **Three outcomes, two statuses:**

| Outcome | `status` | `cancellation_details.reason` |
|---|---|---|
| Success | `succeeded` (`paid:true`, `refundable:true`) | — |
| Declined | `canceled` | `general_decline` |
| Timeout (20s) | `canceled` | `expired_on_confirmation` |

`404 not_found` after the record's TTL (~60s from creation) — decide before then.

---

## 3. Refund (full only)

**`POST /mocks/QRFirtsProvider/refunds`** — only for a `succeeded` payment.

```bash
curl -X POST "https://unified-mocks-service-production.up.railway.app/mocks/QRFirtsProvider/refunds" \
  -H "Content-Type: application/json" \
  -H "X-Api-Key: test-secret" \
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
| `/delay` → QR | Add latency to the create response |
| `/qr_timeout` | Confirmation timeout (10/20/30/60s; default 20s) |
| `/callbacks` | View/set/clear kiosk callback URLs |
| `/status`, `/logs` | Inspect state and recent traffic |

**Manual mode:** the QR opens the bot showing the sum + **✅ Approve / ❌ Decline** (admins
only). **Auto modes** resolve without scanning.

---

## Errors

YooKassa-style body: `{ "type":"error", "code":"...", "description":"..." }`

| HTTP | code | When |
|---|---|---|
| 401 | `unauthorized` | Missing/wrong `X-Api-Key` |
| 404 | `not_found` | Unknown payment/refund id (or purged after TTL) |
| 400 | `invalid_request` | Refund with no `payment_id`; refund of non-succeeded payment; refund > amount |

> The endpoints are **tolerant** — missing optional fields never error; only genuine
> problems (above) do. Create never rejects on a missing/odd amount.
