# NoticePlace

[Русский](README.ru.md) · [简体中文](README.zh.md)

Turn repeated monitoring alerts into one incident. Follow the diagnosis, choose a repair plan and receive the verified outcome through a configured channel.

```mermaid
flowchart LR
  A["Monitor"] --> B["Incident"] --> C["Human decision"] --> D["Verified result"]
```

## Install

```sh
git clone https://github.com/megamen32/noticeplace.git
cd noticeplace
codex mcp add notify -- python3 "$PWD/mcp/notify_mcp.py"
```

## First use

With Git, Python 3 and Codex CLI installed, register the local server above. In a new Codex session call `noticeplace_instructions` with `{}`. You should see the producer API and recovery instructions. This sends no alert.

[Features](docs/features.md) · [Connect a monitor](docs/producer.md) · [Deployment](deploy/README.md) · [Agent jobs](docs/gptadmin-agent-jobs.md)

MIT, except for the [native server](deploy/README.md#native-source), its
`server/native_source.py`, the modified `bin/noticeplace-api` and the combined
[API container application](deploy/container/README.md) (AGPL-3.0-only).
The npm package and standalone clients remain MIT.
