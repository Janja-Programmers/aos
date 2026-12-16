# Transactional outbox and durable companion workers

## Architecture

One Frappe transaction writes the domain mutation, durable service-job document, and `AOS Transactional Outbox` row. Shared helpers do not commit. The persisted outbox and scheduled publisher are the recovery source of truth; after-commit enqueue is only a latency optimization.

Durable service types:

- `video_processing`
- `moderation`
- `search_indexing`
- `notification_delivery`
- `analytics_ingestion`

Identities are intentionally separate:

- **Outbox ID:** stable outbox idempotency key.
- **Work ID:** stable durable-job/RQ work identity.
- **Active generation/token:** current authoritative callback correlation.
- **Proposed generation/token:** reserved correlation awaiting companion confirmation.
- **Callback job ID:** deterministic `<stable-work-id>_callback_g<generation>`.

## Work and callback jobs

```text
signed dispatch
  -> deterministic work RQ job
  -> external work
  -> bounded terminal result persisted in Redis
  -> work job completes
  -> deterministic callback RQ job
  -> callback retries independently
  -> Frappe commits domain/job/outbox atomically
```

Callback failure never reruns completed work. The Redis result is persisted before callback scheduling and contains only bounded correlation, terminal result, attempt, heartbeat, callback, and audit evidence.

Production Redis uses AOF, a persistent volume, and `noeviction`. Default durable-result retention is seven days. RQ result TTL and durable-result TTL are configured separately; lifecycle writes never shorten an existing durable TTL.

## Work failure policy

Companion workers classify errors as:

- `retryable_work_error`
- `terminal_work_error`
- `provider_outcome_uncertain`

Retryable errors re-raise while RQ retries remain. No terminal callback is created until work succeeds, fails definitively, or exhausts retries.

A definitive/exhausted failure persists `work_failed`, then schedules a separate failure callback. Once Frappe accepts that callback, the outbox becomes `Completed With Failure`; it is not automatically redispatched.

### Work replay versus callback replay

Callback replay resends an existing terminal result and never reruns work.

Work replay is a separate operator action requiring effective Report permission on `AOS Transactional Outbox` plus exact identity confirmation:

```bash
bench --site <site> execute aos.tasks.outbox.authorize_terminal_work_replay \
  --kwargs '{
    "outbox_name":"<outbox>",
    "expected_idempotency_key":"<stable-key>",
    "additional_attempts":2
  }'
```

The companion refuses work replay while the old work or callback job is active. It archives the terminal result, removes completed old jobs, resets the same stable work identity, and keeps historical evidence.

## Publisher leases and callback eligibility

Lifecycle status and publisher ownership are independent. The publisher uses:

- `claimed_by`
- `claim_token`
- `claimed_at`
- `lease_expires_at`

It does not change the lifecycle status merely to own the row.

Expired publisher leases are recovered in bounded deterministic batches. Recovery selects eligible rows through the existing `(status, lease_expires_at)` index with `FOR UPDATE SKIP LOCKED`, then resets only the rows owned by that recovery transaction. Rows still locked by active workers are skipped and retried by a later recurring publisher run rather than blocking or deadlocking a broad table update. The scheduled publisher also retries a MariaDB `1213` deadlock up to three times after an explicit rollback; persistent deadlocks still fail visibly after the bounded retry.

A matching callback remains eligible during a publisher lease, status reconciliation, or recovery HTTP request. Callback validation accepts authoritative active/proposed correlation in:

- `Queued`
- `Published`
- `Failed`
- `Dispatch Uncertain`
- `Reconciliation Pending`
- callback-resolvable `Manual Review`

Only explicit old-generation, token-mismatch, superseded, or incompatible-terminal evidence permanently stops callback delivery. Temporary serialization/server conflicts remain retryable.

## Dispatch uncertainty

A timeout or reset may happen after the companion accepted the work. Frappe therefore does not mark business work failed. It preserves correlation and enters `Dispatch Uncertain`.

The signed private status endpoint:

```text
POST /internal/jobs/status
```

returns bounded evidence only:

- `queued`
- `started`
- `callback_pending`
- `callback_complete`
- `failed`
- `absent`
- `unknown`

Reconciliation behavior:

- queued/started: preserve the authoritative generation and extend observation;
- callback pending: resume callback delivery without rerunning work;
- callback complete: verify/repair Frappe state;
- absent: enqueue one clean proposed generation using the same durable job;
- newer companion generation: persist the generation floor and converge;
- unknown/unreachable: exponential backoff;
- exhausted uncertainty/reconciliation: `Manual Review` with alerts.

`Manual Review` is nonclaimable but remains callback-resolvable. A valid late signed callback can still complete it atomically.

### Exhausted dispatch budget

