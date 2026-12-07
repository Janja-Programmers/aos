# Notifications API

## Overview
Notifications owns the private AOS notification inbox, unread/read lifecycle, device-token registry, durable delivery orchestration, provider retry/callback state, retention, and foreground realtime synchronization.

## Responsibilities
Notifications creates canonical notification records through one service boundary, maintains dedupe/idempotency state, owns unread mutations/deletion, registers/deactivates push devices, queues delivery work, processes provider results, and emits authorized realtime updates.

## Boundaries
Authentication supplies the recipient identity/device ownership context. Verification, Social, Sellers, Ads and other producer domains call the Notification service; they do not insert notification rows or implement provider delivery independently.

## Architecture
```text
Producer/API -> NotificationService -> AOS Notification + Transactional Outbox -> delivery worker -> AOS Notification Delivery Job -> push provider
Client -> versioned Notifications API -> inbox/read/delete/token services -> MariaDB/Redis/realtime
```

## Data Model
- `AOS Notification`: canonical private inbox record with recipient/category/type/read/deletion/dedupe state.
- `AOS Push Token`: per-device transport registration and lifecycle.
- `AOS Notification Delivery Job`: durable asynchronous delivery attempt/state.
- `AOS Transactional Outbox`: durable cross-transaction handoff for provider/realtime work; hash-named with no series field.

## Fields
| Model | Field | Required / constraint | Purpose |
|---|---|---|---|
| AOS Notification | recipient/type/category | indexed | Inbox ownership and filtering. |
| AOS Notification | `dedupe_key` | uniqueness where supplied | Producer idempotency boundary. |
| AOS Notification | read/deleted timestamps | lifecycle state | Unread counts and user mutations. |
| AOS Push Token | user/device/transport/token | scoped unique lifecycle | Device ownership and routing. |
| Delivery Job / Outbox | aggregate/status/attempt timing | durable indexed state | Retry-safe asynchronous provider work. |

## Ad rejection notifications

`ad_rejected` notifications carry the opaque public `ad_id` plus the bounded rejection `reason` when one exists. The notification body includes the reason for immediate user feedback; clients must route the owner to seller-owned listing management rather than the public Active-only Ad detail surface.

## API
The versioned Notifications API lists/paginates the private inbox, marks one/all read, deletes/clears supported records, and manages push-token registration lifecycle. Inputs are authenticated, bounded and strict; provider callbacks use their separate signed internal boundary.

<!-- BEGIN CODE-DERIVED ENDPOINTS -->
## Endpoint inventory (code-derived)

This table is generated from the current `@frappe.whitelist` declarations. Business semantics are documented below; do not hand-edit this inventory.

| Endpoint | HTTP | Decorator access | Audience |
|---|---|---|---|
| `clear_notifications` | POST | Session required | Client |
| `deactivate_push_token` | POST | Session required | Client |
| `delete_notification` | POST | Session required | Client |
| `get_push_config` | GET | Session required | Client |
| `handle_delivery_callback` | POST | Guest allowed | Signed callback |
| `list_notifications` | GET | Session required | Client |
| `mark_all_notifications_read` | POST | Session required | Client |
| `mark_notification_read` | POST | Session required | Client |
| `register_push_token` | POST | Session required | Client |

`Any*` means the whitelist decorator does not restrict HTTP methods; the implementation contract below remains authoritative for intended client use.
<!-- END CODE-DERIVED ENDPOINTS -->

## Cross-feature Dependencies
Authentication is authoritative for user/session/device ownership. Verification, Social, Sellers and Ads publish through `NotificationService`. Notification serialization may link to current domain resources, but producer domains retain ownership of those resources.

## Transaction / Concurrency Model
Notification + outbox creation is atomic; dedupe keys/unique constraints are the race-safe guard rather than check-then-insert alone. Delivery runs asynchronously with durable jobs, bounded retries and explicit worker commit boundaries. Read/delete mutations are recipient-scoped and idempotent where appropriate.

## Caching
Unread/realtime state uses shared infrastructure and durable database truth. Device/provider correctness never depends on a Python process global or sticky session.

## Performance / Scalability
Inbox queries use recipient/state/order indexes and bounded pagination. Delivery is decoupled from request writes through durable jobs/outbox. Provider work can scale horizontally; DB/outbox throughput, queue lag and Redis/realtime capacity remain load-test concerns.

