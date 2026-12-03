# RB-моки: платёжный и фискальный шлюзы по модели задач

Сервисы `rb_payment` (RB Payment) и `rb_fiscal` (RB Fiscal), пакет `rbst/`. Это моки реальных шлюзов `EdgePaymentController` и `EdgeFiscalController` для сервера киоска ветки `V.9.RobusterEdgesInteraction`: POST создаёт задачу и отвечает 202 PENDING, GET опрашивает по ключу, по терминальному состоянию уходит подписанный вебхук с полным результатом, повтор POST с тем же ключом идемпотентен.

Документ состоит из четырёх частей:

1. [Как пользоваться](#1-как-пользоваться): маршруты, настройка киоска, режимы, переменные.
2. [Отличия от реальных шлюзов](#2-отличия-от-реальных-шлюзов).
3. [Контракт, выведенный из кода](#3-контракт-выведенный-из-кода): что прочитано в спеках, шлюзах и клиенте киоска, со ссылками на файл и строку.
4. [Расхождения с заданием](#4-расхождения-с-заданием): где задание говорило одно, а код другое, и что сделано.

Задание, по которому написан код: `docs/2026-12-02-TASK-rbst-gateway-mocks.md`.

---

## 1. Как пользоваться

### 1.1 Маршруты

```
RB Payment   ключ: kiosk_id + order_id
POST /mocks/RBPayment/api/v1/dcpayment/payment?wait=N
GET  /mocks/RBPayment/api/v1/dcpayment/payment/{kiosk_id}/{order_id}?wait=N

RB Fiscal    ключ чека: kiosk_id + operation + order_id; ключ печати: kiosk_id + document_kind + object_id
POST /mocks/RBFiscal/api/v1/tasks/{sell|sellReturn|print}?wait=N
GET  /mocks/RBFiscal/api/v1/tasks/{sell|sellReturn}/{kiosk_id}/{order_id}?wait=N
GET  /mocks/RBFiscal/api/v1/tasks/print/{kiosk_id}/{document_kind}/{object_id}?wait=N

Служебные
GET  /mocks/RBPayment/status          GET /mocks/RBFiscal/status          режим сервиса
GET  /mocks/RBPayment/tasks?limit=N   GET /mocks/RBFiscal/tasks?limit=N   последние задачи из базы
```

Авторизации нет, как у реальных шлюзов.

### 1.2 Настройка киоска и вебхука

В `KIOSK/backend/app/kiosk_config.yaml` меняется только адрес, endpoint остаётся как у реального шлюза:

```yaml
kiosk_001:
  POS_TERMINAL_ADDRESS: https://<mock-host>/mocks/RBPayment
  POS_TERMINAL_ENDPOINT: /api/v1/dcpayment/payment
  FISCAL_DEVICE_ADDRESS: https://<mock-host>/mocks/RBFiscal
  FISCAL_DEVICE_ENDPOINT: /api/v1/tasks
```

Адрес без слэша в конце: сервер склеивает адрес и endpoint как строки. Печать ходит на тот же `FISCAL_DEVICE_ADDRESS`, `PRINTER_DEVICE_*` новый сервер не читает.

На стороне мока:

```env
RB_WEBHOOK_URLS=https://<kiosk-server>/api/v1/edge/webhook
RB_WEBHOOK_SECRET=<EDGE_WEBHOOK_SECRET сервера>
RB_FISCAL_WEBHOOK_SECRET=<EDGE_FISCAL_WEBHOOK_SECRET сервера, если он отличается>
```

Сервер проверяет платёжные и фискальные вебхуки разными секретами. Если на сервере задан `EDGE_FISCAL_WEBHOOK_SECRET`, отличный от `EDGE_WEBHOOK_SECRET`, моку нужен `RB_FISCAL_WEBHOOK_SECRET`, иначе вебхуки sell, sellReturn и print получат 401. Результат сервер всё равно доберёт через GET.

### 1.3 Коды ответов

| Код | Тело | Когда |
|---|---|---|
| 200 | тело результата, `state` равен `SUCCESS`, `FAILED` или `UNKNOWN` | задача терминальна. У платежа без `wait` ещё и текущее состояние: `status: "AWAITING"`, `state: "PENDING"` |
| 202 | `{"state":"PENDING","kiosk_id","operation","order_id","created_at"}`, у print плюс `document_kind`, `object_id` | задача не стала терминальной за `wait` |
| 400 | `{"code":"VALIDATION_ERROR","detail":...}` | ошибка формы. 422 от FastAPI эти маршруты не отдают |
| 404 | `{"code":"NOT_FOUND"}` | только GET, задачи с таким ключом нет |
| 409 | `{"code":"NO_SALE","message":"нет успешной задачи sell для заказа N"}` | sellReturn без задачи sell того же заказа в SUCCESS; задача не создаётся |
| 422 | `{"code":"REQUEST_MISMATCH","message","existing":{...}}` | тот же ключ, другая сумма или другой состав чека |
| 503 | `{"code":"DB_UNAVAILABLE"}` | кнопка «503» в MANUAL или база на самом деле недоступна |

### 1.4 Параметр wait

- `wait=N`: ответ держится до N секунд, пока задача не станет терминальной. Успела: 200. Не успела: 202. `wait=0`: ответ сразу.
- Потолок: 30 с у платежа (`RB_WAIT_MAX`), 10 с у фискального (`RB_FISCAL_WAIT_MAX`). Большее значение срезается.
- Платёж без `wait`: режим совместимости, удержание до `RB_COMPAT_HOLD_MAX` (30 с), затем 200 с текущим состоянием.
- Фискальный POST без `wait`: 400. У GET без `wait` значение 0.
- Ожидание идёт на `asyncio.Event` ключа задачи, база не опрашивается.

### 1.5 Режимы и исходы

Режимы те же, что у остальных моков, и хранятся в том же `ServiceConfig`: `/config` → «🏦 RB Payment» или «🧾 RB Fiscal». Один режим `rb_fiscal` действует на sell, sellReturn и print.

| Режим | Что происходит |
|---|---|
| AUTO_SUCCESS, AUTO_FAILURE, SEQUENCE | исход известен при создании задачи, задача завершается через `delay_seconds` (`/delay`) |
| MANUAL | в Telegram уходит сообщение с кнопками; нет нажатия за `timeout_seconds` (30): берётся `default_response` |

`delay_seconds` больше `wait` сервера заставляет сервер получить 202 и дойти до результата через GET или вебхук. В MANUAL задержка не применяется.

Исходы платежа:

| Исход | `status` / `state` | Что в теле |
|---|---|---|
| Success | `SUCCESS` / `SUCCESS` | `auth_code` 6 цифр, `rrn` 12 цифр, `response_code "00"`, `response_message "ОДОБРЕНО"`, `approved_amount` равен `amount`, `merchant_id "11111111"`, оба слипа и `field_90_raw` |
| Failure | `DECLINED` / `FAILED` | отказ терминала: `error_code null`, `response_code "ER3"`, `response_message "ОПЕРАЦИЯ ПРЕРВАНА^TERMINATED.JPG~"`, слипы null, `field_90_raw` с XML отказа |
| Unknown | `UNKNOWN` / `UNKNOWN` | `error_code "DC_NO_RESPONSE"`, поля ответа терминала null, слипы и `field_90_raw` null |

`terminal_id` равен `"00092240"` в любом состоянии, `currency_code` равен `"643"`.

Исходы sell и sellReturn:

| Исход | `status` / `state` | Что в теле |
|---|---|---|
| Success | `DONE` / `SUCCESS` | `resolved_by "device"`, `document_printed true`, `fiscal_params` |
| Success no paper | `DONE` / `SUCCESS` | то же, но `document_printed false`: сервер по нему делает sellReturn |
| Failure | `DECLINED` / `FAILED` | `error_code "DEVICE_DECLINED"`, `device_error_code "79"`, `device_error_message "Операция запрещена при закрытой смене"` |
| Unknown | `UNKNOWN` / `UNKNOWN` | `error_code "DEVICE_TIMEOUT_LOG_UNREADABLE"`, `resolved_by null` |

Исходы print: Success (`DONE`), Failure (`DEVICE_DECLINED`, `device_error_code "45"`, «Нет бумаги»), Unknown (`PRINT_LOST`). `document_printed` и `fiscal_params` у print всегда null, в теле есть `document_kind` и `object_id`.

«Success no paper» в автоматических режимах включает команда `/rb_paper off` (обратно `/rb_paper on`): она действует на sell и sellReturn в AUTO_SUCCESS, SEQUENCE и на таймаут MANUAL.

### 1.6 Режим MANUAL и кнопка «503»

Кнопки `rb_payment`: ✅ Success, ❌ Failure, ❓ Unknown, 🚫 503. Кнопки `rb_fiscal`: те же плюс 🧾 Success no paper для sell и sellReturn.

«503» значит «задача не создана, POST отвечает 503 DB_UNAVAILABLE». Поэтому в MANUAL создание задачи отложено до решения оператора:

1. POST пришёл, задачи с таким ключом нет. Сообщение с кнопками уходит в Telegram, POST держит соединение в пределах `wait`.
2. Кнопка нажата до истечения `wait`. «503»: ответ 503, задачи нет. Любая другая: задача создаётся и сразу получает исход, ответ 200.
3. `wait` истёк раньше кнопки. Задача создаётся в AWAITING, ответ 202, задача ждёт кнопку дальше. С этого момента «503» невозможен: нажатие отклоняется всплывающим сообщением и строкой в логе, остальные кнопки работают.
4. При `wait=0` задача создаётся сразу, кнопки «503» в сообщении нет.

Повторный POST того же ключа, пока оператор думает, ждёт то же решение, второе сообщение не уходит. GET в этом окне честно отвечает 404: задачи ещё нет.

Кнопка, нажатая после того, как задачу уже закрыла просрочка или другой запрос, исход не меняет: сообщение в Telegram заменяется на «Too late: task is already …».

Отсчёт `RB_PENDING_MAX` идёт от создания задачи. Задача в MANUAL, которую не решили за это время, закрывается следующим GET как UNKNOWN `EXPIRED_ON_READ`. У фискального порог 15 с: если нужно больше времени на кнопку, поднимите `RB_FISCAL_PENDING_MAX`.

### 1.7 Правило просрочки

- Задача в AWAITING старше порога (платёж 45 с, `RB_PENDING_MAX`; фискальный 15 с, `RB_FISCAL_PENDING_MAX`) закрывается первым же GET или POST, который её прочитал, и только потом уходит ответ: `status "UNKNOWN"`, `state "UNKNOWN"`, `error_code "EXPIRED_ON_READ"`, у фискального `resolved_by "expiry"`.
- При старте сервиса все AWAITING закрываются так же с `error_code "SERVICE_RESTART"`.
- По закрытой задаче уходит вебхук.
- Терминальное состояние не меняется никогда: запись идёт условным `UPDATE ... WHERE status = 'AWAITING'`.

Проверить просрочку проще всего задержкой: `/delay` больше порога.

### 1.8 Вебхук

Уходит на каждый адрес из `RB_WEBHOOK_URLS` при переводе задачи в терминальное состояние. Пустой список выключает вебхуки. Адреса на лету меняет `/rb_callbacks <url1> <url2>`, очищает `/rb_callbacks clear`.

Заголовки: `Content-Type: application/json`, `X-Edge-Kiosk`, `X-Edge-Event`, `X-Edge-Attempt` (1-3), `X-Edge-Timestamp` (секунды Unix), `X-Edge-Signature` = hex от HMAC-SHA256 по `f"{timestamp}." + тело`.

`X-Edge-Event`: `{kiosk_id}:payment:{order_id}:{state}`, `{kiosk_id}:{sell|sellReturn}:{order_id}:{state}`, `{kiosk_id}:print:{document_kind}:{object_id}:{state}`. Один на все попытки.

Тело платежа: `{"service":"payment","operation":"payment","kiosk_id","order_id","state","finished_at","result":{тело 200}}`. Тело фискального: `{"service":"fiscal","operation","kiosk_id","order_id","document_kind","object_id","state","finished_at","result":{тело 200}}`.

До 3 попыток, HTTP-таймаут 10 с, успех при 2xx, пауза 1 с после первой неудачи и 5 с после второй. Доставка не задерживает ответ на POST и GET.

Все вебхуки идут через один клиент с keep-alive: соединения с сервером киоска открываются один раз и используются повторно, одновременно их не больше `RB_WEBHOOK_MAX_CONNECTIONS` (20). Причина: туннель перед сервером киоска считает новые соединения (у бесплатного ngrok около 100 в минуту) и лишние обрывает; при новом соединении на каждую попытку под нагрузкой до сервера доходила треть вебхуков. Вебхук, которому за 10 с не досталось свободного соединения, считается неудачной попыткой (`PoolTimeout` в ленте) и повторяется как обычно. Простаивающее соединение закрывается через 3 с, все соединения закрываются при остановке сервиса. `RB_WEBHOOK_KEEPALIVE=0` возвращает поведение реального шлюза: новое соединение на каждую попытку.

Секрет: у платежа `RB_WEBHOOK_SECRET_<kiosk_id>`, иначе `RB_WEBHOOK_SECRET` (умолчание `test-secret`); у фискального `RB_FISCAL_WEBHOOK_SECRET_<kiosk_id>`, иначе `RB_FISCAL_WEBHOOK_SECRET`, иначе `RB_WEBHOOK_SECRET`.

### 1.9 Telegram

| Команда | Что делает |
|---|---|
| `/config` | пункты «🏦 RB Payment» и «🧾 RB Fiscal», тот же диалог режима и последовательности |
| `/config_all` | применяет режим и к новым сервисам |
| `/delay` | задержка «устройства» для новых сервисов, пункт All их тоже включает |
| `/status`, `/status_detailed` | показывают новые сервисы |
| `/rb_callbacks` | показать, заменить, очистить адреса вебхуков |
| `/rb_paper on\|off` | автоматический успех чека с бумагой или без |

Лента (лог-канал или личка админам) получает строку на создание задачи, терминальный исход, каждую попытку вебхука с результатом и на ответы 422, 409, 503. У платежа в ленте нет слипов и `field_90_raw`. Сообщения RB идут простым текстом без Markdown.

Под нагрузкой лента не шлёт сообщение на каждое событие: Telegram принимает от бота около 20 сообщений в минуту в один чат. Пока событий мало, каждое уходит отдельным сообщением с телом. Когда их больше, чем можно отправить по одному, всё накопившееся уходит одной сводкой не чаще раза в 3 секунды: счётчики по видам событий, до 12 строк проблемных событий (отказ, UNKNOWN, 422, 409, 503, неудачная попытка вебхука) и до 12 последних остальных. Темп задаёт `RB_FEED_PER_MINUTE`; значение 0 выключает ленту RB в Telegram. В логе сервиса и в `/mocks/logs` каждое событие остаётся отдельной записью, но `/mocks/logs` хранит только последние 1000.

Как и у остальных сервисов, выбор режима через `/config` сбрасывает задержку в 0 и таймаут MANUAL в 30 с.

### 1.10 Переменные окружения

Все необязательны. Без них сервис стартует на умолчаниях.

| Переменная | Умолчание | Назначение |
|---|---|---|
| `RB_DATABASE_URL` | `sqlite+aiosqlite:///./data/rbst_mocks.db` | база задач. `postgres://` и `postgresql://` сами переводятся на драйвер asyncpg |
| `RB_WEBHOOK_URLS` | пусто | адреса вебхука через запятую |
| `RB_WEBHOOK_SECRET` | `test-secret` | секрет платёжных вебхуков |
| `RB_WEBHOOK_SECRET_<kiosk_id>` | нет | секрет платёжных вебхуков одного киоска |
| `RB_FISCAL_WEBHOOK_SECRET` | `RB_WEBHOOK_SECRET` | секрет вебхуков sell, sellReturn, print |
| `RB_FISCAL_WEBHOOK_SECRET_<kiosk_id>` | нет | то же для одного киоска |
| `RB_WAIT_MAX` / `RB_FISCAL_WAIT_MAX` | 30 / 10 | потолок `wait`, с |
| `RB_COMPAT_HOLD_MAX` | 30 | удержание платёжного POST без `wait`, с |
| `RB_PENDING_MAX` / `RB_FISCAL_PENDING_MAX` | 45 / 15 | порог просрочки, с |
| `RB_PAYMENT_MODE` / `RB_FISCAL_MODE` | `AUTO_SUCCESS` | стартовый режим |
| `RB_PAYMENT_DELAY_SECONDS` / `RB_FISCAL_DELAY_SECONDS` | 0 | стартовая задержка «устройства», с |
| `RB_KIOSK_IDS` | пусто | список известных киосков. Пусто: принимается любой. Задан: неизвестный киоск даёт 400 |
| `RB_FEED_PER_MINUTE` | 20 | сколько сообщений ленты в минуту уходит в Telegram по одному на событие; сверх этого события идут сводкой. 0: лента RB в Telegram выключена |
| `RB_WEBHOOK_KEEPALIVE` | 1 | общий клиент вебхуков с повторным использованием соединений. 0: новое соединение на каждую попытку, как у реального шлюза |
| `RB_WEBHOOK_MAX_CONNECTIONS` | 20 | потолок одновременных соединений общего клиента вебхуков |

База: SQLite на Railway без volume переживает рестарт процесса, но теряется при редеплое. Для живучести через редеплой нужен Railway Postgres и его `DATABASE_URL` в `RB_DATABASE_URL`; параметр `sslmode` в строке сам переводится в `ssl` для asyncpg. Схема создаётся при старте (`metadata.create_all`), миграций нет.

Если база недоступна:

- На старте подключение ждёт не дольше 10 с. Не поднялась: сервис всё равно стартует, старые моки работают, RB-маршруты отвечают 503 `DB_UNAVAILABLE`.
- Дальше RB-маршруты сами пробуют поднять базу по запросу, не чаще раза в 15 с, рестарт сервиса не нужен. Задачи, оставшиеся в AWAITING с прошлого запуска, в этом случае закроет не старт (`SERVICE_RESTART`), а правило просрочки при первом чтении (`EXPIRED_ON_READ`).
- Потеря связи посреди работы даёт 503, а не 500; протухшие соединения пула заменяются перед запросом (`pool_pre_ping`).

### 1.11 Что учесть при работе с сервером киоска

Это факты о сервере, найденные при чтении его кода. Они влияют на то, как тестировать.

- В локальном `KIOSK/backend/.env` стоит `EDGE_WAIT=3`, а не умолчание 25: сервер шлёт POST с `wait=3` и затем GET каждые 3 с. Фискальный `EDGE_FISCAL_WAIT=10`.
- Бюджеты шагов: оплата картой 50 с, фискализация 30 с, печать 20 с (`kiosk_config.yaml:2224-2230`). За 10 с до конца бюджета сервер делает один финальный GET с `wait=0`. У печати цикла GET нет вовсе: POST с `wait=10`, затем сразу финальный GET. Чтобы сервер увидел результат печати, задача должна завершиться за 10 с или прийти вебхуком.
- SUCCESS sell сервер принимает за успех только при `document_printed: true` (строго булево). `false`, `null` и отсутствие поля дают sellReturn.
- UNKNOWN платежа: сервер не делает sellReturn, только алерт. FAILED платежа: делает. UNKNOWN фискализации: алерт без sellReturn.
- 404 `NOT_FOUND` на GET в цикле опроса сервер считает отказом `GATEWAY_NO_TASK` и делает sellReturn.
- Дубликаты вебхуков сервер отсекает по `X-Edge-Event`.
- Сейчас ни один киоск в `kiosk_config.yaml` на RB-моки не указывает: `kiosk_001` смотрит на реальные шлюзы, остальные на старые `/mocks/payment` и `/mocks/fiscal_receipt`.

---

## 2. Отличия от реальных шлюзов

Что упрощено:

- **Нет устройства и его замка.** Исход выбирает режим сервиса, «устройство» это корутина, которая ждёт `delay_seconds`. Кодов `DEVICE_BUSY`, `CONNECTION_ERROR`, `DB_ERROR_BEFORE_SEND`, `WORKER_TIMEOUT` и удержания замка после UNKNOWN нет.
- **Нет сверки по журналу.** Реальный фискальный шлюз перед UNKNOWN читает журнал кассы и часто превращает UNKNOWN в SUCCESS или FAILED (`resolved_by: "log_check"`). В моке просроченный чек остаётся UNKNOWN.
- **Нет дедлайна исполнителя.** Задачу с задержкой больше порога закрывает только читатель (`EXPIRED_ON_READ`) или старт (`SERVICE_RESTART`). Задача, которую никто не читает, остаётся AWAITING, как и у шлюза.
- **Отметка `send_attempted_at` стоит всегда** (создание плюс 0.3 с). Поэтому просрочка всегда даёт UNKNOWN; ветки «без отметки → FAILED» нет.
- **Нет admin-операций** (сверка итогов, смена, тестовый чек) и переключателя режимов fake-адаптера.
- **Нет частичного одобрения:** `approved_amount` всегда равен `amount`, исхода `PARTIAL_APPROVAL` нет.
- **Схема payload упрощена.** Проверяется оболочка и верхний уровень: `taxationType` из перечня, `orderNumber` строкой и равен номеру заказа, `items` и `payments` непустые, у оплат `type` из перечня и `sum` не меньше нуля, поля `type` в payload чека нет. Сами позиции чека и элементы печати принимаются как есть.
- **Хэш payload свой.** Отпечаток для 422 строится по тому же правилу (суммы оплат по порядку и состав `items`), но без нормализации позиций по схеме АТОЛ, поэтому `payload_hash` не совпадает с хэшем реального шлюза для того же тела.
- **Границы ввода свои.** `order_id` и `object_id` больше 2^63-1, бесконечная сумма чека, `kiosk_id` длиннее 50 символов или с символом NUL дают 400; GET с таким `kiosk_id` в пути даёт 404.
- **Список киосков не ведётся**, пока не задан `RB_KIOSK_IDS`. Реальные шлюзы отвечают 400 на неизвестный киоск всегда.
- **Вебхуки идут по общим соединениям.** Реальный шлюз открывает новое соединение на каждую попытку; мок по умолчанию использует соединения повторно (раздел 1.8). Заголовки, подпись, тело, число попыток и паузы те же.
- **Нет таблицы аудита** и индекса «с даты внедрения».

Чего нет у шлюзов, а у мока есть:

- Несколько адресов вебхука и их смена на лету.
- Секрет вебхука на киоск: у шлюза один `WEBHOOK_SECRET` на шлюз.
- Кнопка «503» и отложенное создание задачи в MANUAL.
- Маршруты `/status` и `/tasks`.
- Ошибки собственных валидаторов `kiosk_id` дают 400. Реальный платёжный шлюз на них отвечает 500 из-за ошибки сериализации, спека требует 400.

---

## 3. Контракт, выведенный из кода

Результат этапа 1. Сокращения путей (все относительно `ZeroCulture/`):

| Сокращение | Путь |
|---|---|
| SP8 | `EdgePaymentController/docs/superpowers/specs/2026-11-01-payment-gateway-interaction-spec-v8.md` |
| SP1 | `EdgeFiscalController/docs/superpowers/specs/2026-11-17-fiscal-printing-gateway-interaction-spec-v1.md` |
| P/ | `EdgePaymentController/backend/app/` |
| PY | `EdgePaymentController/backend/edge_payment_config.yaml` |
| F/ | `EdgeFiscalController/backend/app/` |
| FY | `EdgeFiscalController/backend/edge_fiscal_config.yaml` |
| K/ | `KIOSK/backend/app/` |
| KP/ | `K/integrations/payment/providers/inpas/paxim20_rbst/` |
| KF/ | `K/integrations/fiscal/providers/generic/atol22v2f_rbst/` |
| KPR/ | `K/integrations/printer/providers/generic/atol22v2f_rbst/` |

### 3.1 Платёжный шлюз

**Ключ задачи.** `kiosk_id`, операция (всегда payment), `order_id`; `attempt` всегда 1. Один ключ даёт одну задачу, повтор устройство не трогает (SP8:59-72). Индекс `ux_payments_task_key(kiosk_id, order_id, operation_type, attempt)` (P/database/models.py:84-93). Ключ события `f"{kiosk_id}:payment:{order_id}"` (P/tasks/events.py:11-12).

**Состояния.** Внешние: PENDING, SUCCESS, FAILED, UNKNOWN (SP8:78-84). Внутренний `status` → `state`: AWAITING → PENDING, SUCCESS → SUCCESS, DECLINED → FAILED, ERROR → FAILED, UNKNOWN → UNKNOWN, TIMEOUT → UNKNOWN (только старые строки) (SP8:86; P/tasks/classification.py:81-93).

**Маршруты.** Префикс `/api/v1` из `API_V1_STR` (P/main.py:55), роутер `/dcpayment` (P/api/DCPayment.py:25).

- `POST /api/v1/dcpayment/payment?wait=N`: `wait: Optional[int] = Query(None, ge=0)` (P/api/DCPayment.py:52-73).
- `GET /api/v1/dcpayment/payment/{kiosk_id}/{order_id}?wait=N`: `order_id: int`, `wait: int = Query(0, ge=0)` (P/api/DCPayment.py:76-91).

**wait.** Не передан в POST: режим совместимости, удержание `compat_hold_max`, затем 200 с текущим состоянием, включая PENDING. Передан: ожидание не дольше `min(wait, wait_max)`, при истечении 202. `wait=0`: ответ сразу после записи (SP8:242; P/tasks/service.py:153-155, 94, 166-167). У GET без параметра 0 (SP8:273; P/tasks/service.py:178). Числа: `wait_max 30`, `compat_hold_max 30`, `pending_max 45` (SP8:108-126; PY:37-42).

**Тело запроса.** `{"kiosk_id": "kiosk_001", "order_id": 109308, "sum": 20000}` (SP8:246-248). Модель (P/models/DCPaymentPydanticModel.py:24-96): `kiosk_id` строка 1-50 символов, только буквы, цифры, `_` и `-`; `order_id` целое не меньше 1; `sum` целое не меньше 1. Бизнес-правила после схемы (P/logic/PaymentValidators.py:33-57; PY:49-50, 60-61): `sum` от 100 до 10 000 000 копеек, киоск из `terminal_mapping`. Спека: «sum целое больше нуля в пределах business_rules», «kiosk_id строка из terminal_mapping» (SP8:250).

**Коды ответов** (P/api/DCPayment.py:28-49, 69-73, 89-91; SP8:252-257):

- 200: тело по §7.4.
- 202: `{"state":"PENDING","kiosk_id","operation":"payment","order_id","created_at"}` (P/tasks/responses.py:44-51).
- 400 ошибка схемы: `{"code":"VALIDATION_ERROR","detail":[список ошибок Pydantic]}` (P/main.py:44-52). 400 бизнес-правила: `{"code":"VALIDATION_ERROR","detail":"строка"}`. Тексты: `"Payment amount must be at least 1.00 RUB (100 kopecks)"`, `"Payment amount cannot exceed 100000.00 RUB (10000000 kopecks)"`, `"KIOSK ID '<id>' not found in terminal mapping"` (P/tasks/service.py:107-116).
- 404: `{"code":"NOT_FOUND"}`, только GET. Сервер считает «задачи нет» только при этом теле (SP8:275).
- 422: `{"code":"REQUEST_MISMATCH","message":"sum differs from existing task: existing <amount>","existing":{"state","order_id","amount"}}`.
- 503: `{"code":"DB_UNAVAILABLE"}` на `OperationalError` и `InterfaceError` (P/tasks/service.py:28) и на IntegrityError без видимой строки (P/tasks/service.py:132-133).

**Порядок шагов POST** (P/tasks/service.py:151-168; SP8:259-269):

1. Схема тела и `wait`. Ошибка: 400.
2. Бизнес-правила и киоск. Ошибка: 400. Проверка идёт до поиска задачи.
3. SELECT по ключу с правилом просрочки. База недоступна: 503.
4. Строки нет: INSERT AWAITING. IntegrityError: повторное чтение, запуск исполнителя не делается. Иначе Event для ключа и запуск исполнителя с сильной ссылкой (P/tasks/service.py:118-149).
5. Сумма не равна: 422. Сверка по равенству суммы, без хэша (P/tasks/service.py:161).
6. Задача терминальна: 200.
7. Ожидание Event не дольше `wait`, затем чтение с правилом просрочки: 200 или 202 (P/tasks/service.py:93-103).
8. В режиме совместимости 202 превращается в 200.

**Порядок шагов GET** (P/tasks/service.py:172-178; SP8:277-280): чтение с правилом просрочки; нет строки: 404; терминальна: 200; иначе ожидание Event и чтение.

**Тело 200** (P/tasks/responses.py:10-41; P/models/DCPaymentPydanticModel.py:106-138). Поля по порядку: `payment_id` (int), `order_id`, `session_id`, `status`, `state`, `error_code`, `error_message`, `auth_code`, `rrn`, `transaction_id`, `terminal_transaction_id`, `terminal_id`, `merchant_id`, `response_code`, `response_message`, `amount` (запрошенная сумма), `approved_amount`, `currency_code` (всегда `"643"`), `payment_date`, `send_attempted_at`, `completed_at`, `receipt_available`, `field_90_raw`, `customer_receipt`, `merchant_receipt`.

- Для `status` UNKNOWN и TIMEOUT слипы и `field_90_raw` отдаются как null, `receipt_available` false (P/tasks/responses.py:12-14, 37-38). Больше ничего не скрывается.
- `receipt_available = bool(customer or merchant)`.
- `field_90_raw` это весь сырой XML ответа, не одно поле 90.
- `terminal_id` пишется при создании из `terminal_mapping` и заполнен в любом состоянии (P/tasks/repository.py:134-146).
- `session_id`: `f"{order_id}-{ГГГГММДДччммсс}"` по локальному времени хоста (P/sa_protocol/dual_connector_request_helper.py:25-39).
- Даты через `isoformat()`, смещение `+00:00`.
- По состояниям (SP8:351-356): FAILED с ответом терминала это `status DECLINED`, `error_code null`, код и текст из полей 15 и 19; FAILED без ответа это `status ERROR` с `error_code`; UNKNOWN это `error_code` из словаря; PENDING в режиме совместимости это `status AWAITING`, поля ответа терминала null.

**Просрочка** (P/tasks/expiry.py:39-60; SP8:454-473). Задача просрочена, если `status = AWAITING` и создана раньше `now - pending_max`; возраст учитывает только читатель. С отметкой `send_attempted_at`: UNKNOWN, `"отправка в DualConnector начата, результата нет"`. Без отметки: ERROR (FAILED), `"задача закрыта до отправки в DualConnector"`. Коды: `EXPIRED_ON_READ` у читателя, `WORKER_TIMEOUT` у исполнителя, `SERVICE_RESTART` на старте. Запись условным UPDATE `WHERE status = AWAITING`, поля ответа терминала обнуляются (P/tasks/repository.py:158-197). Затем Event и вебхук. Старт закрывает все AWAITING до открытия HTTP (SP8:467-473).

**Вебхук** (P/tasks/webhook.py:28-91; SP8:282-312, 475-477):

- Адрес и секрет одни на шлюз, из `WEBHOOK_URL` и `WEBHOOK_SECRET`; пустой адрес выключает вебхуки.
- Тело: `{"service":"payment","operation":"payment","kiosk_id","order_id","state","finished_at","result"}`, сериализация `json.dumps(body, ensure_ascii=False).encode()` (P/tasks/webhook.py:42-55). Это разделители с пробелами, байты не совпадают с компактным телом ответа 200.
- `X-Edge-Event`: `f"{kiosk_id}:payment:{order_id}:{state}"` (P/tasks/webhook.py:67).
- Подпись: `hmac.new(secret.encode(), f"{timestamp}.".encode() + body, hashlib.sha256).hexdigest()` (P/tasks/webhook.py:38-40). Timestamp `str(int(time.time()))` и подпись считаются заново на каждой попытке.
- `delays=(1, 5, 15)`, `http_timeout=10`, успех при `200 <= status < 300`. Пауза только после неудачной и не последней попытки (P/tasks/webhook.py:68-91).

**Исходы терминала** (P/providers/inpas/codes.py:4; P/providers/inpas/classification.py:36-92). Поле 39 равно 1: SUCCESS. 16, 34, 53: DECLINED без `error_code`. 2: UNKNOWN `PARTIAL_APPROVAL`. 0 или нет поля: UNKNOWN `DC_STATUS_UNDEFINED`. Иное: UNKNOWN `DC_STATUS_UNKNOWN_n`. Таймаут ответа: UNKNOWN `DC_NO_RESPONSE`, `"истёк purchase_http_timeout, ответа нет"`. Обрыв после соединения: UNKNOWN `DC_CONNECTION_LOST`. TCP не установился: ERROR `CONNECTION_ERROR`. Полный словарь: SP8:580-598.

### 3.2 Фискальный шлюз

**Ключи** (SP1:85-94). Чек: `kiosk_id`, `operation` (sell или sellReturn), `order_id`. Печать: `kiosk_id`, `document_kind`, `object_id`; сегодня вид документа один, `SlipAndPINCode`, и `object_id` равен `order_id`. Строка ключа, она же основа `X-Edge-Event`: `f"{kiosk_id}:{operation}:{order_id}"` и `f"{kiosk_id}:print:{document_kind}:{object_id}"` (F/tasks/service.py:66-70; F/tasks/repository.py:65-69). Таблиц две, с отдельными счётчиками `task_id`: `ux_fiscal_tasks_key` и `ux_print_tasks_key` (F/database/models.py:60, 105).

**Состояния.** AWAITING → PENDING, DONE → SUCCESS, DECLINED → FAILED, UNKNOWN → UNKNOWN (SP1:103).

**Маршруты** (F/api/router.py:14; F/api/tasks.py:124-227):

- `POST /api/v1/tasks/sell`, `/sellReturn`, `/print`, `wait: Optional[int] = Query(None, ge=0)`. Другая операция: 400.
- `GET /api/v1/tasks/print/{kiosk_id}/{document_kind}/{object_id}`.
- `GET /api/v1/tasks/{operation}/{kiosk_id}/{order_id}`, операция только sell или sellReturn. Запрос вида `.../tasks/print/kiosk_001/131170` попадает сюда и даёт 400.

**wait.** В POST обязателен: без него 400 `"параметр wait обязателен"` (SP1:238; F/tasks/service.py:235-236). Потолок `wait_max 10`, порог просрочки `pending_max 15` (SP1:119-122; FY:40-45). Режима совместимости нет.

**Тела запросов** (SP1:240-262; F/api/task_schemas.py:62-111). Чек: `{"kiosk_id","order_id","payload"}`, payload: `taxationType` (osn, usnIncome, usnIncomeOutcome, esn, patent), `orderNumber` строкой, `items` и `payments` не пустые, поле `type` не передаётся. Печать: `{"kiosk_id","document_kind","object_id","order_id" необязателен,"payload"}`, payload: `orderNumber`, `items`, `printFooter`.

**400** (F/main.py:142-156; F/tasks/service.py:94-132). `detail` всегда строка. Ошибки схемы: `"loc: msg"` через `"; "`, из loc выброшен `body`. Проверки сервиса: `"kiosk_id обязателен"`, `"kiosk_id '<id>' неизвестен шлюзу (список kiosks в конфигурации)"`, `"document_kind должен быть одним из ['SlipAndPINCode']"`, `"payload: номер заказа обязателен (печатается на документе, §2 п.6)"`, `"payload: номер заказа '<n>' не равен <ожидаемый>"`. Ожидаемый номер: `order_id`, а если его нет, `object_id` (F/tasks/service.py:127). Поле `type` в payload чека: `"payload: поле type не передаётся: тип документа задаёт operation (§7.1)"` (F/providers/fake/adapter.py:72-73).

**Коды ответов** (F/api/tasks.py:76-106): как у платёжного, плюс:

- 409: `{"code":"NO_SALE","message":"нет успешной задачи sell для заказа <order_id>"}` (F/tasks/service.py:246-248).
- 422: `{"code":"REQUEST_MISMATCH","message":"payload differs from existing task with the same key","existing":{"state","order_id","document_kind","object_id","payload_hash"}}`, `payload_hash` существующей задачи.

**NO_SALE.** sellReturn создаётся, только если задача sell того же заказа есть и её `status` равен DONE (SP1:93; F/tasks/service.py:193-197). Проверка идёт, только когда задачи sellReturn ещё нет, и без правила просрочки: зависшая sell в AWAITING тоже даёт 409.

**Сверка повтора** (SP1:94; F/tasks/service.py:73-76; F/providers/fake/adapter.py:78-94). `sha256(json.dumps(fingerprint, sort_keys=True, ensure_ascii=False, default=str))`. Отпечаток чека: `{"payments": [суммы оплат], "items": [позиции после разбора схемой]}`. Отпечаток печати: `{"items": [...]}`. `taxationType`, `orderNumber`, `printFooter` в сверку не входят.

**Порядок шагов POST** (F/tasks/service.py:233-254): схема → `wait` обязателен → оболочка и киоск → payload и номер заказа → хэш → чтение с просрочкой → для sellReturn без строки проверка sell → INSERT (IntegrityError: перечитать) → хэш не равен: 422 → терминальна: 200 → ожидание Event → 200 или 202. GET как у платёжного (F/tasks/service.py:264-270).

**Тело 200** (F/tasks/responses.py:16-41; SP1:280-318). Ключи по порядку: `task_id`, `kiosk_id`, `operation`, `order_id`, `status`, `state`, `error_code`, `error_message`, `device_error_code`, `device_error_message`, `created_at`, `send_attempted_at`, `completed_at`, `resolved_by`, `print_fact_reported`, `document_printed`, `fiscal_params`; только у print ещё `document_kind`, `object_id`.

- `document_printed` и `fiscal_params` отдаются только при `status DONE` и не у print, иначе null.
- `resolved_by`: `device`, `log_check`, `expiry`; у ряда исходов null.
- `print_fact_reported`: объявление адаптера, у АТОЛ `true`.
- `document_printed`: `true` бумага вышла; `false` документ в журнале, бумаги нет; null при `print_fact_reported true` это нарушение контракта (SP1:316-317).
- `fiscal_params` в форме АТОЛ: `total`, `fnNumber`, `registrationNumber`, `fiscalDocumentNumber`, `fiscalReceiptNumber`, `fiscalDocumentSign`, `fiscalDocumentDateTime`, `shiftNumber`, `fnsUrl` (SP1:298-308; F/providers/fake/adapter.py:135-154).

**Тело 202** (F/tasks/responses.py:44-55): `state`, `kiosk_id`, `operation`, `order_id`, `created_at`, у print плюс `document_kind`, `object_id`.

**Просрочка** (F/tasks/expiry.py:40-61; SP1:397-403). Как у платёжного. С отметкой: UNKNOWN, `"обращение к устройству начато, результата нет"`. Без отметки: DECLINED, `"задача закрыта до обращения к устройству"`. `resolved_by "expiry"` в обоих случаях. Для чеков с отметкой шлюз перед UNKNOWN делает сверку по журналу (F/tasks/service.py:155-161).

**Вебхук** (F/tasks/webhook.py). Как у платёжного, отличия: тело `{"service":"fiscal","operation","kiosk_id","order_id","document_kind","object_id","state","finished_at","result"}`, `json.dumps(body, ensure_ascii=False, default=str)`; `X-Edge-Event` равен `f"{row.key}:{state}"`.

**Исходы fake-адаптера** (F/providers/fake/adapter.py; F/tasks/classification.py:44-63, 98-158). Чек: `ok` → DONE, `document_printed true`; `not_printed` → DONE, `document_printed false`, реквизиты есть; `declined` → DECLINED `DEVICE_DECLINED`, `device_error_code "79"`, `error_message "устройство отказало: [79] Операция запрещена при закрытой смене"`; `log_unreadable` → UNKNOWN `DEVICE_TIMEOUT_LOG_UNREADABLE`, `resolved_by null`. Печать: `declined` → `device_error_code "45"`, «Нет бумаги»; обрыв после начала → UNKNOWN `PRINT_LOST`. Словарь кодов: SP1:474-486.

### 3.3 Клиент киоска

**URL.** `post_url = f"{gateway_url}{gateway_endpoint}"`, простая склейка строк (KP/rbst_gateway.py:87). GET: `f"{post_url}/{kiosk_id}/{order_id}"` (KP/rbst_gateway.py:97). Адрес и endpoint из YAML `POS_TERMINAL_ADDRESS`, `POS_TERMINAL_ENDPOINT` (K/integrations/integrations_config.py:56-57). Фискальный: `tasks_url = f"{kkt_host}{kkt_endpoint}"` из `FISCAL_DEVICE_ADDRESS`, `FISCAL_DEVICE_ENDPOINT`; POST `f"{tasks_url}/{operation}"`; GET по ключу чека или печати (KF/rbst_gateway.py:50-53, 126-136). Печать ходит на тот же адрес (K/integrations/integrations_config.py:504-511). `kiosk_id` это имя секции YAML.

**Запрос.** `wait` уходит всегда, в POST и в GET; заголовок `Accept: application/json`; HTTP-таймаут `min(wait + 5, EDGE_CLIENT_TIMEOUT)` (KP/rbst_gateway.py:104-107; KP/rbst_flow.py:44, 79-80).

**Тела.** Платёж: `{"kiosk_id", "order_id", "sum"}`, сумма в копейках (KP/rbst_gateway.py:93). Чек (KF/rbst_payload.py:25-44): `taxationType "usnIncomeOutcome"`, `orderNumber` строкой, `items` с `price`, `amount` в рублях float, одна оплата `{"type":"electronically","sum": рубли}`. sellReturn шлёт тот же payload. Печать (KPR/print_step.py:37-45, 75): `document_kind "SlipAndPINCode"`, `object_id` и `order_id` равны номеру заказа (int), payload `orderNumber`, `printFooter`, `items`.

**Разбор ответа** (KP/rbst_gateway.py:60-77; KF/rbst_gateway.py:97-116):

| Ответ | Что делает сервер |
|---|---|
| 200, `state` SUCCESS, FAILED, UNKNOWN | результат принят |
| 200 с `state: "PENDING"` или 202 с любым телом | PENDING, опрос продолжается |
| 400, любое тело | на POST: FAILED `INTEGRATION_INVALID` |
| 404 с `code: "NOT_FOUND"` | на GET в цикле: FAILED `GATEWAY_NO_TASK` |
| 409 с `code: "NO_SALE"` (фискальный) | FAILED `NO_SALE` без алерта |
| 422 с `code: "REQUEST_MISMATCH"` | по `existing.state`: SUCCESS или UNKNOWN → один GET; FAILED → `INTEGRATION_MISMATCH`; PENDING → опрос (KP/rbst_flow.py:181-191) |
| 503 с `code: "DB_UNAVAILABLE"` | на POST: FAILED `GATEWAY_UNAVAILABLE` |
| прочее, сетевая ошибка | опрос; сетевая ошибка в первые 10 с повторяет тот же POST |

**Поток** (KP/rbst_flow.py:147-310; KF/rbst_flow.py:250-278). POST с `wait = EDGE_WAIT`; затем GET с `wait = min(EDGE_WAIT, остаток - 10)`, пока остаток больше 10 с; затем финальный GET с `wait=0`. Нет результата: UNKNOWN `GATEWAY_DEADLINE`. POST и каждый GET идут в гонке с вебхуком; годный вебхук прерывает текущий запрос.

**Требования к результату.** Через POST и GET поля не проверяются. Из вебхука SUCCESS платежа принимается только с непустыми `payment_id`, `session_id`, `amount` (KP/rbst_flow.py:196-213), SUCCESS чека только с `fiscal_params` в виде объекта (KF/rbst_flow.py:201-211). Бумага: `print_fact_reported is False` → подтверждать нечего; иначе только `document_printed is True` (KF/rbst_codes.py:95-104). Ограничения колонок сервера: `payment_id` целое, `response_code` до 20 символов, `resolved_by` до 20, `device_error_code` до 50, `X-Edge-Event` до 200.

**Вебхук на сервере.** Путь `POST /api/v1/edge/webhook` (K/api/EdgePaymentWebhook.py:38-41, 70). Обработчик по `body.service`: `"fiscal"` → фискальный, иначе платёжный; внутри фискального `operation == "print"` → печать (K/api/EdgePaymentWebhook.py:52-56; KF/rbst_webhook.py:110-113). Проверка (KP/rbst_webhook.py:41-88):

1. Заголовки `X-Edge-Kiosk`, `X-Edge-Event`, `X-Edge-Timestamp`, `X-Edge-Signature` обязательны.
2. `abs(time.time() - int(timestamp)) <= 300`: timestamp целым числом секунд.
3. Секрет платежа: `EDGE_WEBHOOK_SECRET_<kiosk_id>`, иначе `EDGE_WEBHOOK_SECRET` (K/integrations/integrations_config.py:494-497). Секрет фискального и печати: `EDGE_FISCAL_WEBHOOK_SECRET_<kiosk_id>`, иначе `EDGE_FISCAL_WEBHOOK_SECRET`, иначе `EDGE_WEBHOOK_SECRET` (K/integrations/integrations_config.py:525-531).
4. Подпись: `hmac.new(secret.encode(), f"{timestamp}.".encode() + raw_body, hashlib.sha256).hexdigest()`, сравнение с заголовком; считается от сырых байт тела.
5. `kiosk_id` в теле равен `X-Edge-Kiosk`.

Ответы: 200 `{"received": true}`, 401 `{"received": false, "code": "UNAUTHORIZED"}`. Дубликат определяется по `X-Edge-Event` в журнале. `order_id`, у печати `object_id`, обязаны быть числами JSON, иначе сессия не находится.

**Что сервер делает с исходом** (KP/rbst_codes.py:50-75; KP/rbst_apply.py:99-120; KF/rbst_apply.py; K/orchestrator/fsm_state_handler.py:388-467). Порядок шагов заказа: sell → оплата → печать → KDS (K/orchestrator/fsm_spec.py:13-17). FAILED платежа: sellReturn. UNKNOWN платежа: алерт, sellReturn не делается. SUCCESS sell без бумаги: sellReturn. FAILED и UNKNOWN sell: sellReturn не делается, UNKNOWN с алертом. FAILED и UNKNOWN печати: sellReturn.

**Конфигурация сервера** (K/integrations/integrations_config.py:482-531). `EDGE_CLIENT_TIMEOUT` 40, `EDGE_WAIT` 25, `EDGE_FISCAL_CLIENT_TIMEOUT` 20, `EDGE_FISCAL_WAIT` 10. `TIMEOUTS`: `FISCALIZATION 30`, `PAYMENT_CARD 50`, `PRINTING 20` (K/kiosk_config.yaml:2224-2230). `kiosk_001` указывает на реальные шлюзы `http://100.117.14.246:8030` и `:8020` с endpoint `/api/v1/dcpayment/payment` и `/api/v1/tasks` (K/kiosk_config.yaml:18-64).

### 3.4 Этот репозиторий

Номера строк даны по ветке `main` до правок этой задачи.

- **Маршруты** объявлены декораторами на `app`, роутеров не было (main.py:72-395). Глобального обработчика `RequestValidationError` нет, только `QRError` (main.py:116-122): ошибки схемы на старых маршрутах дают 422.
- **lifespan** (main.py:27-52): `start_bot()`, пауза 1 с, привязка бота к `mocks._bot_app`, на остановке `stop_bot()`. Без токена бот не стартует, отправки в Telegram молча пропускаются (telegram_bot.py:776-778; mocks.py:213-214, 827-828).
- **Режимы** (mocks.py:720-773): `determine_response` возвращает SUCCESS, FAILURE, UNAVAILABLE. MANUAL ждёт кнопку опросом словаря `storage.manual_responses` раз в 0.5 с до `timeout_seconds`, затем берёт `default_response`.
- **Генераторы платёжного ответа** (mocks.py:25-52): `generate_field_90_raw`, `generate_receipt_text` переиспользованы; `generate_session_id` даёт формат с `T` и `Z`, отличный от шлюза, поэтому не используется.
- **Фоновые корутины** QR-блока: `_spawn` с набором сильных ссылок (mocks.py:304-313). Вебхук QR через `httpx` без подписи и повторов (mocks.py:184-200).
- **storage** (storage.py:10-41): `configs` это словарь `ServiceConfig` по ключам `payment`, `qr_first_provider`, `fiscal`, `kds`, `printer`. `GET /mocks/config` и `/status` обходят словарь целиком (main.py:274-283; telegram_bot.py:229-263), новые ключи подхватываются сами.
- **Telegram** (telegram_bot.py): подписи `SERVICE_LABELS` (40), клавиатура `/config` (281-288), списки сервисов в `/config_all` (453) и `/delay` (530-538, 627-628), регистрация хендлеров (711-744). Кнопка MANUAL старых моков: `manual_<uuid>_<ответ>`, разбор `split("_")` ровно на три части (646-674), поэтому для RB взят свой префикс `rbm:`.
- **Markdown.** Ключ сервиса и коды с подчёркиванием ломают legacy Markdown (mocks.py:801-807, 840; telegram_bot.py:489, 671). Сообщения RB идут без `parse_mode`, поле `status` записи лога не содержит подчёркиваний.
- **Зависимости.** `httpx` приезжал транзитивно с `python-telegram-bot`; теперь указан явно. Railway стартует `uvicorn main:app` из корня репозитория (railway.json), относительный путь SQLite считается от него.

---

## 4. Расхождения с заданием

Результат этапа 2. Раздел 5 задания написан до чтения кода. Порядок истины: спека, код реального шлюза, код клиента киоска, задание.

1. **Таймауты общие или раздельные.** Задание: один `RB_WAIT_MAX` 30, `RB_PENDING_MAX` 60, `RB_COMPAT_HOLD_MAX` 25. Спеки: платёж `wait_max 30`, `compat_hold_max 30`, `pending_max 45` (SP8:108-126); фискальный `wait_max 10`, `pending_max 15` (SP1:119-122). Делаю по спекам: умолчания 30 / 30 / 45 для платежа, 10 / 15 для фискального, добавлены `RB_FISCAL_WAIT_MAX` и `RB_FISCAL_PENDING_MAX`.
2. **Секрет вебхука.** Задание: `RB_WEBHOOK_SECRET` один на оба сервиса. Код сервера: фискальные вебхуки проверяются `EDGE_FISCAL_WEBHOOK_SECRET` с откатом на `EDGE_WEBHOOK_SECRET` (K/integrations/integrations_config.py:525-531), в локальном `.env` сервера они разные. Делаю: добавлены `RB_FISCAL_WEBHOOK_SECRET` и `RB_FISCAL_WEBHOOK_SECRET_<kiosk_id>`, цепочка зеркалит сервер.
3. **Сверка повтора фискального.** Задание: sha256 от канонического JSON всего payload. Спека и код: отпечаток из сумм оплат и состава `items`, для печати из `items` (SP1:94; F/tasks/service.py:73-76). Делаю отпечаток: смена `taxationType` при тех же позициях не даёт 422.
4. **Тело 400 платёжного.** Задание: `detail` строкой. Код: для ошибок схемы `detail` это список ошибок Pydantic, для бизнес-правил строка (P/main.py:44-52). Делаю как код. У фискального `detail` всегда строка, как в задании.
5. **Валидация платежа.** Задание: `sum` целое больше нуля, `kiosk_id` любой непустой. Спека и код: `sum` в пределах business_rules, от 100 до 10 000 000 копеек; `kiosk_id` до 50 символов из букв, цифр, `_`, `-`; киоск из `terminal_mapping` (SP8:250; P/logic/PaymentValidators.py:33-57). Делаю пределы и формат как в коде. Список киосков по решению задания (раздел 11) по умолчанию не проверяется; `RB_KIOSK_IDS` включает проверку для обоих моков.
6. **`orderNumber` у печати.** Задание: равен строке `object_id`. Спека: «равен строке order_id для sell, sellReturn и для печати SlipAndPINCode» (SP1:262). Код: сверка с `order_id`, а если он не передан, с `object_id` (F/tasks/service.py:127). Делаю как код. Для сервера киоска разницы нет: он шлёт оба равными.
7. **Тексты и коды исходов.** Задание: UNKNOWN платежа `"purchase_http_timeout истёк"`; FAILED чека `"Устройство отказало до закрытия документа"`, код `"35"`, «Нет бумаги»; FAILED печати код `"35"`. Код: `"истёк purchase_http_timeout, ответа нет"` (P/providers/inpas/classification.py); `"устройство отказало: [79] Операция запрещена при закрытой смене"` у чека и `[45] Нет бумаги` у печати (F/providers/fake/adapter.py; F/tasks/classification.py:44-53). Значения задания взяты из примера для Swagger (F/api/task_schemas.py:146-156), который шлюз не отдаёт. Делаю как код.
8. **`terminal_id` в UNKNOWN и PENDING.** Задание: все поля ответа терминала null. Код: `terminal_id` пишется при создании задачи и заполнен всегда (P/tasks/repository.py:134-146). Делаю как код: `"00092240"` в любом состоянии.
9. **`field_90_raw` у отказа.** Задание про него молчит. Код скрывает `field_90_raw` только для UNKNOWN (P/tasks/responses.py:12-14, 38). Делаю: у FAILED `field_90_raw` заполнен XML отказа, слипы null.
10. **`document_kind` и `object_id` в теле 200.** Задание ссылается на `TaskResult`, где они объявлены для всех операций. Код и спека: ключи есть только у print (F/tasks/responses.py:38-40; SP1:315). Делаю как код.
11. **Паузы вебхука.** Задание и спека: паузы 1, 5, 15. Код: пауза только после неудачной попытки, если она не последняя, то есть 1 и 5; значение 15 не используется (P/tasks/webhook.py:68-91). Наблюдаемое поведение одно: три попытки. Делаю цикл как в коде.
12. **Байты тела вебхука.** Задание формат байт не задаёт. Код: `json.dumps(body, ensure_ascii=False)` с пробелами после разделителей, подпись от этих байт (P/tasks/webhook.py:55). Делаю так же, у фискального с `default=str`.
13. **`session_id`.** Формат задания совпал с кодом шлюза. Но готовый генератор `mocks.generate_session_id` даёт другой формат (mocks.py:25-28), вопреки совету задания взять генераторы из `handle_payment_request`. Делаю свой, по коду шлюза; `generate_field_90_raw` и `generate_receipt_text` переиспользованы.
14. **Таблицы.** Задание: две таблицы, для фискального либо частичные индексы, либо две таблицы. Код шлюза: `fiscal_tasks` и `print_tasks`. Делаю три таблицы: `rb_payment_tasks`, `rb_fiscal_tasks`, `rb_print_tasks`. `task_id` чека и печати считаются раздельно, как у шлюза.
15. **Проверка payload.** Задание: `orderNumber`, непустые `items` и `payments`. Код: полная схема АТОЛ, запрет поля `type` (F/api/task_schemas.py:62-111; F/providers/fake/adapter.py:72-73). Делаю верхний уровень схемы и запрет `type`; позиции и элементы печати принимаются как есть (см. раздел 2).
16. **«Настройка /config» для успеха без бумаги.** Задание (5.5) называет кнопку MANUAL и настройку `/config`, а в 6.4 требует тот же диалог режима и последовательности. В этом диалоге только режимы, настройки бумаги в нём нет, а менять его для всех сервисов нельзя по разделу 3. Делаю отдельную команду `/rb_paper on|off`.
17. **GET печати с тремя сегментами.** Задание случай не описывает. Код: `GET .../tasks/print/{kiosk}/{id}` попадает в маршрут чека и даёт 400 (F/api/tasks.py:209-227). Делаю так же.
18. **Реквизиты `fiscal_params`.** Значения задания (`9999078902005431`, `0000000001012345`, время со смещением `+03:00`) совпадают с примером спеки (SP1:298-308) и оставлены. У fake-адаптера шлюза другие тестовые значения и время в UTC; на контракт это не влияет.

Что в задании подтвердилось без поправок: маршруты и префиксы (5.1), тела запросов по форме (5.2), ключи идемпотентности, тела 202, 404, 409, 422, 503 (5.3), правило `wait` (5.4), правило просрочки с отметкой (5.6), заголовки, формула подписи, форматы `X-Edge-Event` и тела вебхука (5.7), путь приёмника на сервере.

---

## 5. Проверка

```bash
pip install -r requirements-dev.txt
pytest
```

Тесты не запускают Telegram-бота. База в тестах: SQLite во временном каталоге. Тот же набор на Postgres: `TEST_RB_DATABASE_URL=postgresql://user@host:5432/dbname pytest`.

| Файл | Что проверяет |
|---|---|
| `tests/test_rb_payment.py` | 202 и 200, повтор и гонка POST, 422, 404, исходы, MANUAL и кнопка 503, просрочка, рестарт, режим совместимости, 400 |
| `tests/test_rb_fiscal.py` | sell, sellReturn и NO_SALE, print по своему ключу, 400, 422, успех без бумаги, просрочка и рестарт |
| `tests/test_rb_webhook_connections.py` | повторное использование соединений, потолок соединений, ожидание свободного соединения как неудачная попытка, замена закрытого сервером соединения, закрытие при остановке, выключатель |
| `tests/test_rb_webhook.py` | подпись по формуле сервера, тело, повторы, секреты по сервисам и киоскам, вебхук после просрочки и рестарта |
| `tests/test_rb_telegram.py` | клавиатуры MANUAL, нажатия, `/rb_callbacks`, `/rb_paper`, регистрация хендлеров |
| `tests/test_rb_feed.py` | лента под нагрузкой: одиночные сообщения, сводка, шаг между сводками, одна отправка за раз, пауза по flood control, выключение |
| `tests/test_rb_robustness.py` | недоступная база и её возврат, неизменность терминального состояния, нестандартный ввод (400, а не 500), SEQUENCE и MANUAL в гонках, потолки `wait`, новые сервисы в `/config`, `/config_all`, `/delay` |
| `tests/test_legacy_smoke.py` | старые маршруты отвечают как раньше, умолчания без новых переменных |
