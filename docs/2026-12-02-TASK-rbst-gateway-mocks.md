# Задача: моки платёжного и фискального шлюзов по модели задач (RB*)

Дата: 2026-12-02. Репозиторий: `unified-mocks-service` (этот). Ветка: `main`, работать в отдельной ветке.

## 1. Зачем

Сервер киоска (репозиторий `KIOSK`, ветка `V.9.RobusterEdgesInteraction`) больше не ходит в шлюзы одним POST «отправил и получил ответ». Он работает по модели задач: POST создаёт задачу и возвращает 202 PENDING, GET опрашивает по ключу, шлюз присылает подписанный вебхук с полным результатом, повтор POST с тем же ключом идемпотентен. Реальные шлюзы (`EdgePaymentController`, `EdgeFiscalController`) это уже делают. Моки в этом репозитории до сих пор отвечают одним синхронным POST (`/mocks/payment`, `/mocks/fiscal_receipt`, `/mocks/printer`), поэтому против них нельзя тестировать новый сервер.

Нужно добавить в этот сервис два новых мока, которые ведут себя как реальные шлюзы: с базой, идемпотентностью, состояниями PENDING/SUCCESS/FAILED/UNKNOWN, параметром `wait`, вебхуком с HMAC-подписью. Управление ими через тот же Telegram-бот, теми же режимами (AUTO_SUCCESS, AUTO_FAILURE, MANUAL, SEQUENCE, задержка).

## 2. Порядок работы

Сначала код, потом всё остальное. Ничего не писать и не проектировать, пока не пройден этап 1.

**Этап 1. Изучить код и записать контракт.** Прочитать файлы из раздела 4 в указанном порядке: сначала спеки, затем реальные шлюзы, затем клиент киоска, затем этот репозиторий. По итогу составить в `docs/RB_GATEWAY_MOCKS.md` раздел «Контракт, выведенный из кода»: маршруты и тела запросов, все коды ответов с точными телами, ключи идемпотентности, формат и подпись вебхука, что сервер киоска требует от результата, порядок шагов киоска. Для каждого пункта ссылка на файл и строку, откуда он взят.

**Этап 2. Сверить с разделом 5 этого задания.** Раздел 5 это ожидаемый контракт, написанный до чтения кода человеком, который код знает, но мог ошибиться. Истина в таком порядке: спека, затем код реального шлюза, затем код клиента киоска, затем раздел 5. Каждое расхождение записать в тот же документ списком «Задание говорит X, код говорит Y, делаю Y». Ничего из раздела 5 не реализовывать вслепую.

**Этап 3. Реализация** по разделам 5-7, с тестами по разделу 8.

**Этап 4. Отчёт** по разделу 10: изменённые файлы, список расхождений из этапа 2, текст коммита.

## 3. Границы: что нельзя трогать

- Существующие маршруты и их поведение: `/mocks/payment`, `/mocks/QRFirtsProvider/*`, `/mocks/fiscal`, `/mocks/fiscal_receipt`, `/mocks/printer`, `/mocks/kds`, `/mocks/config`, `/mocks/logs`, `/mocks/*/status`. Старые киоски и тесты продолжают на них работать.
- Все существующие команды и настройки Telegram: `/status`, `/status_detailed`, `/config`, `/config_all`, `/delay`, `/qr_timeout`, `/qr_ttl`, `/callbacks`, `/logs`, `/help`; трёхсущностная модель ботов (config bot, approve bot, log channel) и legacy-режим одного бота. Ничего не переименовывать и не переставлять.
- Существующие переменные окружения и их умолчания (см. `.env.example`). Новые переменные только добавляются, все с безопасными умолчаниями: сервис обязан стартовать на Railway без единой новой переменной.
- Ключи сервисов в `storage.configs` (`payment`, `qr_first_provider`, `fiscal`, `kds`, `printer`) и формат `GET /mocks/config`: новые сервисы добавляются рядом, старые поля не меняются.
- `requirements.txt`: версии существующих пакетов не менять, только добавить новые.

Новые сервисы живут рядом с существующими под префиксом RB. Ключи сервисов в storage и в боте: `rb_payment` и `rb_fiscal`. Подписи в боте: «RB Payment», «RB Fiscal» (см. `SERVICE_LABELS` в `telegram_bot.py`, ключи с подчёркиванием ломают Markdown).