## Testing
Tests under `aos/api/notifications/tests` and shared suites cover inbox/read/delete behavior, categories, token ownership/rotation/deactivation, dedupe, transactional outbox, callbacks, retries, retention and concurrency. Teardown removes delivery/outbox rows before parent notifications/users to prevent cross-suite pollution.

## Detailed Reference

Notifications is the canonical AOS domain for the private inbox, realtime notification-center synchronization, push-device lifecycle, durable asynchronous provider delivery, retries, signed callbacks, retention and delivery observability. Notification Delivery is an internal Notifications subdomain, not a separate product feature.

This file is the single canonical Notifications feature document. Feature-specific producers such as Chat and Live may document their own business events, but the integration boundary and delivery behavior are defined here only.



### Overview

Notifications is the single canonical AOS domain for the private notification inbox, read state, recipient routing, device registrations, durable push orchestration, provider callbacks, delivery retries, deduplication and delivery observability. Delivery is an internal Notifications subdomain rather than a separate client-facing feature.

Originating domains remain authoritative for business state. Notifications must never decide whether a follow exists, an Ad is approved, a verification succeeded, or Media processing succeeded. The producer commits its authoritative mutation first. Notifications owns only the notification intent, persistence, transport and delivery state.

No public arbitrary-notification endpoint exists. Internal producers use `aos.services.notifications.service.NotificationService` and provider-specific code stays behind `aos.services.notifications.delivery` and the private delivery companion.

### Data model

#### `AOS Notification`

The user-facing inbox record.

- `user`: internal authenticated `User` ownership key. This value never appears in the public projection; public identities are canonical `ACC-*` Account IDs.
- `type`: canonical notification type registered in `aos.services.notifications.contracts`.
- `title` / `body`: bounded server-generated display copy.
- `actor`: optional internal actor ownership reference. Public serialization resolves this to canonical Account ID/display metadata.
- `payload`: bounded structured JSON validated by the type contract; arbitrary nested blobs are rejected.
- `is_read`: owner-scoped read state.
- `dedupe_key`: optional unique deterministic logical-event identity. Database uniqueness is the concurrency arbiter.

#### `AOS Push Token`

Private provider registration state for an authenticated account/device.

- `user`: internal owner.
- `token`: encrypted-at-rest/site-private provider registration identifier as stored by Frappe; never returned by normal APIs or logged.
- `token_hash`: SHA-256 identity used for uniqueness and safe matching.
- `registration_kind`: required, either `token` (FCM registration token) or `fid` (Firebase Installation ID).
- `device_type`: required `android`, `ios`, or `web`.
- `device_id`: required stable application/device identifier used for ownership transfer safety.
- `is_active`: whether the registration may receive delivery.
- `active_device_key`: hidden concurrency key enforcing one active owner for a modeled device.
- `last_used_at`: recency used when bounding recipient fan-out.

Multiple devices per account are supported. Re-registering the same token or device is idempotent. A device claimed by a different signed-in account disables previous active registrations for that device. Invalid provider registrations are disabled by hashed identity after provider response.

#### `AOS Notification Delivery Job`

Internal durable delivery state. It is not a public product API.

Important fields include recipient, optional inbox notification, `persistent`/`transient` kind, channel, event, bounded copy/options, unique `idempotency_key`, attempt counters, status, dispatch timestamps, safe request/response diagnostics and aggregate success/failure counts. The recipient and inbox-notification values are stored as identifier snapshots rather than live Frappe Links: new and nonterminal jobs validate that the referenced rows still exist, while terminal delivery records may retain those identifier snapshots after account/inbox cleanup. This prevents deletion races from dead-lettering already-suppressible work while preserving creation-time integrity. Raw credentials and unrestricted provider error payloads are not persisted.

Canonical states are:

```text
Queued → Dispatching → Processing → Delivered | Skipped | Failed | Cancelled
```

#### `AOS Transactional Outbox`

Shared platform outbox used by Notifications for commit-safe delivery handoff. It stores the job reference, deterministic idempotency key, dispatch method, lease/claim state, bounded retry state, dispatch generation/token, callback/reconciliation state and terminal result digest. Notifications reuses this platform primitive rather than creating a second queue architecture.

### Notification lifecycle and transaction boundary

```text
originating feature mutation
→ feature transaction reaches authoritative committed state
→ canonical Notifications integration boundary
→ AOS Notification + Delivery Job + Transactional Outbox
→ outbox dispatch after commit
→ private notification companion
→ FCM
→ signed callback
→ terminal delivery state / invalid-token cleanup
```

