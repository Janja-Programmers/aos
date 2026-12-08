> **Current backend contract (2026-10-26):** See the remediation and client migration section at the end of this README. This is the single canonical Shorts document.

# Shorts

## Overview

AOS Shorts is the client-facing short-form content domain and consumes the private [Video Processing](../video-processing/README.md) pipeline. Shorts supports immersive Video and Photo posts, exactly two primary feeds (`For You` and `Following`), and four server-derived Content Modes: `shop`, `geo`, `vibes`, and `learn`.

## Responsibilities

Shorts owns drafts, publication lifecycle, post permissions, captions, ordered Photo assets, hashtags, canonical account mentions, canonical Ad links, Sounds, comments, likes, saves, reposts, Not Interested feedback, watch/recommendation signals, creator management, reuse relationships, and client feed/list projections. Video Processing owns durable technical jobs, normalized playback assets, adaptive HLS, posters, storyboards, original-audio extraction, cached watermarked downloads, and derived side-by-side/segment compositions.

## Boundaries

Raw and derived objects are owned by hardened Media. Creator identity comes from Accounts and Verification. Follow/block/relationship policy comes from Social. Linked Shop Ads point to canonical Ads, but Content Modes themselves are semantic classifier output. Geo means geography-related content such as mountains, travel, landmarks, streets, maps, scenery, and places; it has no Localization/Maps/location relationship. Notifications use the Notifications service. Search Ranking receives projection events but does not own Shorts lifecycle. Reports and Moderation are consumed through their existing integration boundaries; their domains are not redesigned here. Live, Calls, Chat, and Activity remain separate domains. Video Processing callbacks and Desk review actions are internal and are not client APIs.

## Architecture

Client requests enter `aos.api.v1.shorts` and delegate to `aos.services.shorts` through strict endpoint allowlists and request savepoints. Durable processing jobs are stored in `AOS Video Processing Job` and dispatched through the shared transactional outbox after the defining database transaction is durable. The private processing companion uses bounded FFmpeg argument arrays and writes only under server-issued Media-owned object prefixes. Signed callbacks enter `aos.api.internal.video_processing.handle_callback`; Frappe validates generation/idempotency and registers outputs as canonical Media before linking them to a Short.

### State machines

Short lifecycle is independent from technical processing and moderation. Lifecycle values are `Draft`, `Processing`, `Pending Review`, `Published`, `Rejected`, `Hidden`, `Failed`, and `Deleted`. Processing values are `Not Required`, `Queued`, `Processing`, `Retry Waiting`, `Ready`, `Failed`, and `Cancelled`. Moderation values are `Draft`, `Pending`, `Approved`, `Rejected`, `Hidden`, `Background Pending`, `Flagged`, and `Error`. Public distribution requires `Published`, technically `Ready`/`Not Required`, and moderation `Approved`, `Background Pending`, `Flagged`, or `Error`. The latter three published combinations are introduced by the opt-in background moderation candidate described below; ordinary clients see `Pending` instead of internal `Background Pending`, `Flagged` or `Error`.

Video Processing jobs use `Queued`, `Processing`, `Retry Waiting`, `Ready`, `Failed`, and `Cancelled`, with a generation, deterministic active key, bounded attempts, exponential retry time, lease owner/expiry, and terminal callback correlation.

## Data Model

`AOS Short` is the canonical post record and uses opaque `SHR-*` IDs. Video Shorts reference raw and derived Media; Photo Shorts use ordered `AOS Short Photo` rows. `AOS Short Mode`, `AOS Short Hashtag`, `AOS Short Ad`, and `AOS Short Mention` normalize distribution metadata. Engagement uses unique relation rows for likes, saves, reposts and comment likes. `AOS Short Feedback` stores private recommendation feedback. `AOS Short View`, `AOS Short Playback`, and `AOS Short Event` store durable qualified-view identities, per-playback credit checkpoints, and event ledger records. `AOS Short Moderation Decision` is immutable audit history.

Sounds use opaque `SND-*` IDs. `AOS Short Sound` links a post to one canonical Sound without duplicating audio binaries and owns usage-count accounting. One canonical Original Sound is associated with each source Short; reprocessing replaces its derived audio Media through Media while preserving the Sound identity, source-Short attribution, creator attribution, and reuse history.

## Fields

Client-owned mutable Short fields are limited to caption, canonical hashtag/mention/Ad/Sound relationships, audience, Photo ordering/cover, and post permissions. Server-owned fields include owner, IDs, lifecycle, processing/moderation state and generations, classification, counters, processing errors, moderation decisions, derived Media, timestamps, and ranking metadata. `content_type` is `Video` or `Photo`; Content Modes are relation rows and are never trusted from client input.

## API

<!-- BEGIN CODE-DERIVED ENDPOINTS -->
## Endpoint inventory (code-derived)

This table is generated from the current `@frappe.whitelist` declarations. Business semantics are documented below; do not hand-edit this inventory.

| Endpoint | HTTP | Decorator access | Audience |
|---|---|---|---|
| `create_comment` | POST | Session required | Client |
| `create_segment_reuse_draft` | POST | Session required | Client |
| `create_short` | POST | Session required | Client |
| `create_side_by_side_draft` | POST | Session required | Client |
| `delete_comment` | POST | Session required | Client |
| `delete_short` | POST | Session required | Client |
| `dislike_comment` | POST | Session required | Client |
| `download_short` | POST | Session required | Client |
| `favorite_sound` | POST | Session required | Client |
| `feed_following` | GET | Session required | Client |
| `feed_for_you` | GET | Guest allowed | Client |
| `get_profile_likes` | GET | Session required | Client |
| `get_short` | GET | Guest allowed | Client |
| `get_short_metrics` | GET | Session required | Client |
| `get_sound` | GET | Guest allowed | Client |
| `hashtag_shorts` | GET | Guest allowed | Client |
| `like_comment` | POST | Session required | Client |
| `like_short` | POST | Session required | Client |
| `liked_shorts` | GET | Session required | Client |
| `list_comment_likes` | GET | Session required | Client |
| `list_comment_replies` | GET | Guest allowed | Client |
| `list_comments` | GET | Guest allowed | Client |
| `list_short_likes` | GET | Session required | Client |
| `list_sounds` | GET | Guest allowed | Client |
| `my_favorite_sounds` | GET | Session required | Client |
| `my_shorts` | GET | Session required | Client |
| `not_interested` | POST | Session required | Client |
| `profile_shorts` | GET | Guest allowed | Client |
| `record_events` | POST | Guest allowed | Client |
| `record_share` | POST | Guest allowed | Client |
| `repost_short` | POST | Session required | Client |
| `reposted_shorts` | GET | Session required | Client |
| `retry_processing` | POST | Session required | Client |
| `save_short` | POST | Session required | Client |
| `saved_shorts` | GET | Session required | Client |
| `search_shorts` | GET | Guest allowed | Client |
| `search_sounds` | GET | Guest allowed | Client |
| `sound_shorts` | GET | Guest allowed | Client |
| `submit_short` | POST | Session required | Client |
| `undislike_comment` | POST | Session required | Client |
| `undo_repost_short` | POST | Session required | Client |
| `unfavorite_sound` | POST | Session required | Client |
| `unlike_comment` | POST | Session required | Client |
| `unlike_short` | POST | Session required | Client |
| `unsave_short` | POST | Session required | Client |
| `update_short` | POST | Session required | Client |

