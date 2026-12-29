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
model?, prompt, request_key, lease_until, status}}`.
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
→ `{job_id, lease_until, operator_replies: [{text, at}]}`. Extends the lease.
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
- `off_watch` is accepted only on a `repair` job whose plan was selected by the
  owner (the recorded actor is `telegram:<allowed id>` or `owner:<where>`). It
  calls the owner-only off-watch close with `owner:<recorded actor>`, without a
  source check or a recovery claim. A mass-repair report closes joined
  incidents only when its shared summary explicitly covers all of them. The
  separate `repair.question:<job>` message is edited without buttons.
A repeated identical report returns the same `effect`; a different one is `409`.
After a missed lease the holder may still send a heartbeat or its report, if it had linked a session.

**Lease.** An expired lease without a recorded session goes back to the queue
once. Otherwise (second expiry, or a session was started) the job ends with
"repair did not finish"; Notice Place never starts a second repair by itself.

Errors: `400` body, `401` token, `403` project not listed, `404` job,
`409` this request does not hold the lease or the job is no longer running.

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