For producers that create a notification in the same database transaction, the outbox row is durable but cannot be dispatched until the transaction commits. For workflows such as asynchronous Media processing that explicitly commit their terminal business state first, notification creation is performed in a separate Notifications-owned transaction. In both cases a provider outage cannot roll back the originating business mutation.

Foreground `aos_notification_center` realtime events are also registered only after commit. Realtime is a synchronization hint, not the source of truth; clients reconcile against the inbox after reconnect/resume and tolerate duplicates/out-of-order events.

Incoming Calls are the intentional transient exception: `aos_incoming_call` creates push-only delivery work and no inbox row. The authoritative Calls state is rechecked before dispatch. Missed calls remain persistent notifications.

### Canonical integration contract

Trusted backend producers call the canonical Notifications service; they do not insert `AOS Notification` directly and do not call Firebase/provider code.

A persistent intent supplies a stable notification type plus server-owned recipient, optional actor, structured payload, display copy and deterministic deduplication key where the business event has a stable identity. The type registry maps the intent to its canonical event and payload schema. Recipient/actor fields are internal server references only; public payloads resolve identities to canonical Account IDs.

When integrating any feature:

> Audit all meaningful user-visible state changes in the feature. If a notification is required, use the canonical Notifications integration boundary. Do not directly insert notification records or call providers. Emit/request notifications only after the originating business transaction is safely committed. Use stable event types, recipient authorization, idempotency/deduplication, and structured metadata. If no notification is required, document that decision explicitly.

Provider delivery must never be performed inline inside the originating business transaction.

### Idempotency, deduplication and provider retry

These are separate guarantees:

- **Idempotency**: repeating the same operation with the same identity reaches the same durable result. Notification delivery jobs and outbox work use deterministic unique keys.
- **Deduplication**: duplicate logical notification creation is prevented by `AOS Notification.dedupe_key` uniqueness. Producer retries that race converge on the existing notification and ensure its delivery job/outbox exists.
- **Provider retry**: transient provider failures are retried with a bounded retry budget/backoff. Permanent failures such as invalid registrations are terminal and disable the affected registration.

Delivery callbacks carry dispatch generation/token identities and are handled atomically. Duplicate callbacks are safe, stale generations/token mismatches are rejected through the shared callback state machine, and callbacks cannot manufacture arbitrary provider state.

FCM cannot guarantee exactly-once device presentation if a worker crashes after provider acceptance but before durable result recording. Clients must tolerate duplicate pushes and reconcile persistent events using `notification_id`.

### Canonical notification types

The current type registry is `aos.services.notifications.contracts`.

| Category | Types |
| --- | --- |
| `communication` | `message`, `missed_call` |
| `activity` | `follow`, `new_short`, `short_like`, `short_comment`, `short_mention`, `comment_reply`, `short_approved`, `short_processing_failed`, `short_moderation_action`, `short_comment_like`, `short_repost`, `short_duet`, `short_stitch`, `live_started`, `media_processing_failed` |
| `marketplace` | `ad_approved`, `ad_rejected`, `ad_expired`, `review_received`, `review_approved`, `review_rejected` |
| `account` | `verification_approved`, `verification_rejected` |

Each type allow-lists its scalar payload fields. Unknown fields, arbitrary nested dictionaries/lists and oversized payloads are rejected. Title/body are normalized and bounded before persistence and provider delivery.

### Inbox/read state

All owner APIs derive identity from the authenticated session; no endpoint accepts a recipient/account argument. Queries are owner-scoped in SQL and private responses are `no-store`.

Inbox order is deterministic: `(creation DESC, name DESC)`. `before` is an owned notification ID and forms a keyset cursor. Default page size is 20 and maximum is 50.

Unread count is derived from indexed `(user, is_read, creation)` state instead of a separately mutable counter, avoiding counter races. `mark_notification_read` locks the owned row and is idempotent. `mark_all_notifications_read` uses one indexed set-based update, so notifications committed after that statement remain unread naturally.

`delete_notification` and `clear_notifications` remove only the authenticated owner's rows. They never expose existence of another account's notification through a successful cross-owner mutation.

### Retention

The inbox is a recent-event product surface, not a permanent audit ledger. Retention is configurable and enabled by default:

