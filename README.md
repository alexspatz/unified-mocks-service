# Unified Mocks Service

Unified mock service for Payment Edge, Fiscal Edge, and KDS (Kitchen Display System) with Telegram bot management.

## Features

- ✅ Single FastAPI service for all mock endpoints (Payment, Fiscal, KDS, Printer)
- 📲 **Async QR payment** mock (YooKassa-style SBP-QR) — see **[QRREADME.md](QRREADME.md)**
- 🏦 **RB Payment / RB Fiscal** — task-model mocks of the real edge gateways (202 PENDING, polling,
  signed webhook, idempotent POST, task database) — see **[docs/RB_GATEWAY_MOCKS.md](docs/RB_GATEWAY_MOCKS.md)**
- 🤖 Telegram bot for configuration and monitoring
- 🔄 Multiple operation modes: AUTO_SUCCESS, AUTO_FAILURE, MANUAL, SEQUENCE
- 📊 Real-time logging and monitoring
- 🚀 Railway-ready deployment

## Installation

### Local Development

1. Clone the repository:
```bash
git clone <repository-url>
cd test_enviroment
```

2. Create virtual environment:
```bash
python -m venv venv
source venv/bin/activate  # On Windows: venv\Scripts\activate
```

3. Install dependencies:
```bash
pip install -r requirements.txt
```

4. Configure environment:
```bash
cp .env.example .env
# Edit .env with your Telegram bot credentials
```

5. Run the service:
```bash
python main.py
```

The service will be available at `http://localhost:8000`

## Configuration

### Environment Variables

Create a `.env` file with the following variables:

```env
TELEGRAM_BOT_TOKEN=your_bot_token_here
TELEGRAM_ADMIN_IDS=123456789,987654321
TELEGRAM_CHAT_ID=-100123456789
PORT=8000
```

### Getting Telegram Credentials