`Any*` means the whitelist decorator does not restrict HTTP methods; the implementation contract below remains authoritative for intended client use.
<!-- END CODE-DERIVED ENDPOINTS -->

The only client namespace is `/api/method/aos.api.v1.shorts.*`. Reads use GET where appropriate and mutations use POST. Large lists use signed keyset/cursor pagination. Explicit actions are used for like/unlike, save/unsave, repost/undo, comment like/unlike, Sound favorite/unfavorite, and Not Interested. Top-level comments and reply threads are independently cursor-paginated. The client never submits ranking weights or a trusted Content Mode.

Video Processing has no client API. The signed processing callback is `/api/method/aos.api.internal.video_processing.handle_callback`. Desk review actions live under `aos.api.internal.shorts` and require authenticated Desk permission.

### Shorts keyword discovery

`GET /api/method/aos.api.v1.shorts.search_shorts` is guest-accessible and
returns **the existing public Shorts card projection**, suitable for a Videos
results grid and an immersive viewer. It searches captions (literal substring)
and canonical hashtags, without exposing internal Media IDs or owner lifecycle
states. This is a Shorts-only discovery endpoint, not the marketplace Search
Ranking API or a combined creator/account search. Creator search is a separate
future workflow.

| Query | Type | Contract |
|---|---|---|
| `q` | string (required) | 2–100 characters after whitespace normalization; SQL LIKE wildcard characters are treated literally; `#hashtag` is supported |
| `content_type` | optional string | `Video` or `Photo` (case-sensitive), omitted for both |
| `mode` | optional string | `shop`, `geo`, `vibes`, `learn`; classification remains server-owned |
| `limit` | optional integer | 1–50 (default 20) |
| `cursor` | optional signed string | Next-page cursor from the **same** query, type, and mode |

Example (URL-encode parameter values):

```http
GET /api/method/aos.api.v1.shorts.search_shorts?q=coast&content_type=Video&limit=20
```

Response `data` contains `query`, `content_type` (or null), `mode` (or null),
`items` (same shape as feed cards), and `next_cursor` (or null). Relevance sorts
exact hashtag matches before caption substring matches, then partial hashtag
matches; ties use newest published date and stable Short ID. Cursor ordering
captures all three keys and prevents cross-query reuse. Server-side filtering
checks publication, processing readiness, approved moderation, creator
availability, Social blocks, and `everyone`/`followers`/`friends`/`only_me`
audiences **for every page**, including for the owner. Rate limiting is 60
queries per minute per account or guest IP. Invalid queries, filters, and
out-of-scope cursors are rejected rather than silently broadened.

This initial version uses parameterized SQL and existing hashtag/mode indexes;
caption-substring matching does not yet have a full-text index. Measure search
latency and query plans under production-sized data before broad rollout.

### Profile collections

`my_shorts` is the authenticated creator library and may expose the owner's non-public lifecycle states when requested. `profile_shorts(account_id, collection=posts|reposted, limit, cursor)` is a separate TikTok-style profile projection for viewing another account: it accepts the opaque public `ACC-*` identity, defaults to authored posts, and can return public reposts made by the requested profile owner when `collection=reposted`; both lists return recency-ordered public Short cards, and never exposes owner-only lifecycle/moderation/processing metadata. The server re-applies current publication readiness, creator-account availability, Social block state, and `everyone`/`followers`/`friends`/`only_me` audience policy before serialization. Its cursor scan advances across audience-ineligible rows so private posts cannot cause prematurely empty pages or hide older visible Shorts.

### Feeds and Content Modes

`feed_for_you` uses an internal recommendation candidate/session pipeline with stable cursor order and bounded creator diversity. Ranking combines watch ratio, completion, rewatches, early skips, likes, comments, saves, reposts, shares, follow-from-content, Not Interested feedback, creator/mode/hashtag/Sound affinity, current Social-follow state, freshness, and content-quality rates. Candidate sessions are Content-Mode scoped; every cached page is re-hydrated through current lifecycle, processing, moderation, creator-account, Social-block, and audience policy before serialization. `feed_following` is recency ordered and derives membership only from hardened Social. Mode filters use the same feed infrastructure. Shop/Geo/Vibes/Learn membership is classifier-owned and derived from the Short content; linked Ads do not force Shop and no location record forces Geo.

### Video and Photo media

Video creation starts from attached `short_video_raw` Media and asynchronously produces `short_video_playback`, `short_video_manifest`, `short_poster`, `short_storyboard`, `short_storyboard_manifest`, optional `short_original_audio`, and private `short_download` Media. HLS renditions and scrub storyboard assets are immutable/cache-friendly. A processing generation replaces prior derived Media through Media's canonical replacement lifecycle, and the processed poster is the default Video cover. Photo Shorts reference one to ten ordered `short_photo` Media objects directly; photos are never encoded as fake videos.

### Downloads and reuse

Video downloads use an asynchronous cached watermarked rendition and never watermark canonical playback. Photo download returns permission-checked canonical Photo Media URLs. Owner access and per-post download policy are enforced server-side. Side-by-side and segment reuse preserve the source relationship/attribution, require source reuse permissions, generate a new derived Video Short, and enter their own moderation lifecycle.

### Sounds

Every Sound returned by the selectable catalog is reusable by the client. Server policy owns status, reuse permission, availability window, attribution, optional rights/license reference, and takedown. There is no commercial/non-commercial product flag.

### Moderation

Automated moderation and manual Desk review share revision/generation correlation. A manual decision advances moderation generation, making an older automated callback a no-op. Review history records decision source, reviewer where applicable, reason, revision and generation. Technical readiness never implies moderation approval.

## Cross-feature Dependencies

Shorts consumes hardened Media, Accounts, Verification, Social, Maps/Localization, Ads, Notifications, Search Ranking and the shared rate-limit/outbox infrastructure. It does not recreate their tables, ownership rules, URLs, follower graph, listing authority, location authority, notification delivery, or storage credentials.

## Transaction / Concurrency Model