```text
AOS_NOTIFICATION_INBOX_RETENTION_DAYS=180
AOS_NOTIFICATION_DELIVERY_SUCCESS_RETENTION_DAYS=30
AOS_NOTIFICATION_DELIVERY_FAILURE_RETENTION_DAYS=90
AOS_NOTIFICATION_RETENTION_BATCH_SIZE=1000
AOS_NOTIFICATION_RETENTION_MAX_BATCHES=20
```

Cleanup runs on the scheduler in bounded batches. Inbox cleanup uses the `(creation, name)` retention index. Terminal delivery cleanup is status/completion-time indexed and deletes only jobs whose associated outbox work is also terminal. Queued/dispatching/processing/reconciliation work is never deleted by retention.

Changing inbox retention changes product-visible history and must be treated as a product/operations decision. The defaults bound table growth for a global deployment while retaining substantially more inbox history than delivery diagnostics.

### Device-token lifecycle and security

`register_push_token` requires authentication plus explicit `token`, `registration_kind`, `device_type`, and `device_id`. Unknown fields are rejected. Registration uses narrow row locks, unique token hash/device constraints and bounded deadlock retry; concurrent claims converge on one canonical registration.

`deactivate_push_token` requires the opaque `token` and explicit `registration_kind`. It is intentionally privacy-preserving: a token that does not exist, is already inactive, belongs to another account, or has a different kind returns the same non-revealing success message.

Account deletion removes push tokens and cancels queued/nonterminal notification delivery/outbox work. Restoration does not resurrect deleted registrations; devices must register again. Provider callbacks that arrive after cancellation are handled by the shared terminal/callback state machine rather than reactivating delivery.

Raw tokens, callback secrets, Firebase credentials and private notification content are excluded from operational logs. Diagnostics use hashes/fingerprints and bounded error categories.

### Provider abstraction and asynchronous delivery

The Notifications domain talks to a private delivery companion through the transactional outbox. The companion owns Firebase Admin/FCM specifics. Android, iOS/APNs-through-FCM and web/WebPush-through-FCM options are generated from server-owned configuration. Feature modules never call FCM directly.

The companion validates strict signed job schemas, applies bounded provider and callback HTTP timeouts, chunks delivery to provider limits, classifies transient/permanent failures and uses bounded exponential retry. A recipient is capped at the 500 most recently used active registrations to prevent unbounded fan-out.

Partial success is terminally recorded instead of resending all devices and knowingly duplicating successful deliveries. Invalid/unregistered registration hashes are returned and disabled in Frappe.

Public web push bootstrap returns only Firebase public client configuration and a VAPID **public** key. Admin service-account JSON, private keys and service/callback secrets are never returned.

### Signed provider callback

The only externally HTTP-exposed delivery operation is:

`POST /api/method/aos.api.v1.notifications.handle_delivery_callback`

It is `allow_guest=True` only because the private companion cannot have a browser session. Authentication is the signed raw request body using the configured Notifications callback secret. The callback:

- accepts POST only;
- verifies the signature before trusting payload state;
- rejects unknown fields;
- validates dispatch/job identities and bounded counts;
- delegates replay/generation/token conflict handling to the shared atomic callback state machine;
- accepts only modeled delivery statuses/channels;
- does not expose raw provider exceptions to callers.

This endpoint belongs to Notifications. There is no separate public `notification_delivery` API namespace.

### Public API contract

All public versioned endpoints are under `aos.api.v1.notifications` and all use `aos.api.shared.transport.execute_endpoint`. Frappe transport metadata such as `cmd` is stripped by the shared executor; true unknown client fields reach endpoint validation and are rejected.

All client endpoints require authentication and use the standard AOS response envelope.

| Endpoint | Input | Output/semantics |
| --- | --- | --- |
| `GET get_push_config` | no fields | `{enabled:false}` when disabled/incomplete, otherwise public Firebase client config only. |
| `GET list_notifications` | optional `category` (`all`, `communication`, `activity`, `marketplace`, `account`), optional `limit` 1–50, optional owned `before` cursor, optional `grouped` (see Batch E2) | deterministic page, derived unread count, next cursor. |
| `POST mark_notification_read` | required `notification_id`, optional `grouped` | idempotently marks one owned row read and returns unread count; unknown/cross-owner ID is `NOTIFICATION_NOT_FOUND`. |
| `POST mark_all_notifications_read` | optional `grouped` | set-based owner-only mark-all and authoritative unread count. |
| `POST delete_notification` | required `notification_id`, optional `grouped` | deletes one owned row and returns unread count. |
| `POST clear_notifications` | optional canonical `category`, optional `grouped` | deletes only owned rows in the selected category and returns deleted/unread counts. |
| `POST register_push_token` | required `token`, `registration_kind`, `device_type`, `device_id` | idempotently registers/rotates device ownership; returns opaque registration row ID only. |
| `POST deactivate_push_token` | required `token`, `registration_kind` | idempotent/non-revealing deactivation. |
| `POST handle_delivery_callback` | signed raw internal callback schema | terminal delivery state result; not a product-client endpoint. |