## 4. Этап 1: что читать и на какие вопросы ответить

Все пути относительно `/Users/alex/Documents/Personal projects/ZeroCulture/`. Читать в этом порядке. Возле каждого файла вопросы, ответы на которые идут в «Контракт, выведенный из кода».

### 4.1 Спецификации

Единственный источник истины по контракту; при расхождении кода шлюза и спеки верить спеке и отметить расхождение в отчёте.

- `EdgePaymentController/docs/superpowers/specs/2026-11-01-payment-gateway-interaction-spec-v8.md`. Прочитать §3, §4, §7.1-7.4, §9.5, §11.1. Вопросы: из чего состоит ключ задачи; какие внешние состояния и какие внутренние статусы им соответствуют; что возвращает POST с `wait` и без него; что возвращает GET; что лежит в теле 200 по состояниям; заголовки, подпись, тело и повторы вебхука; правило просрочки и роль отметки `send_attempted_at`; список `error_code` и какому состоянию каждый даёт.
- `EdgeFiscalController/docs/superpowers/specs/2026-11-17-fiscal-printing-gateway-interaction-spec-v1.md`. Прочитать §3, §4, §7.1-7.4, §11.1. Там, где написано «как в v8», читать платёжную спеку. Вопросы: чем ключ печати отличается от ключа чека; когда 409 NO_SALE; по чему сравнивается повтор с тем же ключом; что такое `document_printed`, `print_fact_reported`, `resolved_by`; чем отличаются тела sell, sellReturn и print.

### 4.2 Реальные шлюзы, эталон поведения

Платёжный, `EdgePaymentController/backend/app/`:
- `api/DCPayment.py`. Вопросы: точные маршруты POST и GET с префиксом `/api/v1`; семантика `wait` у POST и у GET; точные тела 404, 422, 503, 400.
- `tasks/responses.py`. Вопросы: все поля тела 200 и тела 202; как они заполняются из строки задачи; что скрывается для UNKNOWN.
- `models/DCPaymentPydanticModel.py`. Вопросы: модель запроса (ограничения на `kiosk_id`, `order_id`, `sum`) и модель ответа, типы полей.
- `tasks/service.py`. Вопросы: порядок шагов POST (SELECT по ключу, сверка суммы, INSERT, обработка IntegrityError, ожидание Event, повторный SELECT); порядок шагов GET; где применяется правило просрочки.
- `tasks/expiry.py` и `tasks/settings.py`. Вопросы: какое состояние даёт просрочка с отметкой и без; какие коды у читателя, исполнителя и старта.
- `tasks/webhook.py`. Вопросы: заголовки, формула подписи, формат `X-Edge-Event`, тело, паузы и число попыток, что считается успехом.
- `providers/inpas/codes.py` и `providers/inpas/classification.py`. Вопросы: какие ответы терминала дают DECLINED, какие UNKNOWN, с какими `error_code`.

Фискальный, `EdgeFiscalController/backend/app/`:
- `api/tasks.py` и `api/task_schemas.py`. Вопросы: маршруты sell, sellReturn, print и оба GET; обязателен ли `wait`; тела запросов с примерами; все модели ответов с примерами, включая 409 и 422 с `payload_hash`.
- `tasks/responses.py`. Вопросы: поля тела 200 и 202, чем отличается print.
- `tasks/service.py`. Вопросы: как считается хэш payload для сверки повтора; как проверяется наличие sell для sellReturn; какие ошибки валидации дают 400.
- `tasks/repository.py`. Вопросы: формат `key` задачи, он же идёт в `X-Edge-Event`.
- `tasks/expiry.py`. Вопросы: те же, что у платёжного.
- `tasks/webhook.py`. Вопросы: чем тело отличается от платёжного.
- `providers/fake/adapter.py`. Вопросы: какие исходы бывают у фискальной операции и у печати; что возвращается при `not_printed`; какие `device_error_code` используются.

### 4.3 Клиент киоска, под который делаем мок