Request services do not commit caller transactions. Mutations execute behind operation savepoints, row locks or optimistic `modified` versions as appropriate. Unique database indexes enforce one reaction per user/post, one mode/hashtag/Ad relation, one comment like, one Sound favorite, processing active-key/idempotency invariants, and viewer identity per Short. Retry-sensitive event/feedback mutations treat concurrent unique-index winners as successful no-ops. Content-affecting edits to an approved published Short advance its revision/moderation generation and return it to Draft so stale approval cannot keep altered content distributed; permission-only edits do not require a new moderation pass. Processing and moderation callbacks validate revision/generation; stale callbacks safely no-op/cancel. External jobs are registered through the transactional outbox rather than dispatched before commit.

## Caching

Redis stores bounded, Content-Mode-scoped For You feed sessions and shared rate-limit state. SQL owns playback event deduplication, per-playback watch checkpoints, and metrics. Cached feed order is only a ranking snapshot: current SQL/Social/account distribution policy is rechecked during hydration, so privacy, moderation, blocking, or account changes take effect without waiting for cache expiry. Playback ledger events are retained in SQL and reconciled transactionally into rebuildable daily aggregates. Redis cache expiry cannot erase accepted playback events. Durable SQL state remains authoritative for lifecycle, permissions, analytics and unique actions.

## Performance / Scalability

Feeds and lists are cursor-based and bounded. Feed serialization batches Accounts/Verification/Social state, Media URLs, Photos, modes, hashtags, Ads, Sounds and viewer reaction state to avoid per-card N+1 queries. Playback heartbeat traffic is deduplicated and aggregated instead of updating the Short row for every tick. Manual indexes cover feed order, creator lists, modes, Geo/Shop relationships, reactions, comments, Sound use, moderation queues, processing retries/leases and durable metrics. Processing workers have bounded CPU/memory/time/input-size/resolution/duration/protocol behavior and can scale independently from Frappe web nodes.

## Testing

Normal Shorts fixtures remain transaction-local; tests must not commit merely to preserve fixtures. Request rollback tests use savepoints. Tests that intentionally exercise cross-transaction outbox behavior use the repository's documented committed-fixture helper. Playback tests verify transactional rollback, distinct playback IDs, monotonic watch credit and SQL event replay. CI validates current DocType JSON, explicit v1 endpoints, rate-limit review coverage, current documentation, absence of obsolete toggles/commercial-Sound fields/public processing callbacks, index installation and the no-manual-request-commit invariant.

### Configuration and operations

Video Processing is configured with its private service URL, dispatch secret, callback secret, queue settings, resource limits and Media storage configuration. The processing service is not exposed as a public client service. Scheduled maintenance activates due retries and stale recovery through durable job/outbox state. Operational metrics cover queue depth, retry/stale counts, processing latency/failure, output sizes, feed latency/candidate counts, Redis failures, moderation backlog and publish failures.


---

# AOS Shorts: backend refactor and client migration — 26 October 2026

## Scope and intent

This is the pre-production backend-only replacement built from `current_backend.zip`. The
existing Frappe DocTypes, API namespace, Media service, Social service, Moderation
service, processing companions, and durable transactional outbox remain the
single source of truth. Obsolete Redis hot-counters and their test fixtures are
removed; no compatibility alias is maintained for former telemetry semantics.

## Completed changes by request ID

| ID | Backend implementation |
|---|---|
| BE-01 | Only an accepted **watch** checkpoint contributes `watch_ms`. Other milestones are semantic events with zero watch duration. |
| BE-02 | Each playback iteration uses a required `playback_id`; qualified-view uniqueness is enforced by a locked database playback row, independently of client event UUIDs. New playback IDs permit genuine rewatches. |
| BE-03 | The playback checkpoint, event, and qualified-view identity live in one SQL transaction. No Redis write can outlive an aborted SQL transaction. The public API uses the existing transactional request boundary/savepoint. |
| BE-04 | Accepted events set `rollup_pending=1`; the reconciliation task locks pending rows, rebuilds aggregate snapshots from SQL events, and clears pending markers within the same transaction. Replays are safe. |
| BE-05 | Owner-only Short projections include `raw_video_media` and a short-lived authenticated `raw_video_preview_url`; these are absent from public projections. |
| BE-06 | `update_short` accepts `raw_video_media` for Video Draft/Failed states, validates and reattaches it, cancels stale jobs, releases old and derived assets, and advances processing/moderation generations. |
| BE-07 | Reusable keyset scanner paginates across ineligible rows for saved, following, sound, hashtag, profile, liked and reposted Shorts; cursors follow backend ordering. |
| BE-08 | Caption mentions are stored in drafts but recipient visibility is checked and notification is delivered on approved publication, with stable mention-row deduplication. |
| BE-09 | Root deletion soft-deletes the entire comment thread. Descendant deletion soft-deletes that subtree; comment and reply counts reconcile in the same transaction. |
| BE-10 | Daily playback aggregates are recomputable from persistent events for any date; expiring Redis metrics no longer overwrite historical watch totals. |
| BE-11 | Owner `get_short_metrics` provides a current SQL-based projection, with `consistency: durable`. Background daily summaries remain asynchronously materialized. |
| BE-12 | Added owner-only `liked_shorts` and `reposted_shorts` GET endpoints with cursor pagination. |
| BE-13 | Rule classification now recognizes complete words/phrases, adds Swahili terms, rejects arbitrary substring matches, uses calibrated visual-result scores, and leaves truly unknown content unclassified instead of silently labeling it Vibes. Visual classification of photos without descriptive text still requires a separate image model/provider; this backend does not invent one. |
| BE-14 | Download counters represent **authorized URL grants**, never requests for a queued rendition. A grant is not evidence of completed file transfer; the download is deduplicated by caller-provided idempotency key. |
| BE-15 | `profile_shorts` is guest-accessible and still applies the same visibility, moderation, account and audience policies. |
| BE-16 | Removed obsolete Redis Shorts hot-metric module and tests, redundant helpers, duplicated query/pagination paths, and duplicate index-installer patch; extracted playback/repository/pagination/mention responsibilities. This does not claim a whole-repository style rewrite. |

## Breaking client telemetry contract

`POST /api/method/aos.api.v1.shorts.record_events`

The outer payload is `{ "session_id": "stable-session-id", "events": [...] }`.
Each event **must** contain `short_id`, `type`, `playback_id`, and `event_id`.

- `playback_id`: a fresh opaque ID for each contiguous playback iteration of a
  Short (including each rewatch); not a Short ID and not the session ID.
