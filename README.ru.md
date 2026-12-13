# NoticePlace

[Сайт](https://notify.bezrabotnyi.com/) · [Исходники лендинга](web/landing/) · [Публикация и откат](docs/public-landing.md)

[English](README.md) · [中文](README.zh.md) · [Документация](docs/)

![Agent Herder и NoticePlace в production](docs/assets/agent-herder-live.png)

> Агенты продолжают работать. Решение и результат приходят вам в Telegram.

NoticePlace превращает сбои и долгие агентские задачи в один понятный поток: обнаружить → диагностировать → предложить три плана → получить выбор человека → запустить Codex через Agent Herder → независимо проверить → сообщить результат.

```mermaid
flowchart LR
  H["Сигнал здоровья"] --> I["Инцидент без дублей"] --> D["AI-диагноз"] --> P["3 плана"] --> T["Выбор в Telegram"] --> A["Agent Herder + Codex"] --> V["Независимая проверка"] --> R["Результат в Telegram"]
```

- CPU, RAM, диск, failed services, логи и ключевые слова
- Инциденты, дедупликация, повторы и trace ID
- Подписанные кнопки выбора в Telegram
- Codex, OpenCode, Hermes и GPTAdmin jobs
- Supervisor полезного прогресса, а не heartbeat
- Закрытие только после независимой проверки
- Telegram, Matrix-звонки, Android-звонки и расширяемые адаптеры
- AskHuman MCP, SDK продюсера и защищённая админка

## Установка

```bash
codex mcp add notify -- npx -y github:megamen32/noticeplace
```

[Все функции](docs/features.md) · [Production deploy](deploy/README.md) · [API](docs/producer.md) · [Agent jobs](docs/gptadmin-agent-jobs.md)

MIT, кроме изменённого `bin/noticeplace-api` и [серверного приложения
в контейнере](deploy/container/README.md) в целом (AGPL-3.0-only).
Пакет npm и отдельные клиенты сохраняют MIT.