`KIOSK/backend/app/`:
- `integrations/payment/providers/inpas/paxim20_rbst/rbst_gateway.py`. Вопросы: как строится URL из `POS_TERMINAL_ADDRESS` и `POS_TERMINAL_ENDPOINT`; какие заголовки шлёт сервер; как разбирает каждый код ответа (`_kind_for`); при каком теле 404 считается «задачи нет».
- `integrations/payment/providers/inpas/paxim20_rbst/rbst_flow.py`. Вопросы: с каким `wait` идут POST и GET; как долго сервер опрашивает; что он делает на 422 в зависимости от `existing.state`; какие поля обязаны быть в результате SUCCESS, чтобы сервер его принял; что сервер делает с результатом из вебхука.
- `integrations/payment/providers/inpas/paxim20_rbst/rbst_webhook.py`. Вопросы: обязательные заголовки; формула подписи; допустимое окно времени; как определяются дубликаты; где берётся секрет для киоска. Мок обязан проходить эту проверку.
- `integrations/payment/providers/inpas/paxim20_rbst/rbst_apply.py` и `rbst_codes.py`. Вопросы: какие `state` и `error_code` сервер переводит в успех, отказ, неизвестно.
- `integrations/fiscal/providers/generic/atol22v2f_rbst/rbst_gateway.py`, `rbst_flow.py`, `rbst_webhook.py`, `rbst_payload.py`, `rbst_apply.py`, `rbst_codes.py`. Те же вопросы для фискального шлюза, плюс: какой `payload` реально приходит в sell (`rbst_payload.py`); что сервер делает при `document_printed: false`; какие поля обязаны быть в SUCCESS sell.
- `integrations/printer/providers/generic/atol22v2f_rbst/print_step.py`. Вопросы: тело задачи print, значения `document_kind` и `object_id`.
- `api/EdgePaymentWebhook.py`. Вопросы: полный путь приёмника; по какому полю выбирается обработчик; тела ответов 200 и 401.
- `integrations/integrations_config.py`. Вопросы: переменные `EDGE_CLIENT_TIMEOUT`, `EDGE_WAIT`, `EDGE_WEBHOOK_SECRET`, `EDGE_FISCAL_*`; формат секрета на киоск; как сервер выбирает адрес шлюза для киоска и что значит `mockup_mode`.
- `kiosk_config.yaml`. Вопросы: как киоски сейчас указывают на этот сервис; какие endpoint стоят у стендового `kiosk_001`; значения `TIMEOUTS` для шагов.
- `orchestrator/fsm_spec.py` и `orchestrator/fsm_state_handler.py` (блок компенсации). Вопросы: порядок шагов заказа; при каких исходах платежа сервер делает sellReturn, при каких нет.

### 4.4 Этот репозиторий

- `main.py`. Вопросы: как подключены маршруты и бот; что делает lifespan.
- `mocks.py`. Вопросы: `handle_payment_request` (как генерируются поля сегодняшнего платёжного ответа, их можно переиспользовать); `determine_response` (как работают режимы, как MANUAL ждёт кнопку); QR-блок (`handle_qr_create_payment`, `resolve_qr_payment`, `notify_kiosks`, `_spawn`, `_qr_purge_after`): как здесь уже делали асинхронную задачу с фоновыми корутинами и вебхуком.
- `storage.py`. Вопросы: как устроены конфиги сервисов; какие env читаются при старте; что хранится в памяти.
- `telegram_bot.py`. Вопросы: где перечислены сервисы (`config_start`, `config_all_callback`, `select_service`, `delay_command`, `status`, `status_detailed`); как устроен диалог настройки; как обрабатывается кнопка MANUAL (`handle_manual_response`); как отправляется уведомление; как работает `/callbacks`; как различаются config bot, approve bot и log channel.
- `.env.example`, `README.md`, `docs/QR_PAYMENT_SPEC.md`, `QRCONFIG.md`. Вопросы: какие соглашения приняты для env и документации, чтобы новые разделы выглядели так же.

## 5. Ожидаемый контракт новых моков

Написан до этапа 1. Сверять с кодом по правилам этапа 2.

### 5.1 Маршруты

Префиксы выбраны так, чтобы в `kiosk_config.yaml` менялся только адрес, а endpoint оставался таким же, как у реальных шлюзов:

- RB Payment: `POS_TERMINAL_ADDRESS: https://<host>/mocks/RBPayment`, `POS_TERMINAL_ENDPOINT: /api/v1/dcpayment/payment`.
  - `POST /mocks/RBPayment/api/v1/dcpayment/payment?wait=N`
  - `GET  /mocks/RBPayment/api/v1/dcpayment/payment/{kiosk_id}/{order_id}?wait=N`
