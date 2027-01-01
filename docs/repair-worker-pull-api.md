# Repair worker pull API

Notice Place keeps the queue of agent jobs (`gptadmin.agent:health-diagnosis`
and `gptadmin.agent:health-remediation`). It never calls the worker. One
outside worker pulls jobs with three calls; a fourth, `claim-overdue`, is for
the reserve runner. Every call is `POST`, JSON in and out,
`Authorization: Bearer <worker token>`.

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
`lease_seconds`: 60–3600, default 600. Optional `project` narrows the claim to one
project within the worker token’s scope; it cannot grant access to another project.
**Mass failure** (`repair_batch.py`): a new incident waits two minutes, it may heal by itself. When three or
more of one project wait together, they go out as one job: `also` lists the other incidents, the prompt asks
for the common cause, and one report counts for all (each source still checks its own). The owner is asked
once, on the card of the first incident. While that session runs, new incidents of the project wait. When it could not repair, one message speaks
for all of them (count and first titles). Sources that still fail afterwards come back to the same session as one `continuation`.

**`/v1/repair-jobs/claim-overdue`** `{"request_key": "k1", "lease_seconds": 600, "waited_seconds": 300}`
→ like `claim`, but only a `critical` or `emergency` job whose `due_at` is at least
`waited_seconds` ago (60–3600, default 300): one that sat there and nobody claimed.
The same token and optional `project` filter apply. The actual repair deadline still
runs from the first delivery’s creation, not the current job’s `due_at`.
It is its own path on purpose: a server without it answers `404` and hands out nothing.

**`/v1/repair-jobs/{job_id}/heartbeat`** `{"request_key": "k1", "lease_seconds": 600,
"session": {"harness": "opencode", "id": "<native id>", "base_url": "https://<herder ui>"}}`
→ `{job_id, lease_until, operator_replies: [{id, text, at}], bans, start?, session_admitted?}`. Extends the lease.
The first `session` is recorded once and shown on the incident card. If the heartbeat
carries both `session` and `start`, only an `allowed` verdict can link the session.
`session_admitted: true` confirms that the named session is durably linked to the active
lease. Start a turn only after receiving this confirmation and an `allowed` verdict.
Retry a lost admission response with the same lease and session identity, without starting
a turn. A different session on an already linked lease is rejected with `409`.
`operator_replies` is a sliding window of the latest 20 owner replies to the card since the claim.
Use the stable `id` to track which ones a completed turn consumed, not the window length.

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
as for any other question to the owner. A refused or unknown bans verdict does not
fail the heartbeat: the lease goes on as before. A call that is refused (wrong `request_key`, unknown job) keeps no copy.

By hand: `python3 -m notification_center.herder_bans_store` prints the dated copy;
`--worker-models <file|->` keeps herder's `worker-models.json` as the copy (exit 1 when
that file holds no list; the copy is then unchanged). `/health` shows `herder_bans`:
`{copy: false}` or `{copy, source, fetched_at,
fetched, age_seconds, projects: {<project>: {without, exceptAccounts, onlyAccounts}}}`;
it never changes the health status. The copy names accounts and providers, never keys.

## The runner without herder (`repair_direct`)

`notification_center/repair_direct.py` is a small reserve worker for the day herder is down.
It claims a job only when herder does not:

- herder's `herder_url` does not answer twice in a row (two probes, two seconds apart);
- there is no `herder_url` at all: nobody runs herder for this Notice Place;
- herder is up, but nobody claimed a critical job for `waited_seconds` (`claim-overdue` above).

Notice Place's claim and lease own the job: herder coming back finds it taken and never starts
it twice. Before each turn, the runner asks the bans copy and requires Notice Place to
confirm the session link. Upgrade the server before enabling the unit. It runs one OpenCode session itself (`opencode run --format json --session <id> -m <model>`), keeps
the lease alive and sends the report until Notice Place takes it. The session gets the rules of
herder's `np-repair`: a way back first; no deletion, spending, key change or messages to people;
ask the owner only about those, as a `needs_owner` report with options on the incident card.
`done` resolves nothing by itself; the source check closes the incident.

