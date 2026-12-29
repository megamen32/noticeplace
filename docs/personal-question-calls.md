# Personal AskHuman phone questions

## Architecture boundary

Notice Place
owns question consent, schedule, deduplication, pending state, Telegram
fallback, and the canonical answer. UserIO owns authorized per-account
transport and the available call lifecycle. Agent Herder alone resumes the
exact bound native session.

This source-only question-call protocol is experimental; the installed UserIO
bridge does not yet provide its call-bound confirmation and dial-deadline
controls. The existing MCP one-way TTS call is a different capability and
must not be treated as an AskHuman answer or session resume.

Bound ordinary AskHuman `question` and `choice` requests are reserved once in
`question_phone_calls`. Notice Place keeps the existing Telegram card as the
actionable fallback. Call status exposed on the request is limited to `state`
and `reason`; it contains no caller number, speech transcript, provider output,
or call target.

Calling is opt-in. Preferences are stored in the existing protected
`runtime_settings` database under `question-phone:<recipient>`, so they survive
worker restarts and are shared by Notice Place replicas. The policy must include
an explicit `approval_ref`, enabled state, `Europe/Moscow`, approved weekdays
and exact opening/closing times, `ru-RU`, one already allowed actor, and the
fixed `agentcall.configured_owner` reference. No recipient number is stored in
these preferences. Incomplete preferences leave the question pending in
Telegram. The owner schedule lives in the existing SSO and CSRF protected
`/admin/#question-phone` form. It shows Moscow weekdays 13:00–20:00 as a disabled
draft; enabling it requires selecting an already allowlisted Telegram actor and
checking the explicit consent box. Changes are audited without a phone number.

The dispatcher runs in the existing call worker. It verifies the pending
Agent Herder request and exact native session, checks HumanStop and request
state, enforces the window before reservation and immediately before transport,
and atomically reserves one attempt. An uncertain send or a process restart
does not redial. Ordinary transcripts do not resolve a request. Only an
authenticated native `noticeplace.question.v1` receipt correlated to that
attempt and carrying an explicit confirmed/read-back speech or DTMF answer can
invoke the existing `complete_human_request` path. That path resolves the same
request, edits the same Telegram card, and uses the existing opaque Herder
completion receipt to continue the originating session once.

The call worker allows one minute for Telegram before checking eligibility.
The [versioned UserIO routes](incident-call-chain.md) support Matrix and
Telegram incident calls. `answered` proves pickup only. The client refuses
personal calls before sending anything, with reason
`userio_missing_dial_deadline_and_confirmed_answer`. Telegram stays actionable.
UserIO must enforce the exclusive UTC `not_after` at dial time, deduplicate
by attempt, and provide authenticated readback by that key, including the
call ID, request ID, attempt ID, actor, input method, read-back value and
explicit confirmation. Never retry an ambiguous admission.

After an ambiguous send the worker queries `question_readback(attempt_id)`
after 30 seconds, then backs off to at most 15 minutes between reads, even
across restarts. No read submits a call. An authenticated `sent` receipt
must echo protocol, request and attempt and supply the call ID. It ends
delivery reconciliation; only a separate confirmed answer resolves the card.
`never_admitted` with the same binding ends as `not_called`. Unknown results
remain `reconciliation_pending` with a redacted log entry. If the adapter
reports `readback_unsupported` after an hour, that becomes the final state;
it does not imply that the call failed. Telegram stays available.

Focused synthetic verification:

```sh
python3 -m pytest tests/test_personal_question_calls.py -q
```