- RB Fiscal: `FISCAL_DEVICE_ADDRESS: https://<host>/mocks/RBFiscal`, `FISCAL_DEVICE_ENDPOINT: /api/v1/tasks`.
  - `POST /mocks/RBFiscal/api/v1/tasks/{operation}?wait=N`, operation одно из `sell`, `sellReturn`, `print`.
  - `GET  /mocks/RBFiscal/api/v1/tasks/{operation}/{kiosk_id}/{order_id}?wait=N` для sell и sellReturn.
  - `GET  /mocks/RBFiscal/api/v1/tasks/print/{kiosk_id}/{document_kind}/{object_id}?wait=N`.
- Служебные: `GET /mocks/RBPayment/status`, `GET /mocks/RBFiscal/status` по образцу существующих; `GET /mocks/RBPayment/tasks?limit=N` и `GET /mocks/RBFiscal/tasks?limit=N` для просмотра последних задач из базы (отладка).
- Корневой `GET /` дополняется новыми адресами.

Авторизации на этих маршрутах нет, как у реальных шлюзов.

### 5.2 Тела запросов

Payment, §7.1 v8: `{"kiosk_id": "kiosk_001", "order_id": 109308, "sum": 20000}`. `sum` в копейках, целое больше нуля. `kiosk_id` принимать любой непустой (список киосков мок не ведёт).

Fiscal sell и sellReturn, §7.1 v1: `{"kiosk_id", "order_id", "payload"}`. `payload` принимать как есть, обязательные поля для мока: `orderNumber` равен строке `order_id` (иначе 400 VALIDATION_ERROR, как у реального шлюза), `items` непустой список, `payments` непустой список. Сумму `total` для `fiscal_params` брать как сумму `payments[].sum`.

Fiscal print: `{"kiosk_id", "document_kind", "object_id", "order_id" (необязателен), "payload"}`. `payload.orderNumber` равен строке `object_id`, `items` непустой.

### 5.3 Ключи идемпотентности и коды ответов

- Payment: ключ `kiosk_id + order_id`. Повтор с тем же `sum` возвращает ту же задачу, новой не создаёт. Другой `sum`: 422 `{"code":"REQUEST_MISMATCH","message":"sum differs from existing task: existing <amount>","existing":{"state","order_id","amount"}}`.
- Fiscal sell/sellReturn: ключ `kiosk_id + operation + order_id`. Сверка повтора по хэшу `payload` (sha256 от канонического JSON с отсортированными ключами). Расхождение: 422 `{"code":"REQUEST_MISMATCH","message":"payload differs from existing task with the same key","existing":{"state","order_id","document_kind":null,"object_id":null,"payload_hash"}}`.
- Fiscal print: ключ `kiosk_id + document_kind + object_id`, 422 в том же формате с заполненными `document_kind` и `object_id`.
- sellReturn без задачи sell того же `kiosk_id + order_id` в состоянии SUCCESS: 409 `{"code":"NO_SALE","message":"нет успешной задачи sell для заказа <order_id>"}`, задача не создаётся.
- 400 `{"code":"VALIDATION_ERROR","detail":"..."}` на любую ошибку формы, в том числе ошибки Pydantic (их переопределить в 400, 422 занят под REQUEST_MISMATCH). У фискального мока отсутствующий `wait` тоже 400.
- 404 `{"code":"NOT_FOUND"}` только на GET.
- 503 `{"code":"DB_UNAVAILABLE"}`: отдаётся, когда в режиме MANUAL нажата кнопка «503» (см. 6.3), и когда база реально недоступна.
- 202 тело PENDING: payment `{"state":"PENDING","kiosk_id","operation":"payment","order_id","created_at"}`; fiscal то же с `operation` sell/sellReturn/print, для print плюс `document_kind` и `object_id`.
- 200 тело: payment по §7.4 v8 (все поля из `DCPaymentResponse`, включая `state`, `error_code`, `error_message`, `approved_amount`, `terminal_transaction_id`, `send_attempted_at`); fiscal по §7.4 v1 (`TaskResult` из `task_schemas.py`, включая `resolved_by`, `print_fact_reported: true`, `document_printed`, `fiscal_params`).

### 5.4 Параметр wait

