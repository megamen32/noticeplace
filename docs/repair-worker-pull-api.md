# Repair worker pull API

Notice Place keeps the queue of agent jobs (`gptadmin.agent:health-diagnosis`
and `gptadmin.agent:health-remediation`). It never calls the worker. One
outside worker pulls jobs with three calls. Every call is
`POST`, JSON in and out, `Authorization: Bearer <worker token>`.

Token: `python3 -m notification_center.repair_pull_store --worker agent-herder --project <name> [--project ...]`
prints the value once; only its SHA-256 is stored (`repair_worker_tokens`).
The token opens these three calls only, and only jobs of the listed projects.
Every other route answers `401` to it.

**`/v1/repair-jobs/claim`** `{"request_key": "k1", "lease_seconds": 600}`
→ `{"job": null}` or `{"job": {job_id, kind, project, incident{id,title,body,severity,source_id,host_id,...},
plan?{id,title}, diagnosis?{summary,options,outcome}, continuation?{session_id,harness,attempt_id,evidence_refs},
model?, prompt, request_key, lease_until, status, bans}}` (`bans`: see *Herder's bans* below).
`kind` is `diagnosis`, `repair` (the owner chose `plan`) or `continuation`
(the source check still fails after a repair: continue in the same session).
The oldest due job that the existing rules allow is handed out (project,
deadline, `NOTIFY_HERDER_CONCURRENCY`, one job per incident). The same worker
with the same `request_key` always gets the same job back, never a second one.
`lease_seconds`: 60–3600, default 600.
**Mass failure** (`repair_batch.py`): a new incident waits two minutes, it may heal by itself. When three or
more of one project wait together, they go out as one job: `also` lists the other incidents, the prompt asks
for the common cause, and one report counts for all (each source still checks its own). The owner is asked
once, on the card of the first incident. While that session runs, new incidents of the project wait. When it could not repair, one message speaks
for all of them (count and first titles). Sources that still fail afterwards come back to the same session as one `continuation`.

**`/v1/repair-jobs/{job_id}/heartbeat`** `{"request_key": "k1", "lease_seconds": 600,
"session": {"harness": "opencode", "id": "<native id>", "base_url": "https://<herder ui>"}}`
→ `{job_id, lease_until, operator_replies: [{text, at}], bans, start?}`. Extends the lease.
The first `session` is recorded once and shown on the incident card.
`operator_replies` are the owner's Telegram replies to the card since the claim.

**`/v1/repair-jobs/{job_id}/report`** `{"request_key": "k1", "outcome": "done|not_done|needs_owner|off_watch",
"summary": "<=500 chars", "options": [{"id": "rollback", "title": "Откатить релиз"}], "session": {...}}`
→ `{job_id, recorded, effect, incident_state}`. At most four options.
- diagnosis with options (`done`/`needs_owner`): the owner gets one new Telegram message
  with sound, the summary and a button for every option; the options become the plans
  the owner chooses on the card; the choice queues a `repair` job.
- `done` (needs a recorded session): asks the source for its own check.
  `done` never resolves the incident; only the source check does.
- otherwise: "repair did not finish" card with the summary and options.
- `off_watch` is accepted only on a `repair` job whose plan carries
  `"off_watch": true` and was picked with the owner's Telegram button; a choice
  sent through `health/select` never allows it, whatever actor it names. It ends
  monitoring without a source check or a recovery claim. A mass-repair report
  closes the joined incidents only with `"covers_all": true`. The
  separate `repair.question:<job>` message is edited without buttons.
A repeated identical report returns the same `effect`; a different one is `409`.
After a missed lease the holder may still send a heartbeat or its report, if it had linked a session.

**Lease.** An expired lease without a recorded session goes back to the queue
once. Otherwise (second expiry, or a session was started) the job ends with
"repair did not finish"; Notice Place never starts a second repair by itself.

Errors: `400` body, `401` token, `403` project not listed, `404` job,
`409` this request does not hold the lease or the job is no longer running.

## Herder's bans (the direct way)

Notice Place does not need Agent Herder. When the worker is herder, every `claim` and
`heartbeat` body may carry `"bans": <herder's worker-models settings>`: which accounts
and models each project forbids. Notice Place keeps the whole list as one dated copy
(`herder_bans_copy`). This is the regular refresh: herder's live list whenever it answers.
A list that is empty or unreadable in any part is ignored (never a `400`) and the old copy
stays: an empty list never reads as "no bans". The whole body is limited to 128 000 bytes
like every call of this API: a `bans` that would make the body larger is left out of the
call, since a larger body is refused as a whole and its heartbeat does not extend the lease.

- The claim answer's `job.bans` and the heartbeat answer's `bans` are the copy as far
  as the job's project goes: `{known, project, source, fetched_at, fetched, age_seconds,
  without, exceptAccounts, onlyAccounts, doubtful: {accounts, places}}`. `fetched` is ISO
  time, `age_seconds` how old the copy is. A project the copy does not know (`known: false`)
  gets the accounts and places that any project refuses.
- The direct way (a session the worker starts itself) asks before every start: the
  heartbeat body adds `"start": {"instance": "opencode-noticeplace-local", "model":
  "zai-coding-plan/glm-5.4"}` (`project` only when it is not the job's) and the answer
  carries `start: {verdict, account, reason, allowed, project}`.
  - `allowed`: the copy knows the project and the account, and takes them.
  - `refused`: `account_not_allowed` (a project without the maha account, say),
    `model_not_allowed` or `model_off`; `allowed` names what the project takes instead.
  - `unknown`: nothing certain. No copy at all (`no_copy`), a project the copy does not
    know (`project_unknown` with `refused_by`), an account the copy cannot name where a
    rule names accounts (`account_unknown`), a start without a model where it may be a
    place a rule names or a switched-off one (`model_unknown`), or a `start` that makes no
    sense (`start_invalid`).

On `unknown` the worker starts nothing on a doubtful account and reports `needs_owner`,
as for any other question to the owner. A `start` never fails the heartbeat: the lease
goes on as before. A call that is refused (wrong `request_key`, unknown job) keeps no copy.

By hand: `python3 -m notification_center.herder_bans_store` prints the dated copy;
`--worker-models <file|->` keeps herder's `worker-models.json` as the copy (exit 1 when
that file holds no list; the copy is then unchanged). `/health` shows `herder_bans`:
`{copy: false}` or `{copy, source, fetched_at,
fetched, age_seconds, projects: {<project>: {without, exceptAccounts, onlyAccounts}}}`;
it never changes the health status. The copy names accounts and providers, never keys.

## Taking a thing off watch

When the owner decides to stop watching something, its source stops measuring it, so no source check can ever close the
incident. First remove it from the source, then end the incident:
`python3 -m notification_center.off_watch --incident <id> --actor owner:<where they said it>`. The card says that it was
taken off watch; nothing claims a recovery.

`np-repair` must put `"off_watch": true` on the option in the diagnosis report
that is allowed to stop monitoring. After the owner selects that option, its
repair job report must send `"outcome": "off_watch"` (the selected plan is
already carried by the claimed job; do not invent a different plan field).
For a mass-repair job it must send `"covers_all": true` only when the summary
covers every named host; otherwise omit it (or send `false`) and only the lead
incident is closed.