1. **Bot Token**: Create a bot with [@BotFather](https://t.me/botfather)
2. **Admin IDs**: Get your user ID from [@userinfobot](https://t.me/userinfobot)
3. **Chat ID**: Create a group, add the bot, and use [@getidsbot](https://t.me/getidsbot)

## API Endpoints

### Payment Mock
```http
POST /mocks/payment
Content-Type: application/json

{
  "kiosk_id": "kiosk_001",
  "order_id": 9999995,
  "sum": 57000
}
```

### Fiscal Mock
```http
POST /mocks/fiscal
Content-Type: application/json

{
  "order_id": 9999996,
  "kiosk_id": "kiosk_001",
  "items": [
    {
      "item_id": 123,
      "item_description": "Cappuccino 250ml",
      "item_price_net": 30000,
      "item_price_gross": 36000,
      "item_vat_value": 6000,
      "quantity": 1
    }
  ],
  "total_net": 30000,
  "total_vat": 6000,
  "total_gross": 36000,
  "payment_method": "CARD"
}
```

### KDS Mock
```http
POST /mocks/kds
Content-Type: application/json

{
  "order_id": 9999996,
  "kiosk_id": "kiosk_001",
  "items": [
    {"item_id": 123, "description": "Cappuccino 250ml", "quantity": 1},
    {"item_id": 124, "description": "Bagel", "quantity": 2}
  ]
}
```

### QR Payment Mock (async, YooKassa-style SBP-QR)

Stateful QR flow: create → `pending` + QR → approve/decline in Telegram (or auto) →
poll and/or callback. Requires `X-Api-Key: test-secret`.

```http
POST /mocks/QRFirtsProvider/payments        # create, returns pending + QR deep link
GET  /mocks/QRFirtsProvider/payments/{id}    # poll status
POST /mocks/QRFirtsProvider/refunds          # refund a succeeded payment
```

📖 **Kiosk integration: [QRREADME.md](QRREADME.md)** ·
Telegram config guide: **[QRCONFIG.md](QRCONFIG.md)** ·
design spec: [docs/QR_PAYMENT_SPEC.md](docs/QR_PAYMENT_SPEC.md)

### RB Payment / RB Fiscal Mocks (task model)

Mocks of the real payment and fiscal/printing gateways (`EdgePaymentController`,
`EdgeFiscalController`) for the kiosk server that works by the task model: POST creates a task
and answers `202 PENDING`, GET polls by key, a signed webhook carries the full result, a repeated
POST with the same key is idempotent. Tasks live in a database (SQLite by default) and survive
restarts. No auth, same as the real gateways.

```http
# RB Payment — key: kiosk_id + order_id
POST /mocks/RBPayment/api/v1/dcpayment/payment?wait=N                         # {"kiosk_id","order_id","sum"}
GET  /mocks/RBPayment/api/v1/dcpayment/payment/{kiosk_id}/{order_id}?wait=N

# RB Fiscal — key: kiosk_id + operation + order_id; print key: kiosk_id + document_kind + object_id
POST /mocks/RBFiscal/api/v1/tasks/{sell|sellReturn|print}?wait=N              # wait is required
GET  /mocks/RBFiscal/api/v1/tasks/{sell|sellReturn}/{kiosk_id}/{order_id}?wait=N
GET  /mocks/RBFiscal/api/v1/tasks/print/{kiosk_id}/{document_kind}/{object_id}?wait=N

# Service routes
GET  /mocks/RBPayment/status        GET /mocks/RBFiscal/status                # current mode
GET  /mocks/RBPayment/tasks?limit=N GET /mocks/RBFiscal/tasks?limit=N         # latest tasks from the database
```

| Answer | Meaning |
|--------|---------|
| `200` | Task is terminal: `state` is `SUCCESS`, `FAILED` or `UNKNOWN` (payment without `wait`: current state, may be `PENDING`) |
| `202` | Task is still `PENDING` after `wait` seconds |
| `400` | `{"code":"VALIDATION_ERROR","detail":...}` — bad request shape (never FastAPI's 422) |
| `404` | `{"code":"NOT_FOUND"}` — GET only |
| `409` | `{"code":"NO_SALE",...}` — `sellReturn` without a successful `sell` of the same order |
| `422` | `{"code":"REQUEST_MISMATCH","existing":{...}}` — same key, different sum / payload |
| `503` | `{"code":"DB_UNAVAILABLE"}` — the `503` MANUAL button, or the database is really down |

Point a kiosk at the mocks in `kiosk_config.yaml` — only the address changes, the endpoints stay
the same as for the real gateways:

```yaml
kiosk_001:
  POS_TERMINAL_ADDRESS: https://<mock-host>/mocks/RBPayment
  POS_TERMINAL_ENDPOINT: /api/v1/dcpayment/payment
  FISCAL_DEVICE_ADDRESS: https://<mock-host>/mocks/RBFiscal
  FISCAL_DEVICE_ENDPOINT: /api/v1/tasks
```

and give the mock the kiosk server's webhook receiver and secrets (all `RB_*` variables are
optional, see `.env.example`):

```env
RB_WEBHOOK_URLS=https://<kiosk-server>/api/v1/edge/webhook
RB_WEBHOOK_SECRET=<EDGE_WEBHOOK_SECRET of the kiosk server>
RB_FISCAL_WEBHOOK_SECRET=<EDGE_FISCAL_WEBHOOK_SECRET of the kiosk server, if it differs>
```

Modes are the same as for the other mocks (`/config` → **RB Payment** / **RB Fiscal**). In MANUAL
the buttons are Success / Failure / Unknown / 503, plus **Success no paper** for `sell` and
`sellReturn` (`document_printed: false`). `/delay` sets how long the "device" works in auto modes —
make it longer than the kiosk's `wait` to drive the server into polling.

📖 Behaviour, contract and differences from the real gateways:
**[docs/RB_GATEWAY_MOCKS.md](docs/RB_GATEWAY_MOCKS.md)**

### Configuration
```http
GET /mocks/config
POST /mocks/config
```

### Logs
```http
GET /mocks/logs?limit=100
```

## Telegram Bot Commands

- `/status` - Brief service status
- `/status_detailed` - Detailed status with sequence information
- `/config` - Configure individual service
- `/config_all` - Configure all services at once
- `/delay` - Set response delay for services
- `/qr_timeout` - Set QR confirmation timeout (10/20/30/60s)
- `/callbacks` - View/set/clear kiosk callback URLs (QR)
- `/rb_callbacks` - View/set/clear webhook URLs of the RB mocks
- `/rb_paper on|off` - RB Fiscal: automatic `sell`/`sellReturn` success with or without paper
- `/logs [N]` - Show last N logs (default 10, max 50)
- `/help` - Show help message

## Operation Modes

### AUTO_SUCCESS
Always returns successful responses.

### AUTO_FAILURE
Always returns failure responses.

### MANUAL
Sends requests to Telegram for manual approval with inline buttons.
- Configurable timeout
- Default response on timeout

### SEQUENCE
Configurable sequence of success/failure responses.
- Example: 5 successes, 2 failures
- Sequence shuffled randomly
- Auto-regenerates when exhausted

## Railway Deployment

1. Install Railway CLI:
```bash
npm i -g @railway/cli
```

2. Login to Railway:
```bash
railway login
```

3. Create new project:
```bash
railway init
```

4. Add environment variables in Railway dashboard:
   - `TELEGRAM_BOT_TOKEN`
   - `TELEGRAM_ADMIN_IDS`
   - `TELEGRAM_CHAT_ID`

5. Deploy:
```bash
railway up
```

The service will automatically use the `railway.json` configuration.

## Project Structure

```
.
├── main.py              # FastAPI application
├── models.py            # Pydantic models
├── storage.py           # In-memory storage
├── mocks.py             # Mock handlers
├── telegram_bot.py      # Telegram bot
├── rbst/                # RB Payment / RB Fiscal: task-model gateway mocks
├── tests/               # pytest suite for the RB mocks + smoke test of the old routes
├── requirements.txt     # Python dependencies
├── requirements-dev.txt # + pytest
├── railway.json         # Railway configuration
├── .env.example         # Environment template
├── QRREADME.md          # QR payment kiosk integration guide
├── docs/                # Specs (incl. QR_PAYMENT_SPEC.md)
└── README.md           # This file
```

## Tests

```bash
pip install -r requirements-dev.txt
pytest
```

The suite covers the RB mocks and a smoke test of the pre-existing routes. It never starts the
Telegram bot and uses a SQLite file in a temp directory. To run the same suite against Postgres:
`TEST_RB_DATABASE_URL=postgresql://user@host:5432/dbname pytest` (the `rb_*` tables in that
database are dropped before every test).

## API Documentation

Once running, visit:
- Swagger UI: `http://localhost:8000/docs`
- ReDoc: `http://localhost:8000/redoc`

## License

MIT