- `event_id`: unique client delivery/event UUID, stable across retries.
- `watch_total_ms`: cumulative **actively watched** milliseconds in *this*
  playback iteration; it is **not** media progress, wall-clock time, or an
  incremental duration. Required for `watch` and `qualified_view`.
- `progress_ms`: optional media-position progress; seeking does not increase
  `watch_total_ms`.
- `qualified_view`: request qualification only after the server's threshold:
  2 seconds, or half the duration if the Short is shorter. Exactly one per
  `(Short, viewer, session, playback_id)`, even with different event UUIDs.
- `watch`: checkpoint that credits `max(0, new_watch_total_ms - previous_credit)`
  under a database row lock. Replayed/out-of-order checkpoints never add time.
- `complete`, `rewatch`, `early_skip`, `impression`, `playback_start` and
  `follow_from_content`: milestone events; **no watch duration** is credited.

Example client event batch:

```json
{
  "session_id": "device-session",
  "events": [
    {"short_id":"SHR-...", "playback_id":"iteration-01", "event_id":"uuid-01", "type":"playback_start"},
    {"short_id":"SHR-...", "playback_id":"iteration-01", "event_id":"uuid-02", "type":"watch", "watch_total_ms":2100, "progress_ms":2100},
    {"short_id":"SHR-...", "playback_id":"iteration-01", "event_id":"uuid-03", "type":"qualified_view", "watch_total_ms":2100}
  ]
}
```

This is a deliberate breaking contract; update **both** Next.js web and Flutter
clients before validating telemetry. Those two additions increased the Shorts registry from **38 to 40** methods.
The new `search_shorts` endpoint subsequently raises it to **41**.

## Other client contract changes

1. `get_short` / `my_shorts`: Video owner projections expose
   `raw_video_media`, `raw_video_preview_url` (signed, expiring), and existing
   revision/version/state. Never cache or share the raw preview URL publicly.
2. `update_short`: can include a new `raw_video_media` ID only for permitted
   Video Draft/Failed states. Pass `version`; after mutation, use the returned
   updated revision/generations.
3. `liked_shorts`, `reposted_shorts`: new authenticated cursor-paginated GET
   endpoints. Existing explicit like/repost mutation contracts are unchanged.
4. `profile_shorts`: public published Shorts can now be retrieved as Guest;
   private audiences, blocked relationships, disabled owners and unapproved
   content remain filtered.
5. `download_short`: `Processing` indicates rendition work and does **not**
   count as a download. A subsequent permitted `Ready` URL grant counts at most
   once per idempotency key. There is no proof-of-transfer metric.
6. `get_short_metrics`: SQL-derived current playback totals and current
   relationship counts. Daily scheduled metrics remain eventual snapshots.
7. Caption mentions notify only after publication and only when audience
   policy permits the recipient to see the Short.
8. Comment deletion is cascading soft deletion; the client should remove or
   refresh the full descendant thread after deletion.

## Migration and staging validation

In your staging Frappe Bench, using your actual site name and environment:

```bash
bench --site <your-site> migrate
bench --site <your-site> run-tests --app aos --module aos.tests.test_shorts_service_runtime
python ci/validate_shorts_hardening.py
```

The current-schema `install_shorts_indexes` patch creates the event rollup
indexes after model sync. Frappe schema migration creates the new `AOS Short
Playback` table and new `AOS Short Event` columns. Because this is a
pre-production contract break, retired Redis counters are not
backfilled or translated. Recreate disposable staging analytics fixtures if
old counters are present. The `rebuild_short_history(short_id)` operation can
recompute daily aggregates for events already present in the SQL ledger.

Then exercise Photo/Video upload, asynchronous processing callbacks, asset
readiness, allowed/rejected/pending moderation, publish-time mentions, drafts
and media replacement, reply deletion, analytics retry/rollback, and download
Ready/Processing outcomes. Check queue and transactional-outbox diagnostics.

### Validation boundary

Local Python syntax compilation and `ci/validate_shorts_hardening.py` were
executed successfully. Runtime Frappe integration tests, database migrations,
Docker workers, Redis, object storage, callbacks, and the deployed moderation
service **were not executed** here. Those require the staging environment.

### Future scope intentionally not invented

- Automatic **photo visual recognition** without text/hashtags: needs a
  selected image-analysis provider and explicit consent/retention/security
  contract; server classification currently uses text/hashtags and available
  video visual-scoring results.
- Download **transfer completion**: would need controlled file-serving or
  storage delivery receipts; signed URL grants are the implemented metric.
- Broader module-by-module cleanup outside Shorts was deliberately not done.


### Public reposts and private download authorization (2026-10-26 follow-up)

The optional `collection=reposted` profile parameter loads relations owned by the **requested account**, not the caller. Guest and authenticated results are filtered to current published, technically ready, distribution-eligible content, account availability, audience and block policy. A user’s collection of liked Shorts remains private through `liked_shorts`; there is no third-party liked-profile collection. The separate `list_short_likes` endpoint lists visible accounts that like one authorized Short. Profile reposts use their own signed keyset cursor, ordered by repost creation and relation identity.

A watermarked Video download is stored as private purpose `short_download`, attached to its parent Short. The general Media `get_url` route remains restricted and must not gain public access to these objects. After `download_short` has authorized the caller, `MediaService.get_authorized_short_download_url` independently validates the current Short download policy, exact active rendition, private purpose and attachment, then creates a ten-minute-or-shorter storage-signed URL. Only successful grants increment the unique idempotency-key-based download counter. This fixes non-owner downloads without widening generic Media permissions.

## List accounts that liked a Short

`GET /api/method/aos.api.v1.shorts.list_short_likes` requires an active authenticated AOS account.

- `short_id`: required canonical `SHR-*` identifier.
- `limit`: optional integer, 1–50 (default 20).
- `cursor`: optional opaque signed continuation token from the preceding response; scoped to the requesting account, Short and operation.

The standard success envelope contains `data.short_id`, `data.like_count` (the existing aggregate counter, not a count of visible accounts), `data.items` and `data.next_cursor` (null at the end). Each item has `account_id`, `display_name`, `username`, `avatar`, `is_verified`, `liked_at`, `is_self`, `is_following`, `is_followed_by`, `is_friend`, `relationship_status`, `action_label`, `can_follow` and `can_view_profile`. `liked_at` is the database creation timestamp; internal User identifiers and like record identifiers are not item fields.

The endpoint checks the current Short's visibility and bilateral creator blocks on every request. Non-owners can only list likes on published, approved, technically ready Shorts permitted by audience policy. Owners can see existing likes on their own non-deleted content. This endpoint is read-only and does not create likes. Disabled, deleted, inactive, missing-profile and mutually inaccessible accounts are excluded before pagination. The global aggregate can exceed the number of visible accounts. Results are ordered by like creation and relation name descending, with no offset pagination. A removed like disappears from subsequent requests; newly added likes are available on a fresh first page. Do not cache this viewer-specific response publicly. The service rate limit is 90 requests per minute per authenticated viewer, in addition to the baseline API limit. No schema change is required.

