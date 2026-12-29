# NoticePlace roadmap

## Proposed

- [ ] Provide an operator-supported operation to cancel stale queued jobs by kind without executing them, with explicit counts, reasons, and audit history.
- [x] Send diagnosis and repair directly to Agent Herder. Source checks decide recovery.
- [x] Preserve the selected plan for progress after replacement proposals arrive.

- [x] Event history and parent-child incident audit on the admin site: show
  which producer/client reached which event type, source/proxy IP metadata,
  parent and child incidents, every notification attempt, and the resulting
  outcome.