The scheduled publisher also reconciles due `Reconciliation Pending` rows whose
`attempt_count >= max_attempts`. These rows are not eligible for work redispatch.
A signed companion status observation advances the independent, bounded
reconciliation budget; verified callback-complete evidence may repair the
outbox. Otherwise unresolved rows ultimately enter callback-resolvable
`Manual Review`, retaining their existing generation/token so a valid late
callback can still complete atomically. An `absent` companion status is not
proof that earlier work never ran. Operators must resolve the linked durable
job separately using its authoritative lifecycle.

## Generation convergence

Frappe stores `companion_authoritative_generation` and never proposes below that floor. Reconciliation has its own attempt count, maximum, next time, and last outcome. It cannot repeatedly propose the same stale generation forever.

`duplicate_active` preserves the running generation/token. Proposed correlation is promoted only when the companion confirms that exact generation. A recovery observation does not consume a work attempt.

## Callback-complete repair

If the companion reports callback completion while the outbox is nonterminal, Frappe locks and compares:

- domain status;
- durable service-job status;
- active/completed generation;
- terminal result type/digest;
- callback timestamps.

Consistent local terminal evidence repairs the outbox to `Completed` or `Completed With Failure`. Insufficient or conflicting evidence follows bounded reconciliation and manual review.

## Callback atomicity

Signed callback payload/timestamp validation occurs before one savepoint-bounded transaction. The transaction locks and updates:

- domain object;
- service-job document;
- outbox;
- callback audit fields;
- terminal timestamps.

Exact duplicates are idempotent. Old generations, wrong tokens, superseded replays, and conflicting terminal results mutate nothing. Save failures roll back SQL changes and Frappe transaction callback-manager state.

## Notification uncertainty

Provider timeouts are not blindly resent. Use the signed private endpoint:

```text
POST /internal/jobs/uncertainty/resolve
```

with one decision:

- `confirmed_accepted`
- `confirmed_failed`
- `approved_resend`
- `permanently_unresolved`

Approved resends are bounded and blocked while prior work is active. Provider/operator references are stored only as digests. Unresolved cases alert and can remain in manual review.

## Analytics deduplication

Analytics applies a Redis Lua claim-and-increment operation atomically.

- Explicit `event_id`: globally deduplicated by event type/namespace and event ID, across work jobs and batch positions.
- Missing event ID: retry-stable identity from stable work ID, immutable position, and canonical original payload.

Generated timestamps, retries, callback generations, and RQ execution IDs are excluded from identity. The guarantee is effectively once within the configured dedupe TTL and Redis persistence boundary.

## Fresh-site schema

AOS targets fresh-site installation. `aos.patches.v1_0.add_outbox_indexes` is the only outbox patch retained: it installs current schema indexes after DocType synchronization. Historical outbox backfill and lifecycle-reconciliation patches are intentionally absent; current producers write the canonical outbox lifecycle directly.

## Diagnostics

```bash
bench --site <site> execute aos.tasks.outbox.publish_transactional_outbox \
  --kwargs '{"limit":100}'
bench --site <site> execute aos.services.transactional_outbox.outbox_monitoring_summary
# Send the Frappe metrics credential via stdin, not command-line arguments.
printf 'X-AOS-Metrics-Token: %s\n' "$AOS_METRICS_TOKEN" | \
  curl --header @- 'https://<private-api>/api/method/aos.api.metrics.background_jobs'
curl -H "Authorization: Bearer $AOS_METRICS_TOKEN" \
  http://127.0.0.1:<service-port>/metrics
```

Investigate retries, callback age, manual review, dead letters, uncertainty, reconciliation, heartbeats, Redis persistence, and durable-result existence before replaying work.

## Exactly-once boundary

Callback retries do not rerun work after durable result persistence. Analytics is effectively once within its dedupe retention. Notification uncertainty avoids automatic duplicate sends.

Strict third-party exactly-once cannot be guaranteed across a crash after provider acceptance but before local durable result persistence unless that provider supplies idempotency or authoritative status reconciliation.

## RQ scheduler requirement for companion workers

All companion workers use delayed `Retry(interval=[...])` schedules for work or callback delivery. Their Docker commands must include `rq worker --with-scheduler`. This applies to video processing, moderation, search ranking, notification delivery and analytics ingestion. Rebuild and force-recreate a worker after changing its command; restarting an existing container does not change the configured command.

## Video Processing stranded dead letters

The one-minute `aos.tasks.shorts.reconcile_abandoned_video_processing` task scans bounded batches of exhausted Video Processing outbox rows with active jobs. It uses the existing authenticated companion status lookup, source preflight and locking state recheck. An eligible historical rejection receives one additional dispatch under the original stable identity. A second exhausted rejection with absent companion evidence, a definitively missing source, or superseded work converges to a terminal job without fabricating a callback. Download failures do not modify a published Short. The original dead-letter record remains for audit; `last_reconciliation_outcome=video_dispatch_terminalized` distinguishes a reconciled terminal record from a stranded active job, and both operator replay functions refuse that terminalized record. Use the Short retry API or a subsequent download request instead.