Stable Notifications errors include `INVALID_NOTIFICATION_INPUT`, `NOTIFICATION_NOT_FOUND`, `DEVICE_TOKEN_INVALID`, `DELIVERY_CALLBACK_INVALID`, shared authorization errors such as `UNAUTHORIZED`, callback conflict codes from the shared callback state machine, and `INTERNAL_ERROR`. Provider stack traces, credentials and raw internal exceptions are never returned.

### Foreground realtime

Recipient-scoped Frappe event: `aos_notification_center`, payload version `1`.

Actions are `created`, `read`, `read_all`, `deleted`, and `cleared`. `created` contains the public-safe notification plus unread count; state actions contain only the minimum identifiers/counts needed for reconciliation. Publication is `user=` scoped and after-commit only.

### Indexes and scale

Manual indexes are installed idempotently on migration and reasserted from `after_migrate` so normal schema synchronization converges on the same index set:

- inbox owner timeline `(user, creation, name)`;
- category timeline `(user, type, creation, name)`;
- unread lookup `(user, is_read, creation)`;
- inbox retention `(creation, name)`;
- active push registrations `(user, is_active, last_used_at, name)`;
- modeled device lookup `(user, device_id, is_active, name)`;
- unique active-device concurrency key;
- delivery job user/status;
- delivery retry scan `(status, attempt_count, creation, name)`;
- delivery retention `(status, completed_at, name)`.

Notification list serialization bulk-resolves actor display data rather than querying one actor per row. Inbox pagination is keyset based and bounded. Unread count is index-backed and scoped to one recipient. No shared/private cross-user cache is used; current database/index behavior is preferable to introducing a cache-coherency race.

### Observability

Structured notification logs use canonical notification IDs/account IDs where safe, delivery/job identities, status/outcome, retry counts and bounded error categories. Token diagnostics use only hashes/fingerprints. Notification title/body, raw provider payloads, raw tokens and credentials are not emitted merely for debugging.

Operational delivery records preserve enough status/count/timestamp data for retry and incident diagnosis, with retention bounded separately from the user inbox.

### Finalized-feature retrofit audit

Current cross-feature notification ownership is:

| Feature | Decision |
| --- | --- |
| Localization | No notification added. Normal locale/currency/location preference operations are immediate preference changes and do not justify notification noise. |
| Authentication | OTP transport remains Authentication-owned to preserve enumeration, secrecy and timing guarantees. No generic Notification dependency was inserted into OTP flows. |
| Media | Added notifications for asynchronous background-removal terminal success and permanent failure because the user may reasonably leave before completion. Media commits terminal state first; Notification failure/provider outage cannot roll it back. |
| Accounts | No additional generic notification added. Account lifecycle cleanup integrates with Notifications for token/job cancellation, while security/auth messaging remains owned by Authentication. |
| Catalog | No end-user notification added. Catalog is reference/configuration data and ordinary changes should not create notification noise. |

Notification integrations preserve each producer domain's transport, validation, authorization, transaction and performance guarantees.

### Account deletion/restore

Account deletion disables/removes device registrations and cancels pending Notification delivery/outbox work. New delivery is suppressed for unavailable/deleted recipients. Inbox/private-data lifecycle follows the Accounts deletion service and documented retention/purge behavior. Restore does not silently reactivate stale push registrations.

Delivery jobs are retained for a bounded operational window and may therefore outlive the User or inbox Notification they originally referenced. Existing jobs that reach `Delivered`, `Skipped`, or `Cancelled` may retain those identifier snapshots after deletion; terminal-state persistence deliberately ignores only those now-stale links. New and nonterminal jobs still require live User/Notification references. If a queued job discovers that its recipient or inbox row disappeared, it is completed locally as `Skipped` (for example `recipient_missing` or `notification_missing`) rather than retried/dead-lettered.

### Unsupported capabilities

