# Notice Place notification and OpenCode recovery — 2026-12-09

## User request and current status

The user clarified that Notice Place, not UserIO, is failing: notifications in Telegram and incident sessions in OpenCode are absent. Repair with tests that fail before the fix. The user explicitly requires GPTAdmin submissions through https://mcp.bezrabotnyi.com.

Status: implementation and isolated contract verification in progress. No production recovery has been claimed.

## Confirmed failure chain

1. Production Notice Place health job routes still target loopback port 9001; no process listens there. GPTAdmin now serves on a different internal port. Fifteen queued health diagnoses repeatedly report an unreachable agent job.
2. Current Rust Herder does not implement the previous project-launch route or safe OpenCode automatic continuation. Plain legacy loopback owner-state reads also fail the current authentication/Host contract.
3. Telegram bot authentication and destination membership pass read-only checks. Most recorded sent rows are edits/coalesced receipts; ordinary incident work is intentionally quiet until the AI workflow reaches an eligible question/result state.
4. The system disk briefly had no writable space. Temporary tests use tmpfs; regenerable apt cache was cleared. Later free-space measurements recovered to several GiB; the cause of the broader space change is not attributed to this task.
5. The personal UserIO Telegram AUTH_KEY_DUPLICATED error is separate from the Notice Place bot path and is out of this clarified scope.

## Implementation boundaries

- Preserve original incidents, request keys, pending delivery receipts, owner STOP, mute/quiet rules and unrelated work.
- Use the public GPTAdmin origin, retain the HMAC route keys and exact webhook paths.
- Restore safe initial diagnostic sessions through the current native MCP contract.
- Keep unsupported automatic continuation explicit. A diagnostic result must never claim repaired/resolved or an armed autopilot.
- Allow a narrowly typed, deduplicated blocked diagnostic outcome through the notification policy; do not globally enable old incident cards or telephone escalation.
- Tests use local fixtures. No test messages or calls to real people.

## TDD evidence

### Public GPTAdmin origin

Files: notification_center/http_api.py, tests/test_gptadmin_public_origin.py, deploy/notification-center.env.example.

Red: five tests, seven assertion failures. The old builder silently accepted the retired loopback or another origin despite the intended public-origin contract; malformed expected origins were also ignored.

Green: 40 tests selected by test_gptadmin*.py passed after validating NOTIFY_GPTADMIN_EXPECTED_ORIGIN. The tests cover the actual constructed adapter's POST and GET URLs, HMAC signatures, and stable delivery identity.

The live URL migration is prepared conceptually but is deliberately not yet activated: the downstream helper/facade must be ready before existing jobs reach it.

### Native bridge and diagnostic outcomes

Separate scoped work is in progress. Record exact commits and red/green evidence before integration.

## Integration and live acceptance still required

- Complete and review the helper/native bridge/outcome changes.
- Exercise the installed candidate with an isolated real OpenCode diagnostic session and authenticated public GPTAdmin job readback.
- Publish through each repository's supported path; use the Notice Place tagged quorum rollout, preserving version/CAS checks.
- Apply the protected operator configuration atomically with rollback and preserved credentials.
- Verify one exact queued/current incident session and its genuine Telegram delivery receipt without replaying unknown operations.
- Record exact source revisions, release version, rollout state and remaining capability limitations here.

## Source baselines

Notice Place: origin/main 49a9f0c0ee9116b0451b69746f6f0bb1e58505a8.
Worktree: /home/roomhacker/agents-projects/.worktrees/noticeplace-owner-preflight-20261209.
Branch: fix/noticeplace-owner-preflight-20261209.
Installed baseline: a9c662c8729ae65fe5269eb49cb7e158f49ff514, version 0.1.25.

The proposed nginx loopback compatibility change was abandoned after the user's explicit public-URL instruction. No nginx payload or live configuration was changed.

### Public-origin port review

Two additional RED assertions caught an explicit port zero being treated as the HTTPS default. Explicit ports now retain their identity and invalid port zero is rejected. All six origin tests pass.


## 2026-12-09 resumed after access recovery

GPTAdmin/ShellMCP reads are working again. Root filesystem has about36GiB free; earlier cleanup marker is absent, so no replay. Source worktrees preserved. Live NoticePlace remains0.1.25 and both job URLs remain loopback9001; protected public-origin candidate still matches the original live env hash. Updated candidate VERSION to0.1.26 (GitHub tag absent at read) and documented durable GET-only observation of original admitted session. Observer implementation and Herder native bridge integration remain in progress; no candidate/live acceptance, PR, publication or rollout claimed. Full automatic OpenCode continuation remains unsupported.
