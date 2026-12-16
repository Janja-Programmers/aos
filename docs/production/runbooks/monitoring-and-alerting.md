# Monitoring and alerting runbook

## Components

Prometheus and Alertmanager run privately by default through the repository systemd units. Prometheus loads the AOS rule file and explicitly routes alerts to Alertmanager. Companion, Frappe, backup, Redis, database, MinIO, and worker targets remain loopback/private unless an operator places them behind authenticated infrastructure.

Validate installed configuration:

```bash
promtool check config /etc/prometheus/prometheus.yml
promtool check rules /etc/prometheus/rules/aos-alerts.yml
amtool check-config /etc/alertmanager/alertmanager.yml
curl --fail http://127.0.0.1:9090/-/ready
curl --fail http://127.0.0.1:9093/-/ready
curl --silent http://127.0.0.1:9090/api/v1/alertmanagers
```

## Durable lifecycle signals

Review these low-cardinality signal families by `service_type`, `state`, or `outcome` only:

- work queued, started, completed, retryable error, retry exhaustion, terminal failure;
- durable result persisted and TTL repaired;
- callback queued, retried, completed, dead-lettered, and oldest pending age;
- callback accepted during publisher lease;
- dispatch uncertainty and reconciliation attempts/exhaustion;
- companion generation advancement;
- automatic callback-complete repair;
- manual-review transitions;
- notification uncertainty and operator resolution;
- analytics global dedupe hits;
- heartbeat staleness;
- stale callback/heartbeat index cleanup.

Never add job IDs, users, emails, URLs, callback tokens, document names, exception strings, provider IDs, or request payloads as metric labels.

## Key alerts

The rule set includes alerts for:

- metrics backend unavailable or readiness metric absent;
- required scrape target down or lifecycle metrics absent;
- API error rate/latency;
- queue backlog and stale jobs;
- callback pending too long or callback dead letter;
- callback retry scheduler stalled;
- repeated callback redispatch/reconciliation failure;
- terminal work failure/outbox mismatch;
- callback complete while Frappe remains nonterminal;
- work retry exhaustion;
- companion generation permanently ahead/manual review required;
- unresolved notification provider uncertainty;
- analytics duplicate-event attempts;
- stale worker heartbeat;
- durable lifecycle index cleanup anomalies;
- backup overdue, verification/encryption/offsite failure, and stale restore rehearsal;
- production configuration failure.

## Triage order

1. Confirm Prometheus and Alertmanager readiness and target `up` status.
2. Confirm the metrics Redis/backend is healthy.
3. Inspect Frappe outbox monitoring summary.
4. Query the signed companion status endpoint for bounded state.
5. Determine whether the problem is work execution, callback transport, generation reconciliation, durable-result loss, or provider uncertainty.
6. Repair infrastructure before replay.
7. Use callback replay for an existing terminal result; use work replay only after explicit review.

## Manual review

`Manual Review` means automatic reconciliation exhausted without enough evidence to declare external work failed. It is nonclaimable, alerts operators, and can still be resolved by an authoritative matching signed callback.

Before operator work replay, verify:

- no work/callback job is active;
- provider uncertainty is resolved;
- durable terminal result/history is understood;
- the exact outbox and stable idempotency key are supplied;
- rerunning the side effect is acceptable.

## Synthetic alert delivery

In staging:

```bash
amtool --alertmanager.url=http://127.0.0.1:9093 alert add \
  AOSSyntheticValidation severity=info environment=staging \
  summary='AOS synthetic routing validation'
```

Confirm delivery and resolution through the configured staging receiver. Never test production paging with unreviewed receiver credentials.

## Video Processing incident signals (Batch E)

The protected Frappe `/api/method/aos.api.metrics.background_jobs` scrape now
includes `aos_video_*` database and scheduler gauges. The private video API
`/metrics` scrape includes `aos_video_queue_*` and
`aos_video_companion_metrics_ready`. No separate exporter or public endpoint is
required. Use the existing metrics credential and private scrape network; Frappe
uses the dedicated metrics header while companion services use bearer authorization.

| Signal | Initial alert threshold |
| --- | --- |
| Dispatch backlog age | warning above 120 s; critical above 300 s, sustained 2 min |
| Work queue head age | warning above 300 s; critical above 900 s, sustained 2 min |
| Callback queue head age | critical above 300 s, sustained 2 min |
| Registered idle/busy consumers per queue | critical at zero, sustained 2 min |
| Reconciliation heartbeat absent or age above 180 s | critical, sustained 3 min |
| Latest reconciliation run reports errors | warning, sustained 3 min |
| Compatibility-blocked dispatch | critical, sustained 2 min |
| Active dead letter, active manual review, orphan publication, missing outbox | critical, sustained 3 min |
| Published outbox past callback deadline | critical, sustained 3 min |
| Video monitoring snapshot unavailable or absent on a healthy scrape | critical, sustained 3 min |

Queue-head age measures the first queued RQ entry, not active encoding time or
the exact oldest job in a reordered queue. Worker counts use RQ registry state
and registration TTL: a crashed process may remain visible until expiry; this
is not a direct process liveness proof. Verify both intended replicas per queue
with `scripts/deploy/verify-video-companion.sh 2 2` in the staging topology;
zero-consumer alerting is a minimum safety baseline, not a replica-count SLA.
Frappe ages use the application datetime convention; heartbeat uses epoch time.
Synchronize host clocks. Scrape failures expose explicit readiness zero and omit
untrustworthy gauges. A watchdog heartbeat records the most recent completed
run, not a guarantee that every recovery succeeded; inspect its error gauge.
The database collectors use indexed state filters but aggregate all matching
rows; measure scrape cost at staging volume and tune the interval if needed.
Historical resolved dead letters remain visible in the existing generic alerts;
the new active-job alert only counts linked active jobs and missing current work.
Existing durable callback age and heartbeat alerts remain in place.
A watchdog age above 180 seconds is not itself a firing alert: the condition must
remain true continuously for three minutes. A four-minute scheduler cadence can
therefore be compatible with this rule, provided successful heartbeats reset the
condition. Verify the effective scheduler tick and consecutive observed executions
before changing either the scheduler configuration or alert thresholds. A synthetic
four-minute cadence is covered by `video-alerts.test.yml`.

