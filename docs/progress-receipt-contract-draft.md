# Draft: exact progress receipt after plan replacement

Source-only candidate, not deployment approval. The socket-free HTTP fixture
first demonstrated HTTP 400 after reattaching plans and reopening the database,
even though the same progress request had originally returned 200.

The candidate is disabled by default. Only literal
`NOTIFY_PROGRESS_RECEIPTS_VERSION=v1` enables new authenticated receipt writes.
Server-side identity comes from explicitly configured principal IDs or DB-resolved
consumer IDs in separate namespaces, never from the body actor or a bearer-derived
identity. Existing authorization is checked again inside the writer transaction.

New writes bind the exact normalized operation and current incident, project,
role and principal. The event, nullable server-owned v1 marker, durable receipt
and audit are committed together. Exact bound retries return the saved result;
fresh operations still follow the plan gate. A bound key cannot be consumed by
a legacy writer even when the flag is off. Old rows remain unbound and their
ordinary same-bundle behavior is unchanged; there is no historical backfill.

Missing, inconsistent or orphaned bound receipts are held rather than replayed.
A missing old-store schema does not impede ordinary legacy operations; enabling
new authenticated writes requires the versioned table and exact marker schema.
An incompatible existing schema is not the same as a missing legacy schema:
ordinary startup and unrelated reads remain available, but keyed writes fail
closed when their unbound status cannot be established from the marker and
receipt key shape. In particular, a wrong marker type or untrustworthy receipt
key column cannot safely authorize keyed intake. This is intentionally a
degraded write-admission state, not evidence that the store's writers are ready.
Do not rewrite or discard such a schema to restore writes automatically.
Maintenance/HA verification must distinguish read availability from successful
write admission before feature activation.

For SQLite generic event intake, a committed legacy duplicate is read in one
snapshot without taking the writer reservation. Fresh keys recheck the guard
and row under a new writer reservation before insertion. Existing retries may
use a caller-owned SQLite snapshot without ending its transaction; fresh keys
in an externally owned transaction fail before admission. Mesh retains its
existing writer-transaction behavior.
The synthetic suite covers disposable SQLite, in-memory HTTP and a mocked
MeshConnection wire oracle, including injected transaction rollback.

Deployment remains a separate gate: full native artifact verification, an
isolated replicated HA migration/reopen/rollback exercise, and confirmation
that all writers support the marker and bound-key refusal before any activation.
Do not enable on mixed old writers or roll back to an old writer against bound
records. No retention policy may delete bound key evidence independently of
its event/marker; that policy must be reviewed before activation. No live
schema, configuration, permissions, production data or notifications were
changed during this source-only work.