The runner requires an explicit OpenCode model from the `minimax-coding-plan` subscription.
The example uses a single `model`; there is no fallback to another provider. Optional explicit
`gpt` account lists and a `glm` fallback list preserve prioritized routing only if the
configured subscription exposes those model IDs. The runner does not assume that GPT Sol
high, Astra or GLM 5.4 are available through this subscription. In ordered mode, GPT
accounts in their 30-minute cooldown are skipped. A fresh optional `gpt_headroom_file`
(an absolute operator-managed path) orders accounts by remaining capacity and skips accounts
at zero. Use JSON `{"fetched_at": <Unix seconds>, "remaining_percent": {"<first model id in account>": 80}}`
with an entry for each account; publish updates atomically. Missing, incomplete or stale
snapshots (default `gpt_headroom_max_age_seconds: 300`) fall back to least-recently-used
order, also used to break ties. When the optional `ocx_health` probe fails, GPT candidates are skipped.
A `refused` or `unknown` verdict never starts that model; when no model can start the
runner reports `not_done` with the reasons.

Install, on the machine that runs OpenCode (one unit and one single-project worker token
per project; set each project’s token_file to its own token path):

    install -m 0644 deploy/noticeplace-repair-direct@.service ~/.config/systemd/user/
    mkdir -m 0700 -p ~/.config/noticeplace-repair-direct
    cp deploy/noticeplace-repair-direct.config.example.json ~/.config/noticeplace-repair-direct/config.json
    chmod 0600 ~/.config/noticeplace-repair-direct/config.json      # then edit it
    # Run token issuance in Notice Place’s own checkout with umask 077; keep/copy the token privately.
    python3 -m notification_center.repair_pull_store --worker np-direct-<project> --project <project> \
        > ~/.config/noticeplace-repair-direct/<project>.token
    systemctl --user daemon-reload && systemctl --user enable --now noticeplace-repair-direct@<project>.service

Way back: `systemctl --user disable --now noticeplace-repair-direct@<project>.service`. Jobs then
wait for herder as before. Keep or revoke the worker token separately. Use the same state
directory for the manual runner and the service; a per-project process lock prevents
overlap. Between polls the runner keeps the lease of the job it holds, so `poll_seconds` may be
longer than `lease_seconds`. The transcript file is created before OpenCode starts: a turn without
one was stopped before launch, and it starts after a fresh verdict. Otherwise the runner first
reads the local transcript. Without a terminal receipt it keeps
the turn as `reconciliation_pending` in its private state file and logs the session ID.
While renewing the lease, it uses query-only `opencode session export <id>` to reconcile
the exact turn's reference. An unavailable or incomplete export leaves the turn pending;
no replacement turn is sent. Only an explicit provider rejection before output or tool
work can trigger a model fallback. A reply rejected on three polls leaves the previous
answer intact; the report notes that the reply was not processed.
An unaccepted report remains in the state file. On a validation error, stop the unit, back up the state file, correct
its `answer` using `report_rejected.error`, and restart it. The same rejected payload is
not sent again unchanged.

Config (`config.json`, one file for every project; `projects.<name>` holds what differs):

- `noticeplace_url` (HTTPS; `http://127.0.0.1` only for a drill on one machine), `token_file`
  (the `np-direct` token, an absolute path outside the repo), `session_base_url` (the HTTPS base
  of the OpenCode UI; the session link on the card points there), `workdir` (where the session runs).