- Переданный `wait=N`: держать ответ до N секунд (потолок `RB_WAIT_MAX`, умолчание 30), пока задача не станет терминальной. Успела: 200. Не успела: 202. `wait=0`: ответ сразу.
- Payment без `wait`: режим совместимости v8 §7.1: держать до `RB_COMPAT_HOLD_MAX` (умолчание 25 с), затем 200 с текущим состоянием, в том числе `status: "AWAITING", state: "PENDING"`.
- Fiscal без `wait`: 400.
- Ожидание через `asyncio.Event` на ключ задачи, как в реальном шлюзе, не через sleep-опрос базы.

### 5.5 Исходы задачи

Исход выбирается режимом сервиса (раздел 6) в момент создания задачи; срок выполнения задаёт `delay_seconds` того же сервиса (умолчание 0, то есть терминальна почти сразу). Задача создаётся сразу в AWAITING, «устройство» отрабатывает в фоновой корутине с сильной ссылкой (как `_spawn` в QR-блоке), по истечении delay задача переводится в терминальное состояние, срабатывает Event, уходит вебхук.

Payment:
- SUCCESS: `status: "SUCCESS"`, `state: "SUCCESS"`, `auth_code` 6 цифр, `rrn` 12 цифр, `transaction_id: "0"`, `terminal_transaction_id: "0"`, `terminal_id: "00092240"`, `merchant_id: "11111111"`, `response_code: "00"`, `response_message: "ОДОБРЕНО"`, `amount` и `approved_amount` равны `sum`, `currency_code: "643"`, `receipt_available: true`, `field_90_raw` и оба слипа непустые строки (взять генераторы из сегодняшнего `handle_payment_request`).
- FAILED: `status: "DECLINED"`, `state: "FAILED"`, `error_code: null`, `response_code: "ER3"`, `response_message: "ОПЕРАЦИЯ ПРЕРВАНА^TERMINATED.JPG~"`, `auth_code`, `rrn` null, `approved_amount: null`, слипы null, `receipt_available: false`.
- UNKNOWN: `status: "UNKNOWN"`, `state: "UNKNOWN"`, `error_code: "DC_NO_RESPONSE"`, `error_message: "purchase_http_timeout истёк"`, все поля ответа терминала null, `receipt_available: false`, `field_90_raw` и слипы null.
- Во всех трёх: `payment_id` из автоинкремента базы, `session_id` в формате `{order_id}-{ГГГГММДДччммсс}`, `payment_date` время создания, `send_attempted_at` время создания плюс 0.3 с, `completed_at` время перевода в терминал.

Fiscal sell и sellReturn:
- SUCCESS: `status: "DONE"`, `state: "SUCCESS"`, `resolved_by: "device"`, `document_printed: true`, `fiscal_params` в форме АТОЛ: `total` (сумма payments), `fnNumber: "9999078902005431"`, `registrationNumber: "0000000001012345"`, `fiscalDocumentNumber` автоинкремент, `fiscalReceiptNumber` автоинкремент, `fiscalDocumentSign` 10 цифр, `fiscalDocumentDateTime` ISO с смещением +03:00, `shiftNumber: 1`, `fnsUrl: "https://ofd.example/check"`.
- FAILED: `status: "DECLINED"`, `state: "FAILED"`, `error_code: "DEVICE_DECLINED"`, `error_message: "Устройство отказало до закрытия документа"`, `device_error_code: "35"`, `device_error_message: "Нет бумаги"`, `document_printed: null`, `fiscal_params: null`.
- UNKNOWN: `status: "UNKNOWN"`, `state: "UNKNOWN"`, `error_code: "DEVICE_TIMEOUT_LOG_UNREADABLE"`, `error_message: "нет ответа на закрытии, журнал не прочитан"`, `resolved_by: null`, `document_printed: null`, `fiscal_params: null`.

Fiscal print: те же три исхода; `document_printed` и `fiscal_params` всегда null, в теле есть `document_kind` и `object_id`; UNKNOWN с `error_code: "PRINT_LOST"`; FAILED с `device_error_code: "35"`.

Дополнительно к трём исходам нужен четвёртый для фискального SUCCESS без бумаги: `document_printed: false` (сервер по нему делает sellReturn). Включается отдельной кнопкой в MANUAL и настройкой `/config` (см. 6.3).

