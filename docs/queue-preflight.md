# Queue preflight for offline maintenance

Run `bin/noticeplace-queue-preflight --database /absolute/path/to/store.sqlite`
only against an explicitly authorized local SQLite store or isolated fixture.
It opens SQLite in read-only, query-only mode and prints aggregate status
counts; it never prints messages or credentials. A missing database, an
unreadable database, a mesh URL or a missing delivery schema exits nonzero.

The path hash identifies the resolved path, not the contents or authoritative
store. `primary_status` is always `unknown`. `decision: clear` means only that
the observed queue contains no queued, claimed, sending, uncertain, pending
reconciliation or unknown-status deliveries. It does not prove that workers
are stopped, another writer is fenced, the snapshot is stable, or a cutover is
safe. Any such row blocks the queue-only decision; in particular, legacy
queued and claimed records may be indistinguishable from an attempted delivery.
An unrecognized or null status is counted in `legacy_unknown_deliveries`.

The caller must separately establish the correct store and exclusive writer
shutdown using the existing authorized control path. Never switch to another
database or replay an uncertain delivery based on this report.