- `herder_url`: herder's health (on server-100 `http://127.0.0.1:18787/health`). Without it the
  runner claims any due job at once and sends its own `bans` (herder's `worker-models.json` form)
  with every call, since nobody refreshes the copy.
- `waited_seconds` (60–3600, 300): how long a critical job may wait for herder. `poll_seconds`
  (10–3600, 60, shorter than `waited_seconds`): how often the runner looks. `lease_seconds`
  (60–3600, 600) and `heartbeat_seconds` (240): the lease. The runner caps renewal cadence and heartbeat HTTP timeout at one third of the lease, and stops local work if a renewal is unconfirmed or arrives too late. `max_seconds` (4 h): one turn of the
  session is killed after that.
- `instance` (`opencode-noticeplace-local`): the place the bans copy knows. Set the
  explicit subscription `model` (or use ordered lists as described above).
- `notes`: facts about this machine for the session (data, not instructions).

A Notice Place that never had herder has no copy of the bans, and nothing starts (`no_copy`).
Keep it once by hand, `python3 -m notification_center.herder_bans_store --worker-models <file>`,
or send `bans` in the config as above.

By hand: `python3 -m notification_center.repair_direct --project <name> --once` does one round.
Drill, on a separate Notice Place with no real service and no person:
`python3 scripts/repair-direct-drill.py` (a stand-in OpenCode) or opt in to the real harness
with `--real --model minimax-coding-plan/MiniMax-M3.1-Flash`. A stand-in Herder dies; the runner's session brings it
back, the source check closes the incident, and herder back up starts nothing a second time.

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

## Opt-in native invocation admission (source only)

A trusted worker may ask for `native_admission: true` when claiming. The
claim reply must contain a `native_admission` reference (32 lowercase hex
characters); a missing reference is **not** legacy permission to run. The
reference locates one exact job, incident, project, worker and lease. It is
not a credential and is useless without that worker's Bearer.

Only a trusted native port can use this protocol. At each actual model
invocation, after all queueing and route selection, the port calls
`POST /v1/repair-jobs/{job_id}/native-start` using the worker's existing
authentication. The exact JSON keys are `reference`, `instance`, `account`,
`model`, `session` (the normal link object with harness `opencode`) and
`invocation` (stable for recovery of the same invocation, distinct for a new
one). The request cannot carry a callback, credential or bans override.
The authority evaluates the current persisted #81 bans copy, which must be
known, unambiguous and less than ten minutes old. It checks the incident,
lease, session, and exact account and OpenCode `minimax-coding-plan` model.
The first allowed call pins the session and route. An allowed response
contains `verdict: "allowed"`, `job_id`, the exact request in `binding`, and
`valid_for_ms` (at most 1000 ms, no longer than the lease or fresh copy).
The host counts the entire authority round trip against this duration; it
uses the grant only immediately at the one invocation and never stores it.

An invocation ID is consumed before permission leaves Notice Place. Replay,
expiry, refusal, unknown, missing authority, or mismatched bindings cannot
start a model or fall through to another route. A denial from the authority
seals the claim. An expired native claim is not reissued as a legacy claim.
Heartbeats may keep the lease/bans current but do not grant starts; they
cannot revive the lease or add the initial session. A report uses the session
linked by `native-start`, not a proposed link in the report body.

The direct runner's normal OpenCode CLI is **not** a native port: it cannot
guard internal model calls. The new path needs trusted in-process composition
and is not installed or enabled by the existing unit/config. An interrupted
native turn is recovered by query-only readback, not a new CLI turn. The
Agent Herder hand-out and reserve have a companion change; existing workflows
and legacy claims are not switched over by this patch. Install neither path
until the exact linked changes pass CI and a separately authorized native
composition is available.

For an isolated drill of the native seam, run
`python3 scripts/repair-direct-drill.py --native-fixture`. This uses a separate
SQLite database, loopback HTTP, fresh fixture bans and a stand-in Herder.
The fixture starts the stand-in only through the admitted callback. The drill
requires one durable invocation, one matching callback, closure by the source
check, and no new claim or start after Herder returns. It uses no real model,
provider credentials, or notification recipients; it does not qualify a
production native port or configure the unit.
