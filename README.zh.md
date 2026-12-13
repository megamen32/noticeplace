# NoticePlace

[English](README.md) · [Русский](README.ru.md)

NoticePlace 将重复的监控告警合并为一个事件。你可以通过配置的渠道查看诊断、选择修复方案并接收验证结果。

```mermaid
flowchart LR
  A["监控"] --> B["事件"] --> C["人工选择"] --> D["验证结果"]
```

## 安装

```sh
git clone https://github.com/megamen32/noticeplace.git
cd noticeplace
codex mcp add notify -- python3 "$PWD/mcp/notify_mcp.py"
```

## 首次使用

上述命令需要 Git、Python 3 和 Codex CLI。在新的 Codex 会话中用 `{}` 调用 `noticeplace_instructions`。返回内容包含事件上报接口和恢复说明，不会发送告警。

[功能](docs/features.md) · [接入监控](docs/producer.md) · [部署](deploy/README.md) · [代理任务](docs/gptadmin-agent-jobs.md)
