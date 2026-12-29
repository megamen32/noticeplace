# Outage watch

Copy `config.json` outside the checkout. Run from the repository root with Python 3.10+ as an ordinary service user:

```sh
PYTHONPATH=python python3 examples/outage_watch/watch.py /path/to/config.json
```

Use a separate persistent writable state directory per process, private token files and the same project, group, target names and source principal on both hosts. Give the producer emergency scope and the separate verifier credential `incident_role=verifier` with `verification_sources` containing the group and `verification_consumer_ids` containing `<project>+<group>`: without the second list the incident opened by the producer credential is never offered for a check and stays open. Set the service memory limit to `MemoryMax=30M`. For Kubernetes mount a rotating service account token and CA; bind a ClusterRole with only `apiGroups: [""]`, `resources: [nodes]`, `verbs: [get]`, `resourceNames: [worker-a, worker-b]`. No kubectl or root access is needed.

Every 30 seconds the watcher checks exact HTTP status (default 200), exact 302 Location for redirect targets, and node Ready conditions. It also pulls authenticated source checks from Notice Place. Three misses trigger an alert. Verification probes again; the centre decides when sustained health closes the incident. The two copies share one incident identity. Direct Telegram fallback is once per copy per outage; independent bots cannot deduplicate while the centre is unreachable.

The authenticated pull tests reachability; a write-only failure is detectable when a real event is submitted. Ambiguous sends are fenced on disk. A matching source request confirms an open episode. Telegram has no send-by-key lookup: check delivery before clearing any pending fallback. No automatic test traffic goes to a human.

Run the isolated replay from the repository root: `PYTHONPATH=python:. python3 -m pytest -qs examples/outage_watch`.
