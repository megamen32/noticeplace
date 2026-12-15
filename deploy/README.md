# NoticePlace deployment

## Native source

The combined native API and its new source module (modified 2026-12-13)
are distributed under AGPL-3.0-only, without warranty; see `server/COPYING.API`.
The original MIT permissions and notice in `LICENSE` remain in force for the
reusable modules and clients. The npm and Python client packages remain MIT.
System Python, the OS and independent mesh services are not bundled here.

Every managed installation checks the same `server/native.sha256` before
activation. `GET /v1/instructions` and the Link header advertise anonymous
`GET /source.tar.gz`. Keep this URL reachable through every public ingress.
Extract the archive into an empty directory and follow the install command
below; configure credentials separately. Never archive a running directory.
For modifications, review the explicit input list in `server/native_source.py`,
run `python3 -IB server/native_source.py --refresh` in the clean source checkout,
review the manifest change, and commit both together before packaging.

`deploy/noticeplace` is the canonical lifecycle owner for the two persistent
NoticePlace services. Run it from a downloaded checkout or from the current
managed release.

```bash
sudo ./deploy/noticeplace install
sudo ./deploy/noticeplace upgrade       # run from the newly downloaded checkout
sudo /opt/noticeplace/deploy/noticeplace status
sudo /opt/noticeplace/deploy/noticeplace rollback
```

To prepare a published candidate without changing the active release, service
units, configuration, database or running processes, run from its Git checkout:

```bash
sudo NOTICEPLACE_PUBLISHED_SHA=<published-commit> ./deploy/noticeplace stage
```

The printed candidate path is not active. Staging verifies publication and the
native source manifest, and writes a new immutable release directory; it does
not activate or restart anything. Existing mesh installations additionally
require `NOTICEPLACE_EXPECTED_RELEASE` and the published version tag, just as
for upgrade. `upgrade --no-start` is different: it switches the active release
and changes unit wiring. Staging does not establish primary ownership, fence a
previous writer, reconcile delivery outcomes, or make the old automatic
three-voter updater safe on one node. Keep that updater paused until the owner
has verified those conditions and a safe activation and rollback path. The
existing three-node updater's first configured host remains last in its order;
staging does not change that agreement.

On a three-node mesh, run `sudo ./deploy/noticeplace enable-api-rollout` from
the published checkout on each node. The timer discovers a stable GitHub
Release once per discovery lease and writes one plan into Dqlite. The first
configured mesh host is updated last. Each node runs the regular native
upgrade only at its own turn and checks its running API revision before the
next node can proceed.

Publish each tested mesh API revision as a new stable GitHub Release with an
immutable `vVERSION` tag on the exact source commit. Do not install main
directly on one mesh node: the native upgrade requires the rollout's expected
previous-release path, a strictly increasing version, and the matching tag.
A tagged rollout remains valid when main advances after publication.

Inspect the recorded step with `journalctl -u noticeplace-api-rollout.service`.
An interrupted or blocked step holds the queue until that node reports the
exact target serving HTTP again. Stop the rollout timers on all nodes before
a manual change to the planned version or an API rollback.

`NOTICEPLACE_ROLLOUT_ROLE=passive` makes a timer tick explicitly report
`deferred` with `updated: false` and avoids contacting the database or changing
releases. The default `mesh` role retains the three-voter checks above; unknown
roles fail closed. Passive mode does not prove a primary, fence delivery workers,
or provide a standalone updater. Do not enable it as a substitute for a safe
activation or claim that an update occurred.
`NOTIFY_CENTER_ROLE=observer` starts only a loopback HTTP endpoint and never
opens a database or starts senders or pollers. It rejects business operations
and reports non-authoritative, not-ready health with `state_current: false`.
It is not a synchronized replica and must not be automatically promoted.

`install` and `upgrade` create an immutable release below
`/opt/noticeplace-releases/`, atomically point `/opt/noticeplace` at it, install
the systemd units, and preserve existing `/etc/notification-center*.env` files
and `/var/lib/notification-center*` state. A legacy directory already located
at `/opt/noticeplace` is moved intact into the release directory before the
managed symlink is activated.

`upgrade` does not fetch source code. Download or check out the desired version,
then run its `deploy/noticeplace upgrade`; its committed `HEAD` becomes the new
release. This keeps unrelated working-tree changes out of production. Source
archives without Git metadata deploy their unpacked contents.

On a fresh host the example configuration contains placeholders, so installation
finishes without starting the services. Fill in the two root-owned `0600` files
and start the stack:

```bash
sudoedit /etc/notification-center.env
sudoedit /etc/notification-center-admin.env
sudo /opt/noticeplace/deploy/noticeplace start
```

The persistent services have separate jobs:

- `notification-center.service`, running as `notification-center`, owns the API,
  SQLite-backed queues, AskHuman requests, and external delivery;
- `notification-center-admin.service`, running as root, owns the protected
  operator console;
- `notification-center-admin-apply@.service` is not a daemon. It is a root-owned
  one-shot job used by the admin console to apply validated configuration and
  restart the main service.

## Resource budget

The measured steady working sets on server-100 are approximately 76 MiB for
the main service and 44 MiB for the admin console. The tracked systemd units
therefore enforce these reviewed outer limits:

- main: 512 MiB soft / 1 GiB hard RAM, 256 MiB swap, two CPUs, 256 tasks;
- admin: 256 MiB soft / 512 MiB hard RAM, 128 MiB swap, one CPU, 128 tasks.

Both use reduced I/O weight. AI remediation runs in the separately budgeted
Agent Herder service, so it must not be moved into either NoticePlace cgroup.
Raise these limits only after measuring a real peak and preserving the host
reserve documented by ServersAdministartion.

AskHuman MCP is a per-agent local process, not another system service. It calls
the human-request API owned by `notification-center.service`. AskSecret belongs
to the separate SSS deployment and can hand NoticePlace only an opaque reference
or completion status.

## Removal

The normal removal is reversible:

```bash
sudo /opt/noticeplace/deploy/noticeplace uninstall
```

It stops and removes the runtime wiring but preserves configuration, SQLite
data, and managed releases. Permanent deletion is deliberately separate:

```bash
sudo ./deploy/noticeplace purge --yes
```

`purge` deletes the preserved configuration, data and releases. It removes the
`notification-center` system account only when this deploy command created it.

The host operator executing `deploy/noticeplace` owns deployment and rollback.
Systemd owns process supervision after installation. The repository owns the
unit templates and lifecycle contract. Host-specific nginx SSO inclusion and
external credentials remain operator-owned configuration.

## Infrastructure adapters

Reusable recovery and independent-check adapters live under
`deploy/adapters/`. Operator-specific routes, host identities, service names,
and thresholds belong under `deploy/local/<profile>/` and are copied into
root-owned system configuration during installation. The
`deploy/local/roomhacker/` profile contains the non-secret values for the
current server-100 recovery route.