### Deploy and accept

Deploy the cumulative backend and rebuild/recreate video API, video workers and
callback workers together because the companion fingerprint changes. Migrate
and restart Frappe so the scheduled watchdog runs. Preserve Redis and object
storage. Install the reviewed `infra/monitoring/prometheus/alerts.yml` in the
configured rules location after validating `promtool check rules`; run
`promtool test rules infra/monitoring/prometheus/video-alerts.test.yml` in CI.
Update the actual private scrape targets for each host; the example loopback
addresses are not a multi-host production topology. Configure the existing
Alertmanager receivers with approved destinations (the checked-in receiver URLs
are placeholders), validate and reload the approved configs, and verify both
firing and resolved notifications using the synthetic alert delivery procedure.
Do not consider an alert rule file alone evidence of delivered alerts.

### Staging-only failure injection acceptance

Use isolated synthetic Shorts and a maintenance window. Record exact job/outbox
identities and baseline queue counts before each scenario; don't operate on
customer data. Never flush Redis or delete durable results. Restore the tested
service before proceeding to the next scenario. For queue tests, the dedicated
CI Redis database is used, not staging/production Redis.

1. Stop the two **idle** video work replicas after draining their work; leave
   the API and callback replicas running. Submit a synthetic Short and observe
   queued age and zero-worker detection after registration expiry. Restore the
   work replicas. Require one successful publication and matching Ready job and
   Completed outbox, with no extra active generation.
2. Drain and stop the callback replicas, submit a synthetic Short and confirm
   that completed work has durable callback-pending evidence. Restore callbacks.
   Require callback completion without re-encoding. Inspect queue and callback
   age alerts. Never replay a completed work job to fix a callback.
3. In an isolated staging release rehearsal, present an incompatible companion
   to the signed gate. Require compatibility-blocked evidence, preserved attempt
   budget and no downstream submission. Restore the matching release and require
   successful normal dispatch.
4. On a disposable environment only, interrupt Redis connectivity and confirm
   metrics readiness becomes zero, not a fake zero backlog. Restore Redis and
   require consistent durable job and callback evidence before any replay.
5. Rehearse a killed busy worker in a disposable environment with synthetic work.
   Observe RQ registration expiry and authoritative signed status, then verify
   bounded recovery or explicit Manual Review; do not assume process death proves
   downstream work absent. Confirm no duplicate publication or callback side effect.
6. Test scheduler interruption with no in-flight recovery transaction. Require
   the watchdog stale/missing alert; restart the scheduler and require a fresh
   heartbeat and resolved notification.

The automated tests cover monitored database state, unavailable observations,
worker registry disappearance, and synthetic alert evaluation. Live process
termination, network outage, actual alert routing and load/capacity testing are
separate operational acceptance steps, not claims of completed tests.

### Backup evidence in HTTP metrics

The general and backup-readiness metrics endpoints read a small site-local
snapshot; neither invokes full backup verification. The full validator remains
unchanged. Run the following from the intended bench as its service account,
**outside the HTTP request path**, after the existing verification workflow:

```bash
bench --site YOUR_SITE execute aos.utils.backup_metrics_snapshot.refresh_backup_metrics_snapshot
```

Commission a separately bounded, nonoverlapping refresh job on the intended
host/site; this source change does not install a timer or authorize production
changes. Choose the interval around existing verification and backup cadence;
refresh following backup/offsite/rehearsal evidence changes. The snapshot is
private, site-local, atomically replaced, and contains only status flags, ages
and deadlines. Maximum snapshot age is 26 hours; underlying backup/offsite/
restore evidence deadlines still expire independently. Missing, stale, invalid
or unavailable snapshots are unhealthy, with unknown ages exported as `NaN`.
`aos_backup_snapshot_ready` indicates a readable fresh snapshot, not successful
backup verification; check `aos_backup_readiness` and existing status gauges.
A failed refresh must alert operators; interruption may leave previous evidence
valid until its deadline. The snapshot records historical verification, not
continuous integrity or the current identity of a changed artifact.

Proxied and production Frappe scrapes require a configured `AOS_METRICS_TOKEN`
provided in the `X-AOS-Metrics-Token` request header. Do not send it as
`Authorization: Bearer`: Frappe processes that header as OAuth before dispatch.
The metrics header grants no Frappe user identity and is checked only by the
metrics endpoints. A configured token never falls back to loopback identity.
The three Frappe Prometheus jobs use `http_headers` with a credential file;
companion services retain their existing bearer authentication. Only a direct local
nonproduction request without forwarding metadata can use explicitly enabled
`AOS_METRICS_ALLOW_LOOPBACK=true` when no token exists. The default is disabled.
Do not enable this fallback behind a proxy that strips all forwarding metadata.
Commission the metrics credential privately before activating this release wherever
scrapes traverse a reverse proxy. Use HTTPS and prevent the metrics header from
being recorded by proxy/application access logs or diagnostic traces. Never
expose token values in command output or process arguments. Verify all three
Frappe endpoints through the deployed proxy, including rejection of missing,
incorrect, and forwarded-identity-only credentials.
