# NoticePlace operator console

`NOTIFY_CENTER_ROLE=api` starts the producer HTTP API without delivery workers,
interaction poller or voice acknowledgement watcher. The default `combined`
retains the existing API and worker behavior; other values fail startup. API-only
does not provide distributed fencing, drain running workers or switch traffic.
Use it only with the existing durable store and an independently managed worker.

## Managed operator console

Open [Notice Place](https://notify.bezrabotnyi.com/admin/). After SSO,
nginx strips the `/admin/` prefix and sends requests to the operator console
service, `noticeplace-console-api.service` on port 8094. The public landing
links to this entry. The producer API and HTTP MCP remain separate.

The source of the managed console is
[`ServersAdministartion/automation/noticeplace-console`](https://github.com/megamen32/ServersAdministartion/tree/main/automation/noticeplace-console).
The browser panel is in its `panel/` directory and shares a deployment with
`console_api.py` and `mesh_data.py`. See the
[canonical inventory entry](https://github.com/megamen32/ServersAdministartion/blob/main/docs/inventory/sites/notify.md#operator-console-on-the-canonical-address-2026-10-26)
for routing, verification and rollback.

## Built-in admin listener for a standalone installation

This repository also provides `bin/notify-center-admin`; the sections below
document that listener. It is a separate implementation and is retired on
the managed public service.

`GET /` redirects to `/admin/`. `/admin/` is the protected operator surface,
not a producer API. Nginx uses the existing `auth.bezrabotnyi.com` login flow,
then overwrites `X-Notify-Admin: 1` before proxying to the loopback-only admin
service. The admin listener rejects requests without that trusted header.

The producer API (`/v1/events` and incident actions), health (`/health`), and
HTTP MCP (`/mcp`) have separate Bearer-token boundaries. Admin SSO does not
grant any of those tokens. See [the producer guide](producer-sdk.md) and the
[MCP guide](mcp.md) for client contracts.

## What it manages

- one producer token per project, with a maximum allowed severity;
- Telegram forum routing through the active mode set. The current deploy
  activates `emergency`, `important`, and `log`;
- Telegram topic CRUD through one live editor. Seeded and custom topics can
  both be created, renamed, enabled/disabled, or deleted. Delete removes a
  topic from Notify routing but does not delete Telegram history. A blank
  thread ID creates a Telegram forum topic only when auto-create is enabled;
  otherwise an existing positive thread ID is required;
- automatic call enablement and live timing values for Matrix calls, Android
  Telegram calls, Android phone calls, and critical Telegram repeats;
- the model that analyzes health incidents, chosen from a closed list of exact
  routes;
- scoped consumers through a visual adapter builder;
- built-in delivery profiles `emergency`, `important`, and `log`, shown in the
  same profile table as custom consumers;
- per-consumer quiet hours. New and existing consumers currently default to
  `01:00–09:00 Europe/Moscow` for calls only: messages continue, while queued
  calls are deferred until 09:00. This is intentionally not a global quiet
  window; each consumer stores its own policy.
- event history: the protected console shows event type, producer/plugin,
  correlation, trusted source/proxy IP metadata, parent/child incident links,
  every notification status/attempt/error, and the current outcome. The
  history query field filters the bounded view; secret-like audit fields are
  redacted.

Legacy producer tokens are assigned to one built-in profile by event mode:
`emergency` and `important` keep their matching profiles; all other active
events use `log`. Custom consumer tokens retain their explicit profile. Notify
also records a secret-safe ingress audit event with project, profile, source
IP, trusted proxy IP, and the forwarded-for chain. Optional `operator_note`
metadata is shown in Telegram and the profile/incident views; bearer tokens,
authorization headers, and full request bodies are never recorded.

The consumer builder emits generic linked steps. Each step has a platform,
action, target, retry interval, repeat limit, and optional predecessor. Generic
policies require unique step IDs, exactly one root step, and valid
`previous_step_id` references; server-side validation remains authoritative.

When a project or consumer is created, its token is displayed exactly once.
Copy it into that project's secret store. The console subsequently displays
only a short SHA-256 fingerprint, never the token itself.

## Live settings and restart boundaries

The operator store reads timing values from SQLite. On migration, missing
values fall back to the corresponding startup environment values and are then
available as runtime defaults. Saving the settings writes SQLite and does not
restart Notify; the running worker reads the values for newly scheduled or
retried deliveries. An adapter call already in flight is unchanged.

Disabling automatic calls cancels queued/claimed call work but cannot interrupt
an in-flight call. Producer-scope and legacy environment route changes are a
different boundary: they are applied atomically and restart the main Center,
with rollback if that restart fails. Every accepted mutation appends a root-only
audit record without a raw producer token.

## Модель анализа инцидентов

В блоке «Модель анализа инцидентов» на панели здоровья используется точный
маршрут существующей комбо-модели `omniroute/glm-5.3-flash-minimax-m3.1`
(OpenCode · GLM 5.3 Flash + MiniMax Coding Plan). Состав комбо управляется в
OmniRoute; Notice Place не добавляет собственный второй маршрут или запасной
harness.

Выбор сохраняется в существующей таблице `runtime_settings` под ключом
`health_incident_model` отдельным геттером и сеттером, а не через числовые
живые таймеры. Значение проверяется по точному списку: неизвестный маршрут
отклоняется без изменения состояния. Сохранение идёт только через
SSO/CSRF-форму оператора; сервис не перезапускается, таймеры, адресаты
уведомлений и учётные данные проекта не меняются. Каждое принятое сохранение
пишет в аудит оператора актора, действие и выбранный маршрут без секретов.

Маршрут применяется к новым разборам инцидентов. Уже созданные задачи не
переигрываются и не перезапускаются. Пустое значение использует этот маршрут;
неизвестное значение блокирует запуск, не подменяя его другой моделью.

Панель показывает сохранённый выбор и фактически использованную модель
отдельно. Вторая строка заполняется только из квитанции реального завершённого
запуска (`agent_job_completed` / `agent_job_failed` по разбору или ремонту
здоровья); без такой квитанции сохранённый выбор не выдаётся за выполненный.

## Delivery and escalation semantics

Notify persists deliveries, claims them with a bounded lease, and retries
transport failures. Stable delivery keys prevent routine duplicate scheduling,
but a worker crash after an adapter accepts a request and before Notify records
success can cause lease reclaim and a duplicate external send. Delivery is
therefore at-least-once, not exactly-once.

Matrix, Android Telegram, and Android phone calls are optional real adapter
paths. An unconfigured adapter is a retryable delivery failure. A generic
message webhook may retry HTTP 503 only when its JSON response explicitly says
`{"admitted":false}` from the exact configured HTTPS endpoint (or a literal
loopback HTTP endpoint): the bridge must guarantee that no operation was admitted.
The policy's attempt ceiling still applies. A bare 503, timeout, invalid reply,
or missing receipt is an unknown outcome and is held for reconciliation, not
automatically replayed. The current generic webhook has no receipt-query adapter,
so an operator must reconcile such outcomes. A
successful HTTP/GPTAdmin response proves adapter acceptance only, not that a
phone carrier connected or a person answered.

### Цепочка консьюмера

Откройте **Доставка → Консьюмеры → Настроить**. Выберите шаблон или
измените порядок, канал, адресата и интервалы шагов. Проверьте цепочку
в предпросмотре и сохраните. Предпросмотр проверяет настройки и не
отправляет уведомлений. Встроенные профили открываются для просмотра.

Новый инцидент получает текущую версию цепочки. Повторное событие,
попавшее в открытый инцидент, и все последующие попытки доставки этого
инцидента используют ранее выбранную версию. У инцидентов, созданных до
обновления, версия 0 соответствует цепочке, сохранённой до первого
редактирования. Идентификатор и токен консьюмера сохраняются. При конфликте
версий перечитайте настройки перед сохранением.

При штатном обновлении сначала обновите все узлы, которые принимают
инциденты или выполняют доставки, затем установите консоль с редактором.
После первой правки цепочки откат к воркеру без поддержки версий требует
отдельного плана восстановления. Такой воркер читает только текущую цепочку.

### Подключение проекта и замена токена

В разделе «Подключения» создайте профиль проекта. Для первого теста
используйте комнату Matrix с доступом у настроенной учётной записи.
Сохраните выданный токен в хранилище секретов проекта как
`NOTIFY_CENTER_TOKEN`. Консоль показывает его один раз.

В блоке «Доставка и токены» нажмите «Отправить тестовое сообщение».
Тест проверяет выданный токен и отправляет одно уведомление в комнату
первого шага. Шаг должен быть сообщением Matrix. Тест соблюдает тихие
часы и не запускает эскалацию. Консоль показывает очередь, отказ,
неизвестный исход или квитанцию Matrix. Квитанция доступна после
перезагрузки страницы. У повтора запроса с потерянным ответом сохраняется
исходный ключ операции.

Для замены откройте нужный источник и выпустите новый токен. Пока идёт
замена, работают оба токена. Обновите секрет у источника, проверьте его
и нажмите «Отключить старый токен». Если новый токен потерян или источник
пока не готов, отмените замену. Идентификатор профиля, его политика и
история остаются связаны с тем же консьюмером.

Установите версию с поддержкой замены токенов на всех приёмниках до
включения новой консоли. Перед откатом на версию без поддержки двух
токенов завершите замену либо верните потребителя на действующий токен и
отмените замену. После завершённой замены активный токен читается из
той же записи профиля и предыдущими версиями.

### Сохранённые виды журнала

Примените фильтры в «Инцидентах», затем сохраните вид под именем.
Открытие вида восстанавливает фильтры и сортировку на первой странице.
Виды хранятся в этом браузере для текущего адреса консоли.

## What remains server-owned

Telegram/Matrix/Android credentials, health tokens, phone targets, and fixed
transport credentials stay in server-owned configuration. Producer code must
continue to use its project-scoped token and the documented producer API.

### Повторные звонки и итог

«Пауза между звонками об одной проблеме (сек.)» — горячая настройка, по
умолчанию **3600**. Бюджет сохраняется в SQLite и общий для телефонного,
Telegram- и Matrix-звонка: новый эпизод, ACK/resolve, перезапуск и смена
транспорта не сбрасывают интервал. CPU и load одного сервера считаются одной
проблемой в пределах проекта и получателя. Другие серверы и сигналы имеют
отдельные бюджеты; для обычных событий используется collapse_key/dedup_key.

Учитывается начало попытки, включая неизвестный результат. Отмена до звонка
в тихие часы бюджет не расходует. Лишний повтор отменяется, а не копится на
потом. `0` явно отключает этот предел; некорректное значение возвращает
безопасный часовой предел. Уровень emergency не обходит интервал той же боли.

Итоги приходят текстом и не вызывают звонков: разбор завершён с ожиданием
выбора плана; выполнение остановилось; результат не подтверждён; либо
восстановление подтверждено. ACK не скрывает итог. Исчезновение сигнала у
исходного мониторинга закрывает эпизод с отдельным сообщением «Состояние
восстановилось». Это не выдаётся за ремонт агентом. «Исправление подтверждено»
требует выбранного плана, полезной работы и прежней независимой проверки
источника. Старый недоставленный отрицательный итог отменяется при закрытии.

При открытии панели значения берутся из сохранённых live settings; для ещё
не сохранённых таймеров — из окружения работающего managed worker, включая
systemd drop-ins. Поэтому сохранение формы без редактирования сохраняет
фактические таймеры и явные DB overrides, а не подменяет их нулями из другого
EnvironmentFile.

## Удаление закрытых Telegram-карточек

В `/admin/#telegram-cleanup` для каждого проекта есть отдельная опция
«Удалять после восстановления». По умолчанию она выключена. Сохранение
применяется сразу без рестарта и не меняет настройки других проектов.
Карточка удаляется только после закрытия всех связанных инцидентов и вопросов;
смена срочности (`health.phase_changed`) восстановлением не считается.
История, действия и квитанция удаления остаются в Notice Place.

При включении существующая очередь обработает до100закрытых карточек проекта
за последние48часов. Дальнейшие восстановления попадают в ту же очередь
автоматически. Telegram разрешает удалять обычные сообщения младше48часов;
отказ или неоднозначный результат записывается без слепого повтора. Принятое
удаление не создаёт новую карточку при запоздалом обновлении.


### Optional weekly digest

The owner console summary flag `NOTICEPLACE_WEEKLY_SUMMARY=1` remains display-only.
External delivery is **off by default** and needs a separate explicit opt-in:
`NOTICEPLACE_WEEKLY_DIGEST_SEND=1` on the existing NoticePlace worker. The
owner must additionally set `NOTICEPLACE_WEEKLY_DIGEST_CHAT_ID` to the exact
existing, authorized `notify` group and, if that route has a topic,
`NOTICEPLACE_WEEKLY_DIGEST_TOPIC_ID` to the exact existing topic. A group can
have other participants; its configuration alone does not prove that the
owner is the only viewer. Choose the destination deliberately. This pin only
matches the existing, active `notify` route through `telegram.main`: it
cannot create a route, supply a new address, or use a default, private,
consumer or call route. Missing, disabled, changed or mismatched configuration
fails closed. Incident titles and content stay in the authenticated console;
the notification contains only aggregate weekly counts and repair time. The
repeat count covers all groups, even though the console shows at most five
examples. Causes without confirmed repair include quietly closed incidents;
this is not the count of incidents that are still open.

The default schedule is Monday 09:00 UTC. Optional
`NOTICEPLACE_WEEKLY_SUMMARY_WEEKDAY` (Monday=0 through Sunday=6),
`NOTICEPLACE_WEEKLY_SUMMARY_HOUR` (0–23) and
`NOTICEPLACE_WEEKLY_SUMMARY_MINUTE` (0–59) select the UTC due time. Unknown
channel overrides are rejected; leave `NOTICEPLACE_WEEKLY_SUMMARY_CHANNEL`
unset or `telegram.main`. Removing `NOTICEPLACE_WEEKLY_DIGEST_SEND` stops
new scheduling and refuses an unsent claim. Each ISO week uses one durable
incident and the ordinary delivery receipt lifecycle; an uncertain outcome
is not sent again merely because the worker restarts.