### 5.6 Правило просрочки

У задачи в AWAITING есть крайний срок `created_at + RB_PENDING_MAX` (умолчание 60 с). GET или POST, заставший просроченную задачу, закрывает её и только потом отвечает. При старте сервиса все AWAITING в базе закрываются тем же правилом с `error_code: "SERVICE_RESTART"` вместо `EXPIRED_ON_READ`. Терминальные состояния не меняются никогда.

Исход по спеке зависит от отметки `send_attempted_at` (v8 §11.1, v1 §11.1, код `EdgeFiscalController/backend/app/tasks/expiry.py`): без отметки FAILED, с отметкой UNKNOWN. Мок ставит отметку при создании задачи (устройство «видело» задачу), поэтому просрочка в моке всегда даёт UNKNOWN: `status: "UNKNOWN"`, `state: "UNKNOWN"`, `error_code: "EXPIRED_ON_READ"` или `"SERVICE_RESTART"`, у fiscal `resolved_by: "expiry"`, поля ответа устройства null, слипы и `field_90_raw` null. Это согласуется с сервером: по UNKNOWN платежа он не делает sellReturn, по UNKNOWN фискализации только поднимает алерт.

### 5.7 Вебхук

При переводе задачи в терминальное состояние мок шлёт вебхук на каждый адрес из `RB_WEBHOOK_URLS` (список через запятую, умолчание пусто = вебхуки выключены). Формат точно как у реальных шлюзов (`EdgePaymentController/backend/app/tasks/webhook.py`):

- Заголовки: `Content-Type: application/json`, `X-Edge-Kiosk`, `X-Edge-Event` (`{kiosk_id}:payment:{order_id}:{state}` для payment, `{kiosk_id}:{operation}:{order_id}:{state}` для sell/sellReturn, `{kiosk_id}:print:{document_kind}:{object_id}:{state}` для print; сверить с `row.key` в фискальном `webhook.py`), `X-Edge-Attempt` 1-3, `X-Edge-Timestamp` секунды Unix, `X-Edge-Signature` = HMAC-SHA256 от `f"{timestamp}." + body` на секрете, hex.
- Секрет: `RB_WEBHOOK_SECRET_<kiosk_id>`, если задан, иначе `RB_WEBHOOK_SECRET` (умолчание `test-secret`). Должен совпадать с `EDGE_WEBHOOK_SECRET` / `EDGE_FISCAL_WEBHOOK_SECRET` на сервере киоска.
- Тело payment: `{"service":"payment","operation":"payment","kiosk_id","order_id","state","finished_at","result":{тело 200 целиком}}`. Тело fiscal: `{"service":"fiscal","operation","kiosk_id","order_id","document_kind","object_id","state","finished_at","result":{...}}`.
- До 3 попыток с паузами 1, 5, 15 с, HTTP-таймаут 10 с, успех при 2xx. Каждое событие своей корутиной, не блокирует ответ на POST/GET.
- Адреса можно менять на лету командой `/rb_callbacks` в Telegram (по образцу `/callbacks` для QR), значение из env это стартовое.

Адрес приёмника на сервере киоска: `POST {kiosk}/api/v1/edge/webhook`.

## 6. Хранилище и режимы

### 6.1 База

Задачи новых моков живут в базе, а не в памяти: переживают рестарт, иначе идемпотентность и SERVICE_RESTART не проверить. Остальные моки остаются на `InMemoryStorage`, их не переводить.

- SQLAlchemy 2.x async. Строка подключения из `RB_DATABASE_URL`, умолчание `sqlite+aiosqlite:///./data/rbst_mocks.db` (каталог создавать при старте). Если на Railway добавят Postgres, в `RB_DATABASE_URL` подставляется его `DATABASE_URL` с драйвером `postgresql+asyncpg`; код обязан работать с обоими.
- Две таблицы: `rb_payment_tasks` и `rb_fiscal_tasks`, уникальные индексы по ключам из 5.3 (для fiscal два ключа в одной таблице: уникальность по `(kiosk_id, operation, order_id)` для sell/sellReturn и по `(kiosk_id, document_kind, object_id)` для print; проще всего один частичный индекс на каждую пару или две таблицы, решить при реализации, но описать в коде).
- Схему создавать при старте через `metadata.create_all`, миграции не нужны.
- Гонка двух одинаковых POST решается уникальным индексом: IntegrityError на INSERT, повторный SELECT, сверка, как в v8 §7.1 шаг 4.

