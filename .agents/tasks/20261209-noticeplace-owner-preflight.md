# Notice Place owner preflight transport regression

Goal: restore the protected owner-state request used before any incident repair session admission. User explicitly requires TDD.

Base: origin/main `49a9f0c0ee9116b0451b69746f6f0bb1e58505a8`. Branch: `fix/noticeplace-owner-preflight-20261209`. Worktree: `/home/roomhacker/agents-projects/.worktrees/noticeplace-owner-preflight-20261209`. Preserve primary checkout screenshot deletions.

Observed: loopback request without the public Host receives HTTP 403 from the installed Rust host guard. Existing Bearer plus `Host: agent.bezrabotnyi.com` receives HTTP 200. Production preflight does not call the existing credential helper even though its previous test checks that helper in isolation.

Initial diagnostic scope (subsequently superseded below): request construction only, preserving global STOP, strict fleet confirmation, existing exact endpoint credential allowlist, and no retry. The Host/auth patch was not implemented.

Separate remaining runtime regressions owned by parent: GPTAdmin loopback 9001 listener absent; Rust project-launch API explicitly unavailable and fleet projection returns remote nodes unreachable. Transport repair alone is not end-to-end recovery. No deployment or live settings changes in this branch.

## Updated scope

Root selected the dedicated supported NoticePlace facade, instead of treating the public Rust cabinet as a project-launch adapter. Root owns public GPTAdmin endpoint configuration; this subtask now fixes accepted profile target continuity. `run_profile` creates on its protected profile URL but `arm_session_autopilot` falls back to the daemon environment/default 18787. Tests exercise real HTTP admission, owner STOP, arming and readback on an isolated alternate loopback target, with an explicit fence preventing any request to the real listener. No Host/auth allowlist expansion is planned.

The earlier Host/Bearer preflight reproduction produced3 failures/2 passes before any production change, but its scratch test/log were truncated by server ENOSPC. That patch was intentionally deferred because it cannot restore unsupported project launch or remote fleet confirmation.

## Implemented constrained diagnostic contract

Parent approved an explicit protected-profile `execution_mode: diagnosis_once` for `health-diagnosis` only. This does not restore unsupported OpenCode automatic continuation. Default `repair` still requires a confirmed autopilot, and `health-remediation` cannot select the limited mode. Global STOP, strict fleet owner confirmation, source gates, dedicated health-launch bearer, and no retry after accepted/unknown admission remain intact.

The helper sends `execution_mode: diagnosis_once` to the chosen facade and rejects source-check continuation before any I/O. It observes one admitted native session at that same endpoint, without arming, resuming, replaying, sending model-produced repair claims, or stopping an accepted diagnostic session merely because autopilot is unavailable. The prompt requires one read-only diagnostic pass. Runtime capabilities and enforcing the facade's native admission contract are owned by the separate Herder subtask.

The bounded final result always carries `observer_only: true`, `resolved: false`, `autopilot_armed: false`, `automatic_continuation: false`, and an explicit capability limitation. Assistant output cannot override those fields. A busy deadline or lost readback retains the original native identity with `awaiting_executor: true`; it does not invent a successful diagnosis or create another turn. Final receipt preservation, incident state, and mute-aware Telegram outcome rendering are owned by the notification subtask. Session callback HTTP schema remains unchanged.

## TDD evidence

All new tests use an isolated real HTTP server with a fence that refuses the production/default Herder target before network I/O. They use synthetic incidents, fixture bearer values and fixture assistant text; no live sessions or messages were created.

- `target-red.txt`: 2 failed / 1 passed before the accepted-target fix. Creation used the selected profile, while arming escaped to default 18787.
- `diagnosis-once-red.txt`: 8 failed / 2 passed before the new protected diagnostic mode.
- `accepted-readback-red.txt`: 2 failed / 10 deselected before preserving accepted identity on timeout/readback failure.
- `mode-admission-red.txt`: 2 failed / 11 deselected before explicit request marker and rejecting a prior repair continuation.
- `helper-green.txt`: 90 passed, including all 13 new HTTP-boundary cases and existing helper, human completion, source continuation and launch completion contracts.

Reproduction command:

```sh
TMPDIR=/dev/shm/noticeplace-profile-tests-20261209 PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python3 -m pytest -q -p no:cacheprovider --tb=short tests/test_health_profile_target.py tests/test_agent_job_helper.py tests/test_human_completion_route.py tests/test_source_continuation_resume.py tests/test_launch_completion_contract.py
```

This subtask changed only `notification_center/agent_job_helper.py`, `tests/test_health_profile_target.py`, this note and its synthetic test evidence. It did not change live configuration, release links, services, Hub routes, credentials, or user messages. Parent owns staging/configuration and end-to-end rollout.

## Supported profile-consumption evidence

The installed `/opt/noticeplace/bin/notify-agent-job` resolves to the 2026-12-05 NoticePlace release `a9c662c8729a`. Its current source calls `run_profile(args.profile, event, args.config, session_callback=...)` without `profile_override`; `--config` defaults through `default_profile_path`. The protected config loader checks exact mode 0600 and current execution-user ownership. Therefore an invocation of that entrypoint reads the protected config, unless its command line or environment selects a different path. The October mesh-kill README claim about an embedded override does not establish current Hub route behavior. Root must verify the live action using an authorized configuration surface or an isolated supported webhook test after staging. A denied `control:hub` capability was not bypassed through raw Hub storage.
