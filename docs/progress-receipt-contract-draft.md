# Draft: exact progress receipt after plan replacement

This is a private source-only regression fixture, not a fix. It exercises the
HTTP handler in memory against a disposable SQLite database without sockets,
external notifications, real records or production configuration.

`tests/test_progress_receipt_contract_fixture.py` uses a synthetic configured
principal. The first progress request returns 200. After another plan bundle
is attached and the existing database is reopened with `bootstrap_store=False`
and `require_existing_store=True`, the exact request returns 400 (`unknown
health plan`). Event, audit and delivery counts remain unchanged at this point.
The current fixture intentionally fails at the expected 200 assertion.

A candidate fix must bind only newly admitted progress requests to the existing
server-managed principal namespace/identity, project, incident, role and a
canonical normalized request commitment. Event, receipt and audit must be
recorded atomically. Readback of an exact bound receipt requires the existing
incident authorization; it must not grant historical access, infer identity
from legacy rows or bypass admission for a fresh operation. Acceptance requires
exact repeat after reopen, rejection of mismatched or unbound requests, and no
additional event, audit or delivery on repeat.

The compatibility gate remains open: prove schema installation and detection
of an unsupported existing-store schema (`bootstrap_store=False`), atomic
rollback/readback after reopen, and equivalent migration and receipt behavior
in the replicated HA store. An isolated SQLite fixture does not establish
replicated-store compatibility or readiness for deployment. No production
migration, authorization configuration or runtime change is part of this draft.