### 6.2 Режимы

Для `rb_payment` и `rb_fiscal` используется существующий `ServiceConfig`: `mode`, `timeout_seconds`, `default_response`, `sequence_config`, `delay_seconds`.

- AUTO_SUCCESS, AUTO_FAILURE, SEQUENCE: исход известен при создании задачи, задача завершается через `delay_seconds`.
- MANUAL: задача создаётся в AWAITING, в Telegram уходит сообщение с кнопками, задача висит до нажатия или до `timeout_seconds`, по истечении берётся `default_response`. Пока висит, POST/GET честно отвечают 202 по истечении `wait`. Это главный сценарий для проверки сервера: нажать кнопку после того, как сервер ушёл в опрос.
- `delay_seconds` в автоматических режимах нужен, чтобы проверить `wait`: при `delay` больше `wait` сервер должен получить 202 и дойти до результата через GET или вебхук.

### 6.3 Кнопки MANUAL

Для `rb_payment`: ✅ Success, ❌ Failure, ❓ Unknown, 🚫 503. Для `rb_fiscal`: ✅ Success, 🧾 Success no paper (только sell/sellReturn, `document_printed: false`), ❌ Failure, ❓ Unknown, 🚫 503.

«503» означает: задача не создаётся, POST отвечает 503 DB_UNAVAILABLE. Поэтому для MANUAL создание задачи откладывается до ответа из Telegram или таймаута: до этого момента POST держит соединение в пределах `wait`, а при истечении `wait` раньше ответа кнопки задача всё-таки создаётся в AWAITING и дальше ждёт кнопку (503 после этого уже недоступен, кнопка игнорируется с пометкой в логе). Описать это поведение в docstring.

Существующий `determine_response` возвращает SUCCESS/FAILURE/UNAVAILABLE; его не ломать. Для RB сделать свой резолвер с расширенным набором исходов, можно вынести общий код, если это не меняет поведение старых сервисов.

### 6.4 Telegram

- В `/config` два новых пункта: «🏦 RB Payment», «🧾 RB Fiscal», с тем же диалогом выбора режима и последовательности.
- `/config_all` применяет режим и к новым сервисам.
- `/delay` умеет новые сервисы.
- `/status` и `/status_detailed` показывают их.
- `/rb_callbacks`: показать, задать, очистить `RB_WEBHOOK_URLS` на лету.
- Лента логов (log channel или DM) получает строку на каждое событие: создание задачи, терминальный исход, отправку вебхука и его результат, 422/409/503. Для payment в ленте не печатать слипы и `field_90_raw`, как делает сервер киоска.
- `/help` дополнить.

### 6.5 Переменные окружения

Все новые, все с умолчаниями, добавить в `.env.example` с комментариями рядом с блоком QR:
`RB_DATABASE_URL`, `RB_WEBHOOK_URLS`, `RB_WEBHOOK_SECRET`, `RB_WEBHOOK_SECRET_<kiosk_id>`, `RB_WAIT_MAX`, `RB_COMPAT_HOLD_MAX`, `RB_PENDING_MAX`, `RB_PAYMENT_MODE`, `RB_FISCAL_MODE`, `RB_PAYMENT_DELAY_SECONDS`, `RB_FISCAL_DELAY_SECONDS` (стартовые режим и задержка, как `QR_MODE` / `QR_DELAY_SECONDS`).

## 7. Структура кода

Новый код в пакете `rbst/` (например `rbst/db.py`, `rbst/models.py`, `rbst/payment.py`, `rbst/fiscal.py`, `rbst/webhook.py`, `rbst/routes.py`, `rbst/telegram.py`), в `main.py` только `app.include_router(...)` и инициализация базы в lifespan, в `telegram_bot.py` только регистрация новых пунктов и хендлеров. Правки в существующих файлах минимальные и точечные, чтобы diff старого кода читался за минуту.

## 8. Тесты

В репозитории тестов нет. Добавить `tests/` с pytest и `httpx.AsyncClient` поверх FastAPI, бот в тестах не запускать (lifespan с заглушкой или фикстура, которая не трогает Telegram). База в тестах: SQLite в tmp. Минимум сценариев:

