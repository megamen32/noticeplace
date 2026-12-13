# NoticePlace

[Website](https://notify.bezrabotnyi.com/) · [Landing source](web/landing/) · [Landing deployment](docs/public-landing.md)

[Русский](README.ru.md) · [中文](README.zh.md) · [Docs](docs/) · [Mesh and recovery status](docs/mesh-ha.md)

![Agent Herder and NoticePlace in production](docs/assets/agent-herder-live.png)

> Your agents keep working. You get the decision and the result in Telegram.

NoticePlace turns failures and long agent jobs into one visible flow: detect → diagnose → offer three plans → let a human choose → run Codex through Agent Herder → verify independently → report the outcome.

```mermaid
flowchart LR
  H["Health signal"] --> I["Deduplicated incident"] --> D["AI diagnosis"] --> P["3 remediation plans"] --> T["Telegram choice"] --> A["Agent Herder + Codex"] --> V["Independent verification"] --> R["Telegram receipt"]
```

- Host CPU, RAM, disk, failed services, logs and keywords
- Durable incidents, deduplication, retries and trace IDs
- Human choice with signed Telegram buttons
- Codex, OpenCode, Hermes and GPTAdmin agent jobs
- Useful-progress supervision, not heartbeat-only checks
- Independent verification before resolution
- Telegram, Matrix calls, Android calls and extensible delivery adapters
- AskHuman MCP, producer SDKs and protected operator console

## Install

```bash
codex mcp add notify -- npx -y github:megamen32/noticeplace
```

For a new integration, call MCP tool `noticeplace_instructions` or
`GET /v1/instructions`; both return the same short, secret-free producer
contract. See the [complete feature list](docs/features.md), [production deployment](deploy/README.md), [producer API](docs/producer.md), and [agent jobs](docs/gptadmin-agent-jobs.md).

For example, ask an MCP client to call `noticeplace_instructions` with `{}`
before connecting a monitoring service. It returns the producer contract;
this read-only call does not send an alert.

## Related projects

- [Agent Herder](https://github.com/megamen32/agent-herder) coordinates coding-agent sessions.
- [UserIO](https://github.com/megamen32/universal-userio) provides communication transports used by NoticePlace.

MIT
