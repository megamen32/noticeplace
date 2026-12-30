

<!-- owner-rule:no-personal-phone-tests:2026-10-23:begin -->
## СТРОГОЕ ПРАВИЛО ВЛАДЕЛЬЦА: тестовые звонки только Matrix
Решение владельца от 23.10.2026 02:36 UTC. Действует постоянно, в любое время суток, для всех агентов, дочерних сессий, проверок, демонстраций, канареек и приёмки. Это более позднее ограничение заменяет прежние общие разрешения на голосовые тесты.

1. Запрещено звонить на реальный телефон владельца или любого человека ради разработки, проверки, отладки, демонстрации, приёмки или проверки эскалации. Нельзя использовать PSTN/GSM/SIM/внешний SIP, Android dialer, телефонный fallback или перенаправление для такого теста. Нельзя будить владельца звонком, сигналом вызова либо уведомлением о тесте.
2. Голосовые тесты проводятся только между отдельными тестовыми бот-аккаунтами Matrix/MatrixRTC в изолированной тестовой комнате: агент звонит тестовому агенту/самому себе. Личный аккаунт Matrix владельца, его рабочая комната и его мобильный клиент не являются тестовым собеседником. Перед вызовом подтвердить тестовые account_ref, target и room_id и отсутствие телефонного маршрута/fallback. Если изоляция неизвестна, вызов не выполнять.
3. Немедленно прекратить уже идущий тестовый вызов человеку и отменить относящиеся к нему ожидающие/повторные вызовы. UNKNOWN/accepted вызов не повторять; читать квитанцию и состояние. Не делать новый звонок для проверки этого запрета.
4. Общие фразы «протестируй», «проверь end-to-end», «разрешаю тесты», старые QA-разрешения и наличие контакта/токена не дают разрешения звонить человеку. Исключение возможно только по НОВОМУ явному указанию владельца на конкретный реальный адресат и конкретный звонок. Не запрашивать его ради продолжения обычных тестов: использовать Matrix.
5. Не маркировать тест как боевой инцидент для обхода правила. Тестовые события должны идти в тестовые контакты/комнаты без эскалации на телефон. Настоящие нетестовые инциденты и явно заказанные владельцем реальные звонки сохраняют отдельную действующую политику; не отключать всю связь или чужие вызовы.
6. Руководитель передаёт это правило каждому уже назначенному голосовому/уведомительному исполнителю и включает его в существующий TEST_ACCESS/план приёмки. Доказательство приёмки: тестовые Matrix-участники и квитанция; реальных телефонных наборов/уведомлений владельцу ноль.
<!-- owner-rule:no-personal-phone-tests:2026-10-23:end -->


<!-- noticeplace-qa-credential:2026-11-04:begin -->
## NoticePlace isolated voice QA credential

Reference: `.agents/last-human-commit/qa/qa-voice-a.json` in this NoticePlace
checkout on roomhacker-server-100. This local secret file is intentionally
Git-ignored. The QA directory is mode 0700 and the file is mode 0600; never
print its contents, attach it, copy it into task notes, or force-add it to Git.

The credential belongs to the existing ordinary UserIO principal
`lhc_voice_user_a_20261021`, not the owner. It has `full_access` to that QA
principal and no automatic expiry. This is not a room-limited credential.
Its JSON includes the opaque token id, principal, scope, API base, and the
one-time bearer value. No credential value belongs in this document.

For an authorized QA operation, open that exact file in the local process
with no symlink following, check its private mode and ownership, parse the
JSON in memory, and use its `token` only as the Bearer header for
`https://msg.bezrabotnyi.com`. Log only allowlisted receipt metadata, never
the header or JSON. Do not issue another credential merely to run a test.
The existing UserIO `tests/manual/start_matrix_rtc_fixture_call.py` still
mints an ephemeral credential by default; it must not be run unchanged under
the assumption that it reuses this stored token.

Revocation uses the stored `id` with
`DELETE /v1/personal-tokens/{id}` authenticated as the same QA principal,
or the application's existing `PersonalTokens.revoke(user_id, token_id)`
helper. Confirm the exact id's `revoked_at` afterward. Do not revoke other
credentials or replace an uncertain issuance.

Fixture and receiver details remain in
[UserIO TEST_ACCESS](../universal-userio/.agents/TEST_ACCESS.md).
Token availability is not receiver readiness or call acceptance. Recheck
the exact QA room and participants, disable telephone fallback, and keep one
stable request id with receipt reconciliation for each authorized call.
Do not retry accepted or unknown delivery. Existing contact and data-access
restrictions still apply.
<!-- noticeplace-qa-credential:2026-11-04:end -->

## Маршрут диагностики инцидентов Notice Place

Для AI-диагностики и автоматического исправления инцидентов Notice Place использовать OpenCode через подписной провайдер minimax-coding-plan. Не использовать auto/minimax либо OmniRoute и не делать скрытый fallback. В Agent Herder сохранять явные среду и модель. Имеющийся защищённый ключ не запрашивать снова и не копировать в переписку. Восстановление сессии без LLM и LLM-расследование являются разными механизмами.

## Контракт подтверждения внешних операций

Перед вызовом внешнего провайдера сначала сохранять стабильный ключ операции
и durable outbox-запись. Если ответ потерян после admission, операция получает
статус `reconciliation_pending`, а не конечный `unknown` или `uncertain`.
Worker обязан автоматически выполнить query-only provider readback по тому же
ключу. Только подтверждённые `sent`, `failed` или `cancelled` являются
конечными результатами. Повторная отправка разрешена только после доказанного
отсутствия admission, а подтверждённую или ещё не reconciled операцию нельзя
повторять вслепую. Health обязан показывать pending-readback отдельно и не
рассылать ложное recovery.

## Самостоятельная работа и mesh

Notice Place должен сохранять самостоятельную установку и базовый путь приёма и
доставки без mesh-core, meshd и UserIO; интеграции добавляют возможности, а не
заменяют этот путь. Зависимость конкретного настроенного адаптера от его
провайдера нужно показывать явно, не обещая доставку через недоступный адаптер.
Реплицированное mesh-хранилище — отдельная конфигурация: потеря его core или
кворума не разрешает незаметно переключать запись на локальную SQLite-копию.
Сохраняй идентичность, права, приватность, durable outbox и защиту от повторной
доставки; неизвестный результат сначала сверяй, а не отправляй повторно.
Проверяй автономный и реплицированный режимы отдельно с изолированными данными
и тестовым получателем без реальных уведомлений.

## Требования владельца — в дереве пастуха

Услышал требование владельца об этом проекте — в том же ходу заведи дело в общем списке пастуха (agent-herder): \`goal_set\` с \`topic: "noticeplace"\`, \`parent\`, если у темы есть цель, и \`gain: "owner"\`; первая строка \`text\` — его слова с датой и ссылкой. Отложенному всегда ставь срок \`due\`. Свои предложения заводи так же, без \`gain\`. Отдельного файла с пожеланиями больше нет, из дерева строится и roadmap. В публичный репозиторий не пиши секреты, адреса и личное.

Язык сам по себе не важен: сначала чинить на Python, на Rust переносить по замеру. Переносить в k3s можно в любой удобный момент без согласования.
