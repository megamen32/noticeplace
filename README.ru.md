# NoticePlace

[English](README.md) · [简体中文](README.zh.md)

NoticePlace объединяет повторные сигналы мониторинга в один инцидент. В выбранный канал приходят диагноз, варианты исправления и результат проверки.

```mermaid
flowchart LR
  A["Мониторинг"] --> B["Инцидент"] --> C["Выбор человека"] --> D["Результат проверки"]
```

## Установка

```sh
git clone https://github.com/megamen32/noticeplace.git
cd noticeplace
codex mcp add notify -- python3 "$PWD/mcp/notify_mcp.py"
```

## Первый запуск

Команды выше требуют Git, Python 3 и Codex CLI. В новой сессии Codex вызовите `noticeplace_instructions` с `{}`. В ответ придут правила отправки событий и восстановления. Уведомление не отправляется.

[Возможности](docs/features.md) · [Подключение мониторинга](docs/producer.md) · [Развёртывание](deploy/README.md) · [Задачи агентов](docs/gptadmin-agent-jobs.md)

MIT, кроме [нативного сервера](deploy/README.md#native-source), его модуля
`server/native_source.py`, изменённого `bin/noticeplace-api` и [серверного приложения
в контейнере](deploy/container/README.md) в целом (AGPL-3.0-only).
Пакет npm и отдельные клиенты сохраняют MIT.
