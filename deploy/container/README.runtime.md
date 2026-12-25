# Native standalone SQLite runtime container

The existing `Dockerfile` is a mesh producer-only pilot and remains unchanged.
This **separate** image runs the exact native `bin/notify-center` entrypoint,
including its authenticated HTTP/MCP routes, delivery workers and graceful
shutdown. Choose the role explicitly: `combined` (one delivery owner), `api`
(no delivery worker/poller) or `passive` (loopback only, non-authoritative).
Provider credentials and adapter addresses must be supplied by the approved
runtime owner; no credentials, host sockets, or persistent data are in the image.

Build from a reviewed revision with the existing native source allowlist:

```sh
set -eu
revision=$(git rev-parse HEAD)
context=$(mktemp -d)
mkdir "$context/source" "$context/image"
git archive --format=tar --output="$context/revision.tar" "$revision"
tar -xf "$context/revision.tar" -C "$context/source"
(cd "$context/source" && python3 server/native_source.py)
cp "$context/source/source.tar.gz" "$context/image/source.tar.gz"
docker build -f "$context/source/deploy/container/Dockerfile.runtime" \
  --build-arg SOURCE_REVISION="$revision" \
  -t noticeplace-runtime:local "$context/image"
```

Use an explicit `NOTICEPLACE_RUNTIME_PROFILE=sqlite-existing`,
`NOTIFY_CENTER_DB=/data/noticeplace-standalone.sqlite3`, and explicit
`NOTIFY_CENTER_ROLE`. The DB must be a regular existing initialized
NoticePlace database without symbolic or hardlink aliases; the runtime must not create an absent one. The native
startup retains its normal schema migrations but opens SQLite in `mode=rw`.
Use an existing secret-backed auth config (`NOTIFY_CENTER_TOKENS_JSON`,
`NOTIFY_CENTER_HEALTH_TOKEN`, `NOTIFY_MCP_TOKEN`) and a UID/GID with access
to the PVC. The auth and provider values must not be committed or logged. Active roles
(default `NOTIFY_CENTER_HOST=0.0.0.0`) require a restricted cluster network
policy and existing authenticated ingress; an explicitly configured bind
address is preserved. Passive stays loopback-only, non-authoritative.

Deploy with exactly one replica, Recreate strategy, one writable PVC and
no second native owner. The runtime holds a nonblocking filesystem advisory
lock adjacent to the DB for the entire process lifetime; do not remove the
lock file. This prevents another instance on the same filesystem, not an
uncoordinated old host or an independent copied database. Drain the old
service and use the operator-approved consistent SQLite transfer before
starting a new primary. A console may share the same PVC read-only.
The standard image deliberately has no ADB executable. Use an approved
node-bound AgentCall or fixed GPTAdmin phone adapter instead of implicit
localhost assumptions, or supply a separately reviewed image with an explicit
absolute executable ADB path. A configured direct Android adapter is rejected
at startup if its executable is missing. Native remote adapter readiness
still requires separate synthetic acceptance; an HTTP health response is not
proof of delivery or telephone availability. Keep secret-backed tokens and existing SSO ingress
trust separated; expose no unqualified route or delivery path.

For synthetic staging, use an isolated existing initialized DB with no
provider credentials or real recipients. Check authenticated health, source,
MCP, role-specific worker behavior, single-owner rejection, and graceful
restart. Runtime healthcheck is role-aware: combined requires authenticated native
storage, dispatcher and service readiness. Public /health remains HTTP 503
with explicit positive in-flight or unresolved receipt counts; this attention
state does not invalidate the combined readiness probe when all service
readiness flags are true. For an existing standalone SQLite runtime, a busy
writer lock can use a bounded read-only probe of the same database identity
and committed state. Health reports that writer lock contention and probe
source; a missing/replaced database, closed writer, failed query or stale
dispatcher is not treated as ready. API accepts the native authenticated
storage-ready response even when its intentionally absent delivery worker
makes /health 503. Passive is non-authoritative and its readiness check fails;
never route public traffic to it. Readiness is not permission to send real notifications. Stop
only the newly owned runtime on rollback; if any writes were accepted,
the old service must not restart from a stale database copy. Coordinate
the authoritative state and rollback with the storage owner.


### Host phone bridge against the authoritative API (opt-in)

This source provides the internal POST routes `/v1/internal/phone-line`
(status/claim/renew/release) and `/v1/internal/phone-sms-receipts`
(report/pending/projected). Status is the **durable line reservation** state,
not proof of physical telephone readiness. The host bridge retains its existing
local PBX, AgentCall socket, phone idle checks and SMS spool projection; it never
opens a second NoticePlace database when configured for remote mode.

- Set `NOTIFY_PHONE_MESH_TOKEN_FILE` on the authoritative API to an absolute
  protected file supplied by the operator. The resolved regular file must be
  service/root-owned and not group-writable, world-accessible or executable;
  use mode 0400/0600, or 0440/0640 with an assigned service group. Kubernetes
  projected Secret symlinks are supported, but their target permissions apply. Set `NOTIFY_PHONE_MESH_HOST` to the
  exact bridge hostname (the current projection owner is
  `roomhacker-server-100`). The API grants only these two route groups to that
  dedicated bearer. No setting means routes are disabled. The token must not be
  the health, MCP, or generic configured producer bearer.
- Set `NOTIFY_PHONE_MESH_API_URL` on the host bridge to the private API's
  authenticated HTTPS origin (or an operator-owned authenticated loopback
  gateway with a literal loopback address). Set `NOTIFY_PHONE_MESH_TOKEN_FILE`
  there to the corresponding protected credential file. Never put the bearer in
  the URL, logs, source, or a request body. No redirects, ambient proxy, raw SQL,
  shared database mount or fallback are used. Partial remote configuration
  fails closed.
- The K3s/API owner must verify the sole authoritative store, the protected
  narrow ingress, the imported receipt and lease state, and the active
  `s21-operator-lease` writer's binding to the same authority before the host
  bridge owner enables remote mode. The bridge conservatively budgets an exact holder's
  remaining lease from request start and rechecks immediately before native
  dispatch (Linux suspend-aware clock); this does not replace the physical
  provider/S21 single-path ownership fence. No user-space deadline can fence
  an arbitrary pause between the final check and the physical effect; clock
  jumps on the writer can also invalidate a time lease. Activation requires
  proof that the physical phone path and the independent operator lease have
  one authoritative owner. Do not start the old mesh store or use its
  stale local copy to make the phone appear ready. Do not test by dialing or
  sending an SMS. Verify authenticated reservation status and synthetic
  receipt handling; actual local phone readiness remains separate.
- Rollout order: deploy the API with the above bindings, verify it with
  synthetic fixtures and a read-only status check, then configure the existing
  host bridge through its operator. If the route is unavailable, the bridge
  must not dial, acquire an alternate store, or discard unknown SMS receipts.
  For rollback leave the incompatible bridge stopped rather than re-enable the
  old writer. The standalone (no remote settings) path still uses its existing
  explicitly configured store.