The current product does not include notification preferences/quiet hours, email/SMS notification delivery, public arbitrary notification creation, a materialized unread-counter DocType, scheduled notification campaigns, a direct APNs/PushKit adapter, or an independent browser Web Push provider. Additional capabilities require an explicit product contract and belong in the Notifications domain.

## Initial production placement and scale-out (2026-11-11)

**Planned placement (not runtime attestation):** Notification event producers run in APP-01/02; durable delivery jobs and Redis work use QUEUE-01, MariaDB authoritative notification state DB-01 and approved external device push providers. No independent Notifications Cloud server is in the first eight-host plan.

**Initial failure boundary:** QUEUE-01, DB-01 and push providers are failure domains. Two app nodes do not guarantee immediate push delivery; retries must not duplicate durable notification identity or expose other users' messages.

**Scaling triggers and path:** Track delivery backlog age, retries, provider errors, device-token churn, fan-out volume and Redis saturation. Scale out consumers and provider connections with idempotent jobs and fixed authorization boundaries.

**Acceptance evidence:** Verify replay/idempotent delivery, cross-node unread consistency, provider outage behavior, token revocation and redacted alarms before claiming delivery service resilience.

The fixed initial procurement is **one existing AX102-1 plus seven planned Hetzner Cloud hosts**; there is no blanket HA or one-million-user capacity claim. See [production architecture and trade-offs](https://github.com/Janja-Programmers/aos/issues/29) and [deployment acceptance gates](https://github.com/Janja-Programmers/aos/issues/57). This section describes a planned placement, not proof of provisioning or authorization to cut over real traffic.

### Shorts content privacy (Batch A)

The existing five social Shorts event types (`new_short`, `short_like`, `short_comment`, `short_mention`, `comment_reply`) now require a technically ready, published, moderation-approved Short and current audience authorization for both actor and recipient. The owner-preview exception is not a distribution permission. Both block directions are checked even for Everyone Shorts. Publication fan-out still targets active followers; Only Me and unpublished Shorts never enumerate followers. Reply notifications without a Short ID resolve the parent comment through the existing comment authorization policy. Unknown targets, invalid audiences, unavailable accounts and authorization lookup failures fail closed.

The policy is rechecked before intent persistence, after commit before realtime creation, before Frappe dispatch, and in the Notification Center list and unread count. Hidden rows are skipped before pagination; a continuation cursor references the last returned visible item. Read/delete-by-ID return not-found for suppressed Shorts notifications. Clear still deletes owned rows in the selected category, but reports only the visible count. Suppression does not delete retained records. If eligibility is subsequently restored, still-retained notifications may become visible again. Clients must refresh the inbox on reconnect; previously displayed or cached content cannot be recalled by this server-side change.

The existing timestamped HMAC callback `handle_delivery_callback` accepts a separate internal, read-only `operation=authorize_short_delivery` request with exactly `operation`, `job_id`, `idempotency_key`, `dispatch_id`, `dispatch_generation`, and `dispatch_token`. It returns the canonical success envelope with `data.allowed` boolean after correlating the current/proposed outbox generation and checking the durable notification and current permissions. This is not a client API. It does not mutate callback/outbox state. The notification companion requests a fresh decision before every Firebase multicast batch, including dry-run authorization. An unavailable or malformed authorization response never permits a send. Already accepted provider sends cannot be withdrawn; the small distributed check-to-send race cannot be eliminated by a database transaction. Push copy is deliberately generic and comment/reply content is omitted from push data, including previously queued jobs processed by the upgraded worker; the authorized inbox retains its normal contextual copy. Canonical routing identifiers remain in the push data for existing clients.

**Deployment gate:** update Frappe and the notification-delivery API/worker image to this release. Pause old notification workers before the cutover; do not resume them on the previous image. Deploy Frappe first while dispatch is paused, then upgrade/restart the companion workers and resume. Confirm signed pre-send authorization is reachable from the companion. Do not treat `bench update` alone as acceptance. Test privacy transitions while jobs wait in both the Frappe and companion queues. Provider/OS messages already accepted or delivered before this change cannot be recalled. No schema migration or new client endpoint is introduced by this batch. Publication and moderation transitions remain unchanged; new event types, follower fan-out scaling and aggregation are separate releases. The existing unread query scans Shorts records in keyset batches, which needs load testing against large inboxes before high-volume fan-out is enabled.

## Batch C — Shorts lifecycle notifications (activation HOLD)

Three owner-only activity notification types are registered: `short_approved` (`short_id`), `short_processing_failed` (`short_id`, `processing_generation`), and `short_moderation_action` (`short_id`, `action`, `moderation_generation`, optional `reason`). `short_approved` is the retained internal event name for first publication, not evidence that background moderation has passed. `action` is `hide`, `reject`, or `restore`. A pre-publication automated rejection produces a generic rejection notice, without model evidence; the background publication path never sends a creator rejection notice for automated flags.

`aos_shorts_lifecycle_notifications` must be the JSON boolean `true`; default/missing is disabled. The existing web notification schema rejects unknown types; keep this flag disabled until all supported clients can consume these types safely. Disabling also suppresses already persisted lifecycle notices from inbox/counts and pending delivery, but cannot recall accepted pushes. This is independent of `aos_shorts_background_moderation`. No new public methods, DocTypes or database fields are introduced in Batch C.

Every owner notice must match the current Short owner. Only Me is eligible for owner publication status, never follower fan-out. Terminal processing failures and moderation actions are fenced by the current generation and lifecycle; a retry, restoration, deletion or later decision suppresses obsolete notices. First publication is deduplicated by Short; terminal failures and moderation actions use generation-bound keys. No notifications for retries, failed download renditions, routine background approval or ordinary automated flags. Existing staff Notification Log alerts from Batch B remain staff-only. Push previews are generic and omit reason/content; authorized inboxes retain creator-facing reasons. Updated Frappe and notification-delivery companion are required together.

Acceptance: use isolated staging fixtures with the flag enabled, including first publication (Photo/Video and Only Me), duplicate callback, terminal failure and retry, stale generation, admin hide/restore and denial for other recipients, inbox/unread counts, signed companion authorization and reason redaction. Confirm no regression in existing social events and other domains. No historical replay/backfill.

## Batch D — Shorts engagement notifications (review candidate)

New `activity` types: `short_comment_like` (`short_id`, `comment_id`, `actor`), `short_repost` (`short_id`, `actor`), `short_duet` and `short_stitch` (both `short_id` = resulting Short, `source_short_id`, `actor`). Comment/reply mentions reuse `short_mention` with `source_type=comment|reply` and `comment_id`. New comment notifications include `comment_id`; reply notifications preserve `comment_id` as the immediate parent and add `reply_id`. Existing historical payloads remain readable; those missing a newly created comment/reply ID cannot be checked for deletion of that exact child.

`aos_shorts_engagement_notifications` must be the boolean `true` to emit the new types, comment/reply mentions, and enriched comment/reply context. Default false; do not enable until supported web and mobile clients, Batch A privacy acceptance, and updated notification-delivery companion workers are deployed. No new client endpoint or DB schema is required in Batch D. No historical backfill. Existing background-publication and lifecycle-notification flags remain independently disabled by default.

Only a newly inserted Comment Like (including switching from Dislike) and a newly created Repost can request a notification. Self-events are suppressed; dislike, undo, save, download and view actions never notify. Stable actor/target keys deduplicate new likes/reposts while notification records remain retained; current relation removal suppresses inbox/unread and pending delivery. Reuse notifications occur on first publication and verify that both Shorts are currently distributed and the source owner/actor retain their respective access. Comment/reply mention authorization requires a stored matching canonical mention row, active comment/ancestors, and both participant permissions. The Batch A generic push preview and signed pre-send checks cover all four new event names. Ordinary caption mentions retain existing behavior.

General aggregation, rate-policy refinement for engagement abuse, existing Short Like cycle deduplication, and scalable follower fan-out remain Batch E. Pushes already delivered cannot be recalled. Full Frappe/MariaDB, companion/Firebase, and supported-client acceptance remains required.

### Shorts durable follower fan-out (Batch E1 candidate)

Opt-in site configuration `aos_shorts_durable_fanout: true` requires DocType migration and the coordinated privacy-aware notification companion deployment. The minute scheduler advances durable keyset checkpoints with a fixed publication-time follow-edge cutoff, a 50-recipient batch, and a 20-batch / 35-second between-batch run budget. Notification intents and the checkpoint commit together. Current audience and per-recipient authorization remain mandatory; counts distinguish scanned, accepted (including deduplicated), and suppressed selected recipients, not provider delivery. Terminal Failed checkpoints retain their cursor. Review with fan-out read permissions and target Short write permissions and use the non-whitelisted `aos.services.shorts.notification_fanout.retry_failed_fanout` helper from an authorized operator context, with caller-owned commit. Check scheduler backlog and provider outbox separately. The existing 500-recipient synchronous path remains when the flag is off; turning the flag off pauses durable jobs. No historical backfill. A follow edge created after publication is not included, and a previously ineligible edge passed by the cursor is not revisited. Completed checkpoints are retained for idempotency and removed during creator permanent account purge; general checkpoint retention policy requires operational review.

New Short Like notifications use a stable pair key; removal suppresses pending delivery and inbox visibility. Retained deduplicated Shorts rows do not re-create expired push jobs. Old duplicate notifications are not merged, and deleting/expiring the inbox record ends its dedupe lifetime. Individual notification records remain authoritative for unread counts and read/delete operations. Aggregation is deliberately not activated or exposed in this candidate; group membership, unread/read/delete semantics, pagination and client rendering require a dedicated contract. Existing REST authorization remains fresh, but clients can retain old realtime state until reconciliation; no new realtime invalidation event is introduced here. Real MariaDB, scheduler backlog, and companion delivery acceptance remain required.

### Shorts grouped inbox (Batch E2, opt-in review candidate)

`aos_shorts_notification_aggregation` is a strict boolean site setting, absent/false by default. Once enabled, `list_notifications`, `mark_notification_read`, `delete_notification`, `mark_all_notifications_read`, and `clear_notifications` accept optional `grouped=1` (or JSON `true`); omit it or use `0` for the existing individual-record contract. Invalid modes or requesting grouped mode with the flag disabled return `INVALID_NOTIFICATION_INPUT`. No new endpoint, DocType, storage migration or provider is introduced by E2.

The projection groups only `short_like`, `short_comment_like` and `short_repost` by exact type, Short/comment target and fixed one-hour database-creation-time bucket. No mixing across comments, Shorts, types, or hours. Every candidate is checked by the existing current Shorts authorization policy before counting or projection. The most recent visible event represents the group; duplicate historical events from the same actor contribute only one actor to its count. Other types remain individual. Grouped items retain the existing fields and add `aggregation: {actor_count, actors}` (up to two public account samples with `account_id`, `display_name`, `avatar`); body is generated from eligible actors, and `is_read` is true only if all visible member rows are read. No internal user identifiers, dislike data, or hidden-member counts are exposed. Grouped `unread_count` counts unread displayed groups plus other visible unread events across all categories. `clear_notifications(grouped=1)` reports the pre-clear visible projected count; mark-all and clear retain their existing owner/category scope, including suppressed rows as before.

Use `next_cursor` as `before` in the next grouped list request. The signed cursor is recipient/category-bound, expires after 30 minutes, and holds the first page's timestamp cutoff and last visible representative position. Grouped and individual cursors are not interchangeable. Privacy/deletion changes can alter the visible representative even within a paginated session; refresh from the first page after realtime, mutations, access changes, resume, or cursor expiration. New events after the snapshot cutoff are picked up on refresh. Individual read/delete continue to affect only the requested row. Grouped read/delete use the owned, currently authorized representative's creation/name as the inclusive cutoff, revalidate each matching row and mutate only eligible members in its bucket at or before that cutoff; later rows and suppressed members remain untouched. If the representative becomes inaccessible/deleted, return `NOTIFICATION_NOT_FOUND` and refresh. Reappearing authorized historical members may form a group again.

Existing version-1 realtime messages continue to carry **individual** counts and events. Clients using grouped mode MUST treat all notification events as invalidation hints and refetch the grouped list/count; never apply the individual count directly. Multi-row group mutations also emit the recipient-only post-commit `aos_notification_center_refresh` event (`{version:1}`) for both modes. Clients must subscribe before activation; old individual clients that do not subscribe can retain stale member rows until their next REST refresh. Push remains individual, privacy-redacted and reauthorized by the delivery companion; grouped FCM collapse/throttling is not implemented here. This does not change reaction state or producer dedupe keys.

Projection uses existing owner/category timeline indexes and 100-row keyset batches; a 25,000 scanned-row safety budget per projection and mutation prevents unbounded database results. Over-budget grouped requests return `NOTIFICATION_GROUPS_UNAVAILABLE` (503), without partial counts or committed partial mutations; clients may explicitly fall back to the individual mode. This is an initial bounded read-time implementation, not a materialized group index or a demonstrated large-inbox SLA. Real MariaDB query plans, lock contention, load testing and client refresh compatibility are mandatory before activation. Prior A–E1 gates remain unchanged.