1. POST payment `wait=0` даёт 202 с телом PENDING; GET `wait=5` при `delay=1` даёт 200 SUCCESS с полным телом §7.4.
2. Повтор POST с тем же ключом и суммой возвращает ту же задачу (`payment_id` тот же), вторая задача не создана.
3. Тот же ключ, другая сумма: 422 REQUEST_MISMATCH с `existing`.
4. GET неизвестного ключа: 404 `{"code":"NOT_FOUND"}`.
5. AUTO_FAILURE: FAILED с `status: "DECLINED"`; исход UNKNOWN: слипы и `field_90_raw` null.
6. Fiscal sell → SUCCESS с `fiscal_params`; sellReturn до sell → 409 NO_SALE; sellReturn после SUCCESS sell → задача создана.
7. Fiscal print по ключу `document_kind + object_id`, GET по печатному маршруту.
8. Fiscal POST без `wait` → 400. `payload.orderNumber` не равен `order_id` → 400.
9. Просрочка: задача старше `RB_PENDING_MAX` закрывается при GET как UNKNOWN с `EXPIRED_ON_READ`; после рестарта приложения AWAITING закрываются как UNKNOWN с `SERVICE_RESTART`.
10. Вебхук: тестовый приёмник получает тело с верной подписью (пересчитать HMAC в тесте), `X-Edge-Event` стабилен между попытками, после 2xx повторов нет; при 500 на первой попытке есть вторая.
11. Payment без `wait`: при `delay` больше `RB_COMPAT_HOLD_MAX` ответ 200 с `status: "AWAITING"`, `state: "PENDING"`.

Существующие маршруты проверить ручным прогоном или smoke-тестом, что они отвечают как раньше (по README).

## 9. Приёмка на стенде

1. Задеплоить на Railway, убедиться, что без новых переменных сервис стартует и старые маршруты работают, Telegram-команды на месте.
2. В `KIOSK/backend/app/kiosk_config.yaml` для тестового киоска указать `POS_TERMINAL_ADDRESS: https://<railway>/mocks/RBPayment`, `POS_TERMINAL_ENDPOINT: /api/v1/dcpayment/payment`, `FISCAL_DEVICE_ADDRESS: https://<railway>/mocks/RBFiscal`, `FISCAL_DEVICE_ENDPOINT: /api/v1/tasks`; на Railway задать `RB_WEBHOOK_URLS=https://<kiosk>/api/v1/edge/webhook` и `RB_WEBHOOK_SECRET` равный секрету сервера.
3. Прогнать заказ: sell → payment → print, в AUTO_SUCCESS и в MANUAL с задержкой нажатия больше `EDGE_WAIT`, убедиться, что сервер получает 202, затем результат вебхуком, и что заказ закрывается.
4. Прогнать отказ платежа после успешного sell: сервер должен сделать sellReturn, мок должен принять его (есть SUCCESS sell).
5. Прогнать UNKNOWN платежа: сервер не делает sellReturn (см. `fsm_state_handler.py`, compensation gate).

## 10. Результат работы

- Ветка с кодом, тестами, обновлёнными `README.md` (раздел про RB-моки, список маршрутов, пример `kiosk_config.yaml`), `.env.example`, `docs/RB_GATEWAY_MOCKS.md` с кратким описанием поведения и отличий от реальных шлюзов (что упрощено: нет замка устройства, нет сверки по журналу, нет admin-операций, нет частичного одобрения).
- Коммиты и пуш делает владелец репозитория. По окончании выдать список изменённых файлов и текст коммита.

## 11. Открытые вопросы, решения по умолчанию

- База на Railway: SQLite без volume теряется при редеплое. Умолчание: SQLite, этого хватает для рестартов процесса; если нужна живучесть через редеплой, владелец добавляет Railway Postgres и `RB_DATABASE_URL`. Код обязан поддерживать оба.
- Секрет вебхука один на все киоски по умолчанию (`test-secret`), с возможностью секрета на киоск через env. Если сервер проверяет секрет на киоск, задать `RB_WEBHOOK_SECRET_<kiosk_id>`.
- `kiosk_id` мок не проверяет по списку. Если нужен сценарий «неизвестный киоск → 400», добавить env `RB_KIOSK_IDS` (список через запятую, пусто = принимать все).
