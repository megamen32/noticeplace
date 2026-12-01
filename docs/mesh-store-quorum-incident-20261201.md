# Mesh store quorum lost during its own restart: the local API's database endpoints failed (2026-12-01)

Found while delivering an unrelated `fleet-health` incident report: the Notice
Place HTTP seam was intermittently unusable, and the reason was inside the
mesh store rather than in the caller. This is a record of the measurement and
its boundaries. No runtime, configuration or release change was made here.

## Symptom

On server-100, the loopback API on `127.0.0.1:8091` behaved like this:

| request | result |
| --- | --- |
| `GET /v1/instructions` | HTTP 200 (no database in this path) |
| `POST /v1/incidents/{id}/health/progress` | HTTP 500 `{"error": "internal error", "type": "OperationalError"}` |
| `GET /v1/incidents/{id}` | connection closed without a response (`Empty reply from server`) |
| `GET /v1/incidents?project=...` | same |

The `GET /v1/incidents` failure was not incident-specific: it reproduced for a
long-resolved incident and for any id, including an unknown one. `GET
/v1/instructions` answering 200 while every database path failed is the
cheapest way to tell "the API is down" from "the store behind the API is down".

## Measured cause

The store is the thing that lost quorum, while it was restarting itself.

- `noticeplace-mesh-store.service` restarted repeatedly: `NRestarts` grew to 9,
  with starts at 18:43:58, 18:44:40, 18:45:22, 18:46:05, 18:46:50 and
  19:20:35 MSK.
- The stop did not fit `TimeoutStopSec=15`: the process still held 3.8–4.1 GB
  RSS and 39 minutes of CPU when systemd sent SIGKILL to the cgroup.
- After a restart the store had to elect a leader again. Until it did, the API
  client hit `FileNotFoundError` on the socket and turned it into
  `sqlite3.OperationalError: mesh SQL outcome unavailable; request was not
  replayed` — the client deliberately refuses to replay an interrupted request,
  so the failure surfaced as an error instead of a silent second execution.
- Inside the store, every SQL round trip to the quorum members
  `192.168.2.5:11491`, `192.168.2.75:11491` and `192.168.2.100:11491` ended in
  `attempt N: ... context deadline exceeded`, and locally
  `SQL operation query/exec interrupted: context deadline exceeded`.

## Concurrent symptom in the rollout coordinator

`noticeplace-api-rollout.service` (timer `noticeplace-api-rollout.timer`, tick
roughly every 30 s) failed in the same window with
`sqlite3.OperationalError: mesh SQL exec/BEGIN: database is locked` at
`queue.initialize()`. The coordinator could not take its own transaction while
the store was busy being restarted, so the rollout reported failure instead of
progressing.

## Recovery

The window closed on its own. After the last restart at 19:20:36 MSK the store
re-elected a leader, and from 19:21 onward:

- the API answered `GET /v1/incidents/{id}` with HTTP 200 in 11–77 ms;
- `noticeplace-api-rollout.service` ticks completed successfully (zero failures
  in the three minutes after 19:21);
- the store logged no further leader or deadline errors, and `NRestarts` stayed
  at 9;
- all three voters were up — server-100, server-44 (`192.168.2.5`) and
  server-88 (`192.168.2.75`).

## Blast radius

Anything that writes to or reads from the local API is affected while the store
has no leader: producers posting events, source verifiers answering
`health/progress` and `health/check-result`, and any operator reading an
incident get an error or a dropped connection. A consumer that only needs
`/v1/instructions` sees nothing wrong at all.

## Boundaries

- No restart of the mesh, no configuration change, no release change and no
  touch of the other two voters was performed while measuring this. The store
  recovered by itself, so nothing was forced.
- The trigger of the restart chain was not established. The rollout service is
  a plausible actor — it stops and starts the store to apply a release — but
  this measurement does not prove it, and the finding is left to the owner of
  that path.
- The quiet API path is not evidence that the mesh is healthy: it never touches
  the database.
- This record describes one observed window. It is not a capacity plan and it
  does not claim the same failure cannot recur.