## Initial production placement and scale-out (2026-11-11)

**Planned placement (not runtime attestation):** Shorts feeds, interactions and authorization run on APP-01/02 with MariaDB authority on DB-01 and Redis/queues on QUEUE-01. Media masters and renditions belong in approved S3 storage; VIDEO-AI-01 handles bounded processing; Bunny CDN delivers public eligible VOD.

**Initial failure boundary:** VIDEO-AI-01 and QUEUE-01 are initial single points of processing delay, while provider/Moderation failures must not publish unapproved content. Two API nodes do not remove video-transcoding or CDN/provider dependencies.

**Scaling triggers and path:** Track upload throughput, transcoding age, moderation lag, feed p95, object-storage/CDN egress and playback error rates. Add independently scaled processing workers and geographic video delivery only with Media and permission contracts intact.

**Acceptance evidence:** Validate pending/processed state transitions, rendition validity, private signing, feed pagination and failed-worker recovery under representative Shorts load.

The fixed initial procurement is **one existing AX102-1 plus seven planned Hetzner Cloud hosts**; there is no blanket HA or one-million-user capacity claim. See [production architecture and trade-offs](https://github.com/Janja-Programmers/aos/issues/29) and [deployment acceptance gates](https://github.com/Janja-Programmers/aos/issues/57). This section describes a planned placement, not proof of provisioning or authorization to cut over real traffic.

## Independent Video Short audio volumes

`create_short` and `update_short` accept optional `original_sound_volume` and
`added_sound_volume` values as finite linear gains from `0.0` (mute) to `1.0`
(full gain). Both default to `1.0` when a new track is configured. A missing
update field preserves its existing value; replacing a selected Sound without
an explicit added gain starts that Sound at `1.0`. `added_sound_volume` requires
an effective selected `sound_id`; omit it when there is no added sound or when
removing the selected sound. Explicit `null`, booleans, non-finite values and
out-of-range values are rejected. Photo Shorts do not accept these fields.

Example Video Short creation (raw video must contain the unmodified source
sound, not a local render of the added Sound):

```json
{
  "content_type": "Video",
  "raw_video_media": "<media_id>",
  "sound_id": "<sound_id>",
  "original_sound_volume": 0.8,
  "added_sound_volume": 0.25
}
```

Owner Video Short projections (including `get_short` and `my_shorts`) expose
`original_sound_volume` and `added_sound_volume` (`null` when no added Sound
is attached). The nested `sound.volume` continues to reflect the Sound
relation's gain, preserving zero. For an automatically extracted Original
Sound it is not the original-track slider value. Restore sliders from the
owner-level fields. Reuse drafts can be configured via `update_short`; the
original gain applies to the composed video's audio, not independent source
and creator tracks. Frontend preview should implement the same linear gain
settings; ordinary playback of the processed video must not mix the selected
Sound a second time.

Video audio settings can be changed only in Draft or Failed state. Changes
invalidate the processing generation and release stale derived video assets;
resubmit the updated draft for processing. Already published playback assets
are unchanged. FFmpeg mixes the two gains without automatic normalization and
uses a limiter without automatic makeup gain, so a muted track cannot reduce
the other track's gain. The new mix can be louder than the previous normalized
mixing when both tracks are active. A muted original-only video retains a
silent AAC stream for HLS but does not generate a new reusable Original Sound.
The watermark download path consumes already mixed playback.

### Deployment and verification

Deploy the updated video-processing API and workers together with the Frappe
backend; the new internal request field is not accepted by older companion
versions. Quiesce new Short submissions and drain/reconcile active video jobs
before the rollout, to avoid mixed-version payloads and retry identities.
Back up the database and source before applying the overlay. Run `bench
--site <site> migrate` to install the `AOS Short.original_sound_volume` Float
field (default 1). Verify existing rows have the intended default before enabling
new writes; do not blanket-reset zero gains after the feature is in use.
Restart/rebuild the applicable Frappe and video-processing services according
to the environment's deployment procedure. Do not deploy to production without
staging acceptance.

Tests: `bench --site <test-site> run-tests --module aos.tests.test_shorts_audio_volume`;
run the existing Shorts runtime/hardened suites and the video-processing pytest
suite from `infra/video-processing` in its own dependency environment.
The standalone `scripts/verify_shorts_audio_volume.py` checks the exact gain
validation and FFmpeg functions from source with synthetic two-tone fixtures
and no network or production storage. It is not a substitute for the Frappe,
Redis/outbox, callback, migration or end-to-end integration suites.

## Selected Sound trimming (Video and Photo)

`create_short` and `update_short` accept `sound_start_ms` and `sound_end_ms`
as a pair of integer millisecond offsets in the selected Sound. Start is
inclusive and end is exclusive. An explicit range must satisfy
`0 <= start < end <= Sound duration` and the 600000 ms Sound ceiling.
Both fields must be supplied together; `0, 0` clears an existing range.
Omitting both preserves timing for the same Sound; replacing/removing the
Sound resets timing unless a range is supplied for the replacement. A range
requires an available, reusable selected Sound with known duration (except
reset, which requires only an available Sound). Original video audio is not
trimmed. The existing Video-only volume API is unchanged.

Example: `{"sound_id":"<sound_id>","sound_start_ms":5000,"sound_end_ms":15000}`.
The relation stores `start_ms=5000` and `duration_ms=10000`; all Short
projections with a Sound expose `sound.start_ms`, `sound.duration_ms`, and
`sound.end_ms` (0 when no explicit range). No schema migration is needed.

Video trim changes follow the existing Draft/Failed audio policy and invalidate
the processing generation; the worker plays the selected range once from the
start of the output, pads silence if it ends before the video, and cuts it at
the video endpoint if longer. Untrimmed Sounds retain looping behavior. Photo
Shorts remain image carousels: the client seeks to the start, stops at the end,
and honors the same one-pass explicit segment policy without video processing.
Photo audio edits follow the existing Sound-change moderation lifecycle.

Deploy the updated Frappe API and video-processing workers together after
reconciling active jobs. Exercise the trim validation, draft update, Sound
relation, worker filter and synthetic audio verification tests before staging
acceptance.

### Branded downloadable Video Shorts

The private `Download` worker uses the already-mixed canonical playback MP4.
It overlays the bundled full-colour AOS logo and public `@username` (display
name fallback, then `AOS Creator`) at a resolution-relative margin, alternating
top-left and bottom-right every five seconds with 0.2-second fades. A silent
2.4-second black closing card includes the logo and a search-style creator
label. Portrait and landscape dimensions are retained for normal even-sized
square-pixel playback inputs; odd dimensions are padded by one pixel. Download
renditions use H.264/AAC at 30 fps. The content audio is not remixed. The feed,
Short duration, moderation and Photo Short download behavior are unchanged.

Only the cached private rendition changes: new objects use the `brand-v2`
path segment. A request for an earlier rendition queues a replacement using
the existing Download job/outbox flow and retains the current attachment until
replacement succeeds. Existing signed URL grants expire normally; already
saved copies cannot be changed. Creator attribution is captured when the job
is dispatched; cached results retain that attribution until regenerated.
No public endpoint, client request field, or DocType schema change is needed.
The callback allows up to three extra seconds for Download output only; the
existing maximum content duration remains unchanged.

The worker renders untrusted creator labels into raster assets, rather than
passing text into FFmpeg filter syntax. The logo is shipped in the worker
image and the DejaVu font is installed by its Dockerfile. Quiesce download
submissions, drain active Download jobs, and deploy the Frappe backend and
Video Processing API/workers together. Validate private signed grants, stale
cache replacement, portrait/landscape rendering, silent outro, audio trim
preservation and worst-case encode time/storage size on staging before release.

### Device recording formats

Raw Video Shorts inherit the shared Media client video format registry (including MP4/MOV, WebM/MKV, AVI, 3GP/3G2, WMV/ASF, MPEG, transport streams and FLV). Recorder WebM and fragmented MP4 duration verification is handled at the Media boundary, with a packet-timeline fallback when container duration metadata is absent. The companion handles the same fallback during processing and emits H.264/AAC playback using 8-bit 4:2:0 video and even dimensions. Photo Shorts remain ordered still images with independent Sound metadata; additional still-image formats are normalized by Media to canonical WebP. Existing audio volume, Sound trimming, and branded download behaviour is retained. See the Media feature documentation for limits and host prerequisites.

### Exhausted dispatch recovery (Video Processing)

The one-minute scheduled task `aos.tasks.shorts.reconcile_abandoned_video_processing` handles stranded publication, Duet, Stitch and download jobs linked to exhausted Video Processing outbox rows. It observes at most five candidates by default (maximum ten), verifies exact job/outbox/Short correlation, checks the authenticated private companion status endpoint, and verifies actual source object sizes for raw video, selected Sound and reusable playback inputs before replay. It does not run network checks while holding database locks; it locks and rechecks the observed job/outbox state before writing. A competing update is skipped and a later schedule can observe it again.

A historical HTTP rejection (or enqueue failure) with no recorded acceptance, callback, authoritative generation or uncertainty and a current absent companion work/callback observation may receive **one extra dispatch** of the same durable job and idempotency identity. Absence by itself is not proof that historical work never ran. The original attempt count is retained and the ordinary outbox publisher owns dispatch. No new generation, synthetic callback or duplicate publication is created by the reconciler. A server/gateway error or malformed successful dispatch response is an uncertain outcome, not definitive rejection.

If the extra attempt is exhausted and the same absence evidence remains, or a required source is definitively unavailable, the job becomes Failed and releases its active key. Only the current non-download Processing Short may transition to Failed. A stale/deleted Short or a superseded Download job is cancelled without reviving content. Owners can retry publication using `retry_processing` (or explicitly submit a Failed Short, which advances generation). Downloads never change publication state. A subsequent download request can create a fresh rendition after a two-minute failure cooldown; simultaneous requests converge on the current active generation. Existing successful brand-v2 rendition behavior and download grant accounting are unchanged.

If acceptance or callback state is uncertain, preserve correlation and move the outbox to callback-resolvable Manual Review rather than assume failure. The owner projection includes `VIDEO_RECOVERY_REQUIRES_REVIEW` for the current publication; download requests return HTTP 409 `SHORTS_DOWNLOAD_RECOVERY_REQUIRED`. Unavailable observations back off up to the existing reconciliation budget, then require Manual Review. A recently failed download returns HTTP 409 `SHORTS_DOWNLOAD_RETRY_LATER` rather than making polling create unbounded generations. These use the existing API error envelope; no new success response shape or public endpoint is introduced.

Deploy this as a Frappe backend change; synchronize scheduled jobs with the normal migration and restart application workers/scheduler. No new schema fields, FFmpeg changes, companion rebuild, or manual SQL edits are required for this batch. Validate the actual staging recovery results and full CI before production. Historical dead-letter rows that are terminalized remain as audit evidence; do not count them as active jobs or blindly replay them. The deployment contract gate, native attachment delivery and persistent frontend progress are separate follow-up work.

### Batch C: verified native video download delivery

Video `Ready` grants add `delivery: "attachment"` to the existing `type`, `status`, and `url` fields. The URL includes a storage-signed `response-content-disposition` override for a server-generated `AOS-<short-id>.mp4` filename. Do not append or alter signed query parameters. Updated web clients initiate native browser downloads without fetching the MP4 into JavaScript memory. Older clients may continue to use the signed URL and their existing transfer mechanism; Photo download behavior is unchanged.

A current `brand-v2` cached rendition is revalidated for exact private attachment, playback source, type, positive size, storage metadata and ETag when present before a grant. A definitively missing or mismatched object is eligible for regeneration using the existing durable Download job lifecycle; a transient storage or authorization failure is not proof of absence and does not create another job. The old pointer remains until successful replacement. No grant is counted while regeneration is pending. Batch A reconciliation and retry cooldown remain authoritative. A browser navigation is not proof of completed transfer. Validate signed response headers and real native downloads against staging MinIO and the production S3-compatible endpoint; never make the download bucket public.

### Download and owner processing status (Batch D)

The `download_short` Processing response retains `type`, `status` and `processing_job_id` for existing clients and adds optional `processing_state`: `Queued`, `Processing`, `Retry Waiting`, `Recovery Pending` or `Finalizing`. `Processing` means the durable pipeline has accepted/started work, not measured encoder progress. HTTP 409 `SHORTS_DOWNLOAD_RETRY_LATER` is a failed preparation with a two-minute server cooldown; `SHORTS_DOWNLOAD_RECOVERY_REQUIRED` requires operator reconciliation and must not trigger automatic replay by a client. Clients stop polling on these errors, preserve the logical grant key for an explicit retry, and never treat a timeout as a completed or failed transcode. The owner Short projection already exposes authoritative `processing_status`, `lifecycle_status`, and `processing_error`; retry only Failed Shorts through `retry_processing`. No changes to permission checks or grant accounting.

### Batch G: bounded reusable-video composition

Duet normalizes both input video clocks to 30 FPS with zero-based timestamps
before framesync. The output is a 720 x 1280 H.264 portrait canvas with two
aspect-preserving panels, square pixels and a duration bounded by the shorter
validated video stream and configured output limit. Existing creator-only Duet
audio semantics are retained; absent audio is represented by bounded silence.
Stitch accurately seeks the selected source segment and concatenates normalized
video/audio streams with a filter graph, not unsafe absolute concat-demuxer
paths or multiple normalization encodes. Both operations produce stereo 48 kHz
AAC and reuse the canonical composed MP4 directly when no additional audio
mixing or gain adjustment is required. No synthetic silent Sound is published.

Composition uses bounded decoder, filter and encoder thread counts, an explicit
frame/time budget, a duration-derived stage deadline capped by the existing
FFmpeg timeout, and a 90-second no-output-progress watchdog. It drains process
pipes and reaps the child on timeout or error. Logs report measured frame counts
and elapsed time; these are local operational observations, not client-facing
progress percentages. Deterministic composition failures use the existing
terminal work result and authenticated callback; dispatch identities, callback
fences, moderation, HLS, poster, storyboard and download contracts are retained.
Full creator progress, independent source audio and alternate layouts are
follow-up work. New FFmpeg integration tests cover the observed mixed clocks,
VFR/rotation, missing audio, selected Stitch interval, output decoding and
watchdog behavior. See the outbox and workers runbook for candidate-image smoke
and controlled rollout.

### Owner publication status (Batch J)

Use the existing authenticated owner projection via
`GET /api/method/aos.api.v1.shorts.get_short?short_id=SHR-...&publication_status=1`.
The default `get_short` response is unchanged. This optional mode is owner-only
(nonowners and guests receive the standard not-found response), limited to 60
requests per minute per owner, and does not generate media URLs or mutate work.
It returns `id`, `lifecycle_status`, `processing_status`, `moderation_status`,
`stage`, and nullable `progress`. The Short's current publication generation
(not Download) and the matching dispatch generation fence observations.

`stage` distinguishes queue, recovery, validation, source transfer, composition,
classification, audio mixing, playback encoding, HLS encoding, asset upload,
preview generation and finalization. `status_unavailable` means observation
failed or was inconclusive; it does not establish a failed publication. The
Short lifecycle remains authoritative for moderation and publication. The
optional `progress` contains `stage`, `observed_at`, and, only for fresh measured
composition counters, `frames` and `total_frames`. Clients must not interpret
composition percentage as whole-job progress. Missing or stale evidence should
be shown without a percentage. The private companion uses expiring, bounded,
attempt-scoped observations; a failed telemetry write never changes callback or
work ownership. No migration or new public endpoint is needed.

### Reuse composition layouts and framing (Batch O)

The existing `create_side_by_side_draft` and `create_segment_reuse_draft`
POST methods accept three optional fields. They are persisted on the Short,
returned inside its `reuse` object, and forwarded in the signed Video Job
request. Ordinary publications and downloads do not carry these choices.

| Field | Duet | Stitch |
| --- | --- | --- |
| `composition_layout` | `side_by_side`, `top_bottom`, `picture_in_picture`, `reverse_picture_in_picture` | `sequential` |
| `source_framing` | `fit`, `fill`, `blur` | `fit`, `fill`, `blur` |
| `creator_framing` | `fit`, `fill`, `blur` | `fit`, `fill`, `blur` |

Omitted choices retain the original side-by-side or sequential layout and Fit
for both inputs, including already accepted RQ payloads. Layout/framing are
fixed after reuse draft creation; no accepted job is altered or re-dispatched.
The current Web creator selects Blur initially, but the server does not
silently change the framing of older clients. The output is still 720x1280,
30 FPS, square pixels, with the prior duration/audio contract. Fill center-crops
using display aspect ratio; Blur preserves the entire foreground over a
quarter-resolution blurred cover background. PiP uses a 240x426 inset 24px
from the right and bottom. Both frontends must preview those exact regions.
No new public endpoints, arbitrary FFmpeg expressions or remote sources are
accepted. Existing publications are not re-encoded.

Three additive Short DocType fields require `bench --site <site> migrate`.
Quiesce new video submissions and drain work/callback queues before the
coordinated upgrade. Build and verify exact candidate images offline. Stop all
old video workers before changing schema or starting the new API. Verify the
signed Frappe compatibility challenge before starting the new workers. RQ
refuses to start a worker when its database is suspended, so only resume the
suspension after source identity and Frappe compatibility are verified and no
old workers remain. Then start the new workers and check replica alignment.
Do not discard queued work, Redis volumes or saved media.


### Comment reactions and Liked By

Authenticated `like_comment`, `unlike_comment`, `dislike_comment` and `undislike_comment` accept only `comment_id`. Each returns `comment_id`, `liked`, `disliked`, `changed`, `like_count`. Like and Dislike are mutually exclusive; selecting one atomically removes the other. Removing an absent reaction is a no-op and does not remove the opposite reaction. All four mutations share 120 requests/minute per viewer. Both comments and replies support reactions. `list_comments`, `list_comment_replies` and comment creation include the viewer-specific `disliked` boolean (false for guests). The dislike count and identities are private server-side records, never returned by the Shorts client API. No notifications, ranking changes or automated moderation are introduced.

`GET /api/method/aos.api.v1.shorts.list_comment_likes` requires an active authenticated account; accepts `comment_id`, optional `limit` (1–50, default 20) and signed `cursor`. Response: `comment_id`, `like_count`, `items`, `next_cursor`. Items use the same public account and relationship projection as `list_short_likes`. Newest first, creation/name keyset order. Cursor scope binds endpoint, comment and viewer; authorization is rechecked on each page. Blocked or unavailable likers are excluded; aggregate count may exceed visible items. An active target and ancestor chain, visible parent Short and unblocked active comment/thread authors are required. Hidden/deleted comments cannot be reacted to or listed. Historical reaction rows on soft-deleted comments are retained but inaccessible.

Migration: synchronize `AOS Short Comment Dislike` and private `dislike_count`, then install `uq_short_comment_dislike` and `idx_short_comment_like_page` through the existing after-migrate schema installer. Existing Like rows are preserved. Direct Desk write permissions on reaction relation records are replaced by read-only System Manager access; client mutations use the authorized service. Mutations serialize on the root thread, then target and Short; transactional API rollback protects switches. No new dependencies.

### Notification privacy

All existing content-related Shorts notification types use the publication eligibility and audience policy independently of creator preview access. Only eligible active followers are notified on publication; a mention cannot grant access. Both actor and recipient must retain access, and bilateral blocking also applies to Everyone Shorts. Notification Center reads, realtime and push transport recheck authorization. The private notification-delivery companion revalidates each push batch using the signed callback boundary. See [Notifications](../notifications/README.md) for deployment and acceptance requirements. Publication/moderation lifecycle is unchanged in this privacy batch.

## Batch B — background moderation candidate (activation HOLD)

- Site configuration `aos_shorts_background_moderation` is opt-in and must be the JSON boolean `true`. Missing/false values preserve the existing submission gate. Do not enable on public staging or production until the acceptance gates below have been met.
- Successful Photo submission or Video processing transitions to `Published` + `Background Pending` and creates a persistent moderation job/outbox in the same transaction. Existing processing validation is retained. A database/outbox failure rolls back; no remote analysis is awaited.
- An automated allow records `Approved`. An ordinary automated reject/review records `Flagged` without changing publication. Terminal moderation failure records `Error` without changing publication. Existing pre-publication `Pending Review` records retain their old callback behavior. The distinct `Background Pending` value prevents historical inconsistent `Published` + `Pending` rows from acquiring visibility. Disabling the flag stops new opt-in publications; it does not hide existing published pending/flagged/error Shorts or change their callback semantics.
- Desk reviewers filter published Shorts by `Flagged` or `Error`. The built-in `Administrator` receives a durable Frappe Notification Log alert per generation/outcome. The existing permission-protected review context includes moderation job evidence and decision history. Approve, hide/reject, restore and retry require the current `modified` version. Ordinary creators cannot edit, submit or retry admin-hidden/rejected Shorts. Content edits while Flagged/Error are denied pending review. The existing creator delete and audience controls remain available. A manual retry creates a new generation and audit entry.
- Internal flag/error reasons are not exposed to creator clients before human enforcement. Existing public client routes and reaction payloads are unchanged. Existing publication/mention producers use Batch A authorization. Follower fan-out remains capped/synchronous at 500; lifecycle notifications and scalable durable fan-out are later batches.
- Run normal DocType migration to add the three select options and optional audit transition context. No historical Short is automatically republished or sent notifications.

### Activation HOLD

This is a review candidate, not production acceptance. Before enabling the flag outside an isolated synthetic test site: accept Batch A including the upgraded notification companion; define and implement mandatory pre-publication safety and emergency quarantine rules; test real MariaDB transaction and callback races; verify staff alert delivery and review coverage; reconcile CDN/public media revocation; verify client behavior for Published/Pending; verify rollback and recovery, including dead-letter moderation jobs. A routine classifier reject is not itself an emergency quarantine policy. Do not use a code rollback to the old approved-only policy while newly published pending/flagged/error rows exist. Use a forward-compatible rollback plan.

## Batch C — lifecycle notifications

First successful publication (pre-publication or background workflow) requests a creator-only `short_approved` notification through the common publication announcer. Routine moderation approval of an already published Short and manual retry do not repeat it. A terminal publication processing failure, including exhausted retry, missing processing job, source unavailable or terminal reconciliation, requests `short_processing_failed`; intermediate retries and download failures do not. Manual hide/reject and restoration request `short_moderation_action`. Staff review alerts remain in Frappe Notification Log.

Activation of new types is separately HOLD behind `aos_shorts_lifecycle_notifications` (strict boolean, default false). See [Notifications](../notifications/README.md) for privacy, deployment and client compatibility gates. Batch B's background-publication flag and safety gates are unchanged.

## Batch D — engagement notifications

`create_comment` accepts optional `mention_account_ids`, a list (or JSON list using existing request conventions) of at most 20 canonical `ACC-*` account IDs. Resolve each ID before creating the comment; invalid IDs reject the request, repeated IDs are deduplicated. Existing `AOS Short Mention` relation rows store `comment` or `reply` source type. Omission preserves the previous request/response contract. Mention IDs do not grant access; delivery requires current visibility and active, unblocked participants. Client mention selection/rendering is deferred to the frontend integration.

New Comment Like, Repost, Duet and Stitch notification types and exact new comment/reply context are opt-in behind `aos_shorts_engagement_notifications` (default false). A reply Like uses the same notification type as a top-level comment Like. Duet/Stitch notification is emitted at first publication, not draft creation. No new public client method; inventory remains 46. No new schema change in this batch. No historical backfill. See [Notifications](../notifications/README.md) for contracts, privacy rules and activation gates.

## Batch E1 — durable publication fan-out and reaction deduplication

`aos_shorts_durable_fanout` is a strict boolean, default false. When enabled, first publication creates one internal `AOS Short Notification Fanout` checkpoint in the same database transaction, rather than enumerating followers synchronously. The minute scheduler scans eligible follow edges in batches of 50, bounded to 20 batches and a 35-second between-batches budget per run. It uses the existing Social keyset index, with a publication timestamp cutoff (no new-follow backfill), and commits the cursor and per-recipient notification/outbox records together. A failed batch retains its cursor and retries with exponential backoff; eight recorded failures leave a visible Failed checkpoint for staff. Deadlocks roll back the transaction and leave the cursor unchanged. Each recipient is still subject to all Batch A authorization layers. Private/unavailable Shorts cancel outstanding work when observed. Already-delivered pushes cannot be recalled. While the flag is off, existing publication uses the existing capped fan-out and the durable queue is paused. Migration does not backfill historical publications.

New Short Like notifications use a stable Short/actor key and require a current Like relationship for inbox/push visibility. Deduplicated retained Shorts notifications do not recreate delivery jobs after job retention expires. Historical duplicate records are not consolidated; deletion/retention of an inbox record can permit a future notification. Counts are current authorized individual notification counts, not group counts. Aggregation and group-level read/delete/navigation semantics are deferred to a separate design and client acceptance release. No new public endpoint (46 Shorts methods).

Activate only after Batch A privacy/companion acceptance and migration, real MariaDB concurrency/retry tests, and scheduler/load acceptance. Review the internal fan-out DocType and scheduler logs; `retry_failed_fanout(short_id)` is a non-whitelisted recovery helper requiring fan-out read and target Short write permissions, with an explicit caller-owned commit. No automatic retry of a terminal failed checkpoint. The 35-second budget is checked between batches, not a hard per-query timeout. Failed authorization uncertainty known to the producer is retried; denied recipients are skipped. See Notifications documentation for operational limits.

### Batch E2 — grouped engagement notifications

Short Like, Comment Like (including replies), and Repost notifications support an opt-in grouped inbox projection through the existing Notifications APIs. The `aos_shorts_notification_aggregation` site flag defaults off. Individual notification/delivery records remain authoritative, and ordinary notification producers, moderation, reaction state and push delivery are unchanged. See the grouped inbox contract in `docs/features/notifications/README.md` for authorization, pagination, mutation and client activation requirements.
