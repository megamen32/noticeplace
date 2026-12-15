# Offline legacy queue hold

`noticeplace-legacy-queue-hold --source /absolute/snapshot.sqlite --output /absolute/new.sqlite`
creates a private SQLite copy and holds every queued, claimed, sending, uncertain,
or reconciliation-pending delivery. The source is opened read-only and never
modified. The output must not exist. The table `legacy_delivery_holds` records
the original status; all other delivery data remains intact. Existing unknown
statuses cause an error. A failed run may leave an incomplete output: never use it.

The conservative hold includes new, unsent queued items because legacy state
does not reliably distinguish them from admitted sends. Nothing in this tool
releases, retries, deletes or generically reconciles a held item. Fresh events
can be delivered separately. The queue preflight reports the hold status as
unknown and therefore blocks rather than claiming a clear queue.

This is **offline preparation only**, not a migration, activation, rollback,
or primary-fencing mechanism. Do not point a running service at the copy or
replace an authoritative database based on this output. A consistent snapshot
alone cannot capture later writes or prevent a remote worker from sending.
Live cutover additionally needs verified authoritative-store identity, durable
exclusion of all writers through rollback, and channel-specific receipt
reconciliation. Restoring an original legacy database can restore replayable
entries; do not do so while delivery workers can run.
