# QR Mock — Configuration Guide (Telegram)

How to configure the QR payment mock (`/mocks/QRFirtsProvider`) entirely from the
**Telegram bot** — no redeploy, no env vars. For the kiosk-side API contract see
[QRREADME.md](QRREADME.md); full design in [docs/QR_PAYMENT_SPEC.md](docs/QR_PAYMENT_SPEC.md).

- **Bot:** `@zc_edge_connector_bot` (the same bot that manages the other mocks)
- **Who can configure:** only Telegram users in `TELEGRAM_ADMIN_IDS`
- **Service label in menus:** `📲 QR (async·SBP)`
- **Prod base URL:** `https://unified-mocks-service-production.up.railway.app`

> ⚠️ **All QR settings live in memory.** Every Railway **redeploy restarts the service and
> resets them to defaults** (see [Defaults](#defaults)). After any deploy, reconfigure via
> the bot. Nothing here needs an env var.

---

## Quick start — configure everything

1. **Mode** — `/config` → `📲 QR (async·SBP)` → pick one:
   `✅ Always success` · `❌ Always decline` · `👤 Manual (scan→approve/decline)` · `🔄 Sequence`
2. **Manual confirmation timeout** — `/qr_timeout` → `10 / 20 / 30 / 60s`
   *(only matters in Manual mode)*
3. **Auto-resolve delay** — `/delay` → `📲 QR` → `0…120s`
   *(only matters in auto modes)*
4. **Record retention** — `/qr_ttl` → `1 / 2 / 5 / 10 / 30 min`
5. **Kiosk callback URL(s)** — `/callbacks https://<your-kiosk>/qr/callback`
   *(optional — leave empty for polling-only)*
6. Check it — `/status` and `/status_detailed`

---

## Commands reference

### `/config` — set the QR mode
`/config` → tap `📲 QR (async·SBP)` → choose a mode:

| Mode | Behaviour |
|---|---|
| ✅ Always success | create → `pending`, then auto-`succeeded` after the auto-resolve delay |
| ❌ Always decline | create → `pending`, then auto-`canceled` (`general_decline`) after the delay |
| 👤 Manual | stays `pending`; the QR opens the bot with **Approve/Decline**; confirmation timeout → `canceled` (`expired_on_confirmation`) |
| 🔄 Sequence | alternates success/decline per a `success,failure` pattern you enter (e.g. `5,2`) |

`/config_all` sets **all** services (payment, QR, fiscal, KDS, printer) to one mode at once.

### `/qr_timeout` — manual confirmation timeout (Manual mode)
How long to wait for the user's **Approve/Decline** before auto-declining with
`expired_on_confirmation`.
- Options: **10 / 20 / 30 / 60s** · Default **20s**
- Only used in **Manual** mode. Drives `expires_at` on the pending payment.
- Tip: for hand-testing (scan a QR, then tap), set **60s** so you have time.

### `/delay` → QR — auto-resolve delay (auto modes)
How long a payment stays `pending` before it auto-resolves in **Always success / Always
decline / Sequence** modes — simulates the user scanning & paying.
- Options: **0…120s** · Default **0s** (resolves almost instantly)
- Only used in auto modes. Not a response delay — **create always returns instantly**.

> The two timers never overlap: `/qr_timeout` = Manual only, `/delay` = auto modes only.

### `/qr_ttl` — record retention (memory)
How long a payment stays **queryable (pollable) and refundable** in memory before it is
purged (no DB).
- Options: **1 / 2 / 5 / 10 / 30 min** · Default **5 min**
- After purge, `GET …/payments/{id}` and refunds return `404 not_found`.
- Effective retention is never shorter than the active timer + a poll window.

### `/callbacks` — kiosk webhook URLs
Where the mock **POSTs** the status webhook (`payment.succeeded` / `payment.canceled` /
`refund.succeeded`) when a payment goes terminal. Independent of polling.

| Command | Effect |
|---|---|
| `/callbacks` | show the current URLs |
| `/callbacks <url1> <url2>` | **replace** the list (one or two URLs) |
| `/callbacks clear` | remove all → **polling only** |

- Set the kiosk endpoint(s) that will receive the POST, e.g.:
  - **Local dev (ngrok):** `/callbacks https://a1b2c3.ngrok.io/qr/callback`
    *(the ngrok URL rotates each session — re-run `/callbacks` when it changes)*
  - **Hetzner (static/white IP):** `/callbacks https://203.0.113.10/qr/callback`
  - **Both at once:** `/callbacks https://a1b2c3.ngrok.io/qr/callback https://203.0.113.10/qr/callback`
- Every terminal payment is POSTed to **all** listed URLs. No auth header is sent on the
  callback; your endpoint should reply `2xx` and ignore unknown payment ids.
- Empty list ⇒ no webhook is sent (kiosk relies on polling `GET …/payments/{id}`).
- Regardless of these URLs, the **full payload is always mirrored to this Telegram bot**.

### Monitoring
- `/status` — brief mode of every service (QR shown as `📲 QR`)
- `/status_detailed` — mode, delay, timeout, sequence remaining
- `/logs [N]` — last N QR/other events

---

## Authentication (kiosk → mock)

Not set in Telegram — it's a fixed test secret the kiosk sends on **every** request
(YooKassa-style HTTP Basic, stateless):

- **Secret:** `test-secret`  (env `QR_API_KEY`, default)
- **Kiosk sends (any one):**
  - `Authorization: Basic base64("<shopId>:test-secret")`  → `curl -u any_shop:test-secret`
  - `X-Api-Key: test-secret`
  - `Authorization: Bearer test-secret`
- Any `shopId` is accepted; only the secret is checked. Wrong/missing → `401`.
- Outbound callbacks (mock → kiosk) are **not** authenticated.

---

## Defaults (after every deploy/restart)

| Setting | Default | Command |
|---|---|---|
| Mode | `AUTO_SUCCESS` | `/config` → QR |
| Auto-resolve delay | `0s` | `/delay` → QR |
| Manual confirmation timeout | `20s` | `/qr_timeout` |
| Record retention (TTL) | `5 min` | `/qr_ttl` |
| Kiosk callback URLs | *(none)* | `/callbacks` |
| Auth secret | `test-secret` | env `QR_API_KEY` |

So a **fresh deploy** answers every QR create with `succeeded` (auto), retains records 5
min, sends no webhooks, and requires `test-secret`. Reconfigure from the bot as needed.

---

## Typical setups

**Manual scan test (approve/decline in Telegram):**
```
/config → 📲 QR → 👤 Manual
/qr_timeout → 60s
```
Then create a payment, open its `confirmation_data` link, tap Approve/Decline.

**Auto success with realistic delay (kiosk polls):**
```
/config → 📲 QR → ✅ Always success
/delay → 📲 QR → 10s
```
Create → `pending`; after ~10s the poll flips to `succeeded` (and the webhook fires).

**End-to-end with kiosk webhooks:**
```
/callbacks https://<your-kiosk-endpoint>/qr/callback
/config → 📲 QR → 👤 Manual   (or auto)
```
On each terminal event the mock POSTs to your endpoint AND mirrors the payload here.