Ambiguous acceptance, existing work or callback evidence stays callback-resolvable via Manual Review; transient status/storage lookup failures back off with the existing reconciliation attempt budget. Do not use the absence of queue entries as replay authorization. A manual-review Short may remain Processing because downstream work is uncertain; inspect the operator reason and owner processing error, and resolve using authoritative companion evidence. Never clear Redis, mutate generation/token fields directly, or replay work while its outcome is unknown.

For acceptance, inspect the task's returned counts (`requeued`, `failed`, `cancelled`, `manual_review`, `deferred`, `skipped`, `errors`) and correlate Short/job/outbox records. Staging must demonstrate one actual prior rejected publication and one actual prior rejected download completing, or a visible safe terminal failure when their inputs are missing. Historical audit dead letters need not fall to zero. Monitor active-job/dead-letter mismatches separately from historical terminal audit rows. The task owns its isolated per-record commits; do not invoke it inside a request transaction.

## Video Processing release compatibility gate (Batch B)

A healthy `/ready` is not release compatibility. The private signed
`POST /internal/compatibility` challenge checks the expected contract version,
exact companion application source/asset SHA-256 fingerprint, configured
callback URL policy, callback secret possession, Redis and required tools. The
response binds the nonce and identity to the callback HMAC secret. No job is
created. Frappe fails closed for a missing endpoint, mismatch, invalid proof or
unreachable dependency. The real queued dispatch entrypoint defers only its
owned video claim for 60 seconds without consuming a dispatch attempt or
changing callback correlation. Other services and existing callback recovery
continue. Monitor `VIDEO_COMPATIBILITY_*` outbox errors and queue age. The
private service must not be exposed publicly. Do not weaken signature or schema
validation, and do not use this probe as proof that object storage, encoders or
callback network delivery are operational.

For staging Compose installations, after draining active jobs and building and
recreating **all** video API, video work and callback replicas from the same
release, run from the intended Compose project directory:

```bash
bash scripts/deploy/verify-video-companion.sh 2 2
# From the corresponding updated Frappe bench:
bench --site <site> execute aos.services.video_compatibility.assert_video_compatibility
```

Use the actual intended replica counts; the script checks every running replica,
source/asset identity, health and required tools/assets. The immutable promoted
release workflow additionally runs the signed compatibility check before its
post-deployment outbox smoke step. On separate hosts run replica verification
on the video host with the correct release/Compose configuration. Do not mix
old and new workers on a shared video queue. Drain work and callback queues and
coordinate the release across hosts. Finally perform a real staging synthetic
Short publication and branded download, verify the signed callback, registered
Media and terminal outbox/job states; the challenge alone is not that acceptance.
If the gate fails, leave jobs deferred, inspect release alignment and secrets
locally, and restore compatible images and Frappe workers before resuming.

### Batch G: composition rollout with previously accepted jobs

Use the merged approved release on both the Frappe checkout and the Compose
checkout. First record active reuse job states through the authenticated status
endpoint, worker and FFmpeg process identities, current registry counts and
available resources. Quiesce new submissions and other video dispatch traffic.
Build candidate images without replacing running containers. Run the synthetic
smoke with the exact new worker image, without network or production volumes:

```sh
docker run --rm --network none --cpus 2 --memory 1g \
  -e PYTHONPATH=/app \
  --mount "type=bind,src=$PWD/scripts/deploy/verify-video-composition.py,dst=/tmp/verify-video-composition.py,readonly" \
  --entrypoint python aos-video-worker /tmp/verify-video-composition.py
```

Require `VIDEO_COMPOSITION_SMOKE=PASS`. Use the actual Compose-built image tag
if the project name differs. Perform the smoke only with sufficient headroom.
For an occupied queue, the RQ suspension command on the **dedicated video Redis
database** can prevent new work and callback executions; it does not stop work
already running. Confirm the database is dedicated and suspension is supported
by the installed RQ version. Keep the maintenance window bounded and explicitly
resume on success or rollback. Do not use Redis suspension on a shared Redis
database or perform it without a rollback plan. Before signaling a pathological
pre-upgrade FFmpeg process, confirm the exact current process/worker/job mapping and
that it is still at the composition-only stage, and obtain specific operator
approval. Interrupting the FFmpeg child (not the RQ work horse) allows the
existing failure/retry boundary to record the result; scheduled retries retain
the durable dispatch identity. If no retry remains, reconcile the terminal
callback before using the supported owner retry endpoint. Never reset a live
outbox, delete a Redis lock or directly rerun an accepted job.

Before replacing any container require zero started work/callback executions,
no live encoding child and no ambiguous accepted work. Queued/scheduled work
may be retained during an explicitly suspended, same-wire-contract rollout;
otherwise drain both queues. Preserve all Redis/MinIO volumes. Recreate all
five video replicas from the candidate release, verify their source alignment,
restart Frappe against the same release and require the signed compatibility
handshake before resuming intake. Validate callbacks and the old/new reuse
jobs; prove the new output duration, portrait dimensions and complete playback.
If any precondition fails, HOLD; do not force-recreate active workers.
