# Moderation

## Overview
AOS Moderation is an internal safety capability for public/user-generated content. It combines automatic text and visual evidence with a single AOS policy and Frappe Desk human review. It is not a customer-facing product API.

## Ownership
Moderation owns the canonical taxonomy, normalized safety signals, policy version, automatic decision, moderation job/case, provider abstraction, retry/failure state and human-review audit. Ads, Reviews and Shorts remain authoritative for their lifecycle, visibility, ownership and publication state. Media owns stored objects; Video Processing owns video processing; Reports owns user complaints; Notifications owns delivery.

## Internal/Public Surface
Ordinary web/mobile clients do not call Moderation. The companion service is private. The only Frappe callback is `aos.api.internal.moderation.handle_callback`, a timestamped HMAC-authenticated service callback. Staff review uses `aos.api.internal.moderation.review` from Frappe Desk and requires DocType write permission.

**Postman phase: NOT APPLICABLE.**

**Customer-facing web phase: NOT APPLICABLE.**

## Integrated Features
Current automatic consumers are Ads, Reviews and Shorts. Profiles, Sellers and Live do not currently have a hardened moderation lifecycle contract and are therefore not silently wired in. Chat private messages are not indiscriminately scanned. Reports remain a separate complaint domain and can be used as review context/priority without becoming proof of a policy violation. Notifications are emitted only by owning feature services. Activity does not receive internal moderation evidence.

## Canonical Safety Policy
`infra/moderation/app/policy.py` is the single decision policy. Detectors/providers emit evidence; the policy emits `allow`, `reject` or `review`. High-confidence severe violations cannot be averaged away by safe modalities. Missing required evidence or detector failure routes to manual review, never approval. Policy version is `MODERATION_POLICY_VERSION` and defaults to `aos-safety-2026-09-26-v6`.

## Taxonomy
Canonical machine categories are `sexual_explicit`, `pornography`, `nudity`, `weapons`, `violence`, `graphic_violence`, `profanity`, `hate`, `harassment`, `threats`, `self_harm`, `illegal_goods`, `dangerous_content`, `drugs`, `spam`, `scam`, `fraud`, and `other`. Category, severity, confidence and decision are separate concepts.

## Inputs / Modalities
Adapters submit bounded text items plus authoritative Media references. Shorts additionally submits Video Processing poster/storyboard assets. Moderation never accepts arbitrary client URLs. OCR/transcript evidence can be added as text items when hardened owning services produce it; absence of required evidence is not interpreted as safe.

## Text Moderation
`text_detector.py` performs Unicode normalization, basic leetspeak normalization, punctuation/spacing evasion handling and token/phrase boundary matching. It avoids substring matching and records only canonical matched evidence labels, not full user text. This detector is one evidence source; it is not the whole moderation system.

## Image Moderation
The moderation worker reads bounded authoritative MinIO image objects and creates a transient inference derivative in memory: EXIF orientation is normalized, metadata is stripped, the image is converted to RGB, resized to a bounded dimension and JPEG-encoded to a bounded byte budget before Base64 transport. The original hardened Media object remains authoritative and is never replaced by this derivative. This prevents valid multi-megabyte uploads from amplifying internal model requests or tripping the image-search classifier's defensive payload limit. The private HMAC-authenticated OpenCLIP provider returns normalized safety category/confidence/severity signals. AOS Moderation, not OpenCLIP, makes the final decision. Provider unavailability or an image that cannot be safely bounded routes the case to review.

## Video/Audio Moderation
Shorts consumes representative poster/storyboard output from hardened Video Processing. Ads use the verified H.264 MP4 produced by shared Media confirmation. The durable moderation worker samples up to six JPEG frames, independently of publication and separately from the listing-image vision batch. It reads only the canonical storage reference, checks the recorded object size (maximum 200 MiB), probes the real video stream (maximum 300 seconds and 1920×1080 pixels), and extracts bounded frames using fixed local FFmpeg commands, file-only protocols, restricted demuxers, resource limits and timeouts. The actual sampling requests in milliseconds and sampler version are stored in the job's model versions, and video-derived signals are marked `video_frame`. The vision provider must confirm it inspected every frame; missing, invalid, incomplete, oversized or unavailable evidence routes to review rather than allow. The default vision batch limit must accommodate six samples. Very short clips use fewer. No public or persistent storyboard is generated for Ads: staff review the original normalized Ad video, and transient files are removed on ordinary completion or exceptions. A forced worker kill may require temporary-file cleanup. Sampling is representative, not exhaustive frame coverage. Audio and OCR are not analyzed by this change. There is no current real-time Live audiovisual moderation and no current transcription/OCR service contract exposed to Moderation; those limitations are explicit. When a hardened transcript exists it should be supplied as text evidence.

## Multimodal Aggregation
Text and vision signals are combined by the canonical policy. Policy checks each severe signal independently; a high-confidence severe image/video-frame signal rejects even when all text is safe. Borderline evidence produces manual review. Required missing modalities and detector failures also produce review.

## Confidence
Thresholds are centralized by category in `policy.py`; feature modules contain no safety thresholds. Threshold changes require a policy-version change. OpenCLIP scores are relative zero-shot evidence rather than calibrated probabilities. In particular, a low `safe_confidence` does not manufacture an `other` violation: when `safe` remains the top visual class and no unsafe signal crosses policy thresholds, the image is treated as having no positive violation signal. An unsafe-leading class is preserved as real audit evidence, but a near-uniform or near-tie ranking does not itself force review. Under policy v2, unsafe-leading vision uncertainty becomes review-worthy only when the leading score is at least `0.20` and its margin is at least `0.03`; ordinary category-specific review/reject thresholds still apply independently. This prevents tiny zero-shot ranking noise from creating manual-review load while preserving genuinely separated unsafe-leading ambiguity.

## Decision Model
Final moderation decisions are `allow`, `reject`, `review`. Job processing states are `Queued`, `Dispatching`, `Processing`, `Allowed`, `Review Required`, `Rejected`, `Failed`, `Cancelled`; service failure is not rejection and never approval. Decision source is `automatic` or `manual`.

## Manual Review
`AOS Moderation Job` is the Desk case/queue. Review-required cases expose target, owner, content version, policy version, normalized signals, confidence/risk, bounded reasons and retained source items. Staff Approve/Reject actions lock the case row and delegate the actual lifecycle transition to the owning Ads/Reviews/Shorts service.

## Content Versioning
Every job stores `content_fingerprint`, `content_version`, and a unique `evaluation_key` derived from target + fingerprint + policy version. Ads callbacks require the current content revision and moderation generation (jobs created before revision tracking use the exact `modified` version). Reviews use moderation generation. Shorts use revision + moderation generation. Stale work is discarded and deleted targets are never resurrected.

## Policy Versioning
Each evaluation stores the policy version. Frappe rejects a callback whose policy version does not match the requested job. Re-evaluating unchanged content under a new policy produces a distinct logical evaluation key.

## Provider/Model Architecture
Text rules are `aos_text_rules:6`. Vision uses the self-hosted image-search OpenCLIP runtime through an authenticated adapter. Provider output is normalized before policy evaluation. Provider credentials are environment secrets and are excluded from model/job payloads, Desk fields and logs.

## Reports Integration
Report Reason remains the reporter's allegation. Moderation Category is the moderation determination. Report count is not automatic guilt; current Reports does not directly mutate moderation decisions.

## Transactions
Frappe records business state + moderation intent/outbox in short transactions. Network/ML work occurs after commit in companion workers. Callback/manual application uses short row locks/version checks. No model request is performed while holding a Frappe row lock.

## Jobs / Queues
Frappe persists `AOS Moderation Job`, durable outbox dispatches to the private moderation API, and Redis/RQ runs bounded work. Stable evaluation/idempotency identity makes retries safe. Callback delivery is durable and retryable. The queue does not transcode videos or generate playback outputs; it samples the existing normalized Ad rendition for inference.

## Idempotency / Concurrency
`evaluation_key` is unique in MariaDB and `idempotency_key` uses the same stable hash. Duplicate creators converge on the database winner. Callback handling locks the job. Staff review locks the job first. Automatic retries cannot overwrite a completed manual case. Owning feature version/generation checks protect edit-vs-evaluation races.

## HA / Scaling
Correctness uses shared MariaDB, Redis/RQ, object storage and durable outbox state; it does not depend on process-local locks/caches. Worker count can scale horizontally. Input counts/bytes are bounded. Queue backlog never means approval. This architecture is suitable for horizontal scale, but 1M-user capacity is not claimed without load/soak testing and model-throughput sizing.

## Security
Clients cannot submit moderation decisions. Companion requests and callbacks use HMAC authentication and callback timestamps. Media is read only through authoritative stored bucket/object references. Provider hosts are allowlisted in staging/production. Staff decisions require DocType write permission. Secrets and full content are not logged.

## Privacy / Retention
The job stores only the bounded content needed for dispatch plus normalized evidence/audit metadata. Full request/response payload fields were removed. Existing service-job cleanup prunes moderation text/media/context payload fields according to service-job retention settings; minimal decision/audit fields remain. Temporary image bytes exist only in worker memory/provider request scope; Ad video sampling additionally uses a private temporary directory with bounded source and frame sizes.

## Deployment of Ad video evidence

The moderation image now includes FFmpeg/FFprobe and util-linux (`prlimit`). Rebuild and recreate both `moderation-api` and `moderation-worker` after the backend migration, without restarting or clearing `moderation-redis`. Let active jobs drain first. Verify both services and the worker tool paths, then submit a legitimate video Ad and inspect the current-generation `AOS Moderation Job` model versions for `video_evidence`, `video_vision`, and empty `missing_evidence_json` (other detector failures may still require review). Previously completed review-required jobs are not automatically reopened; use the authorized retry workflow. No new site flag is required for evidence generation and the existing background-publication flag is unchanged.

## Operational Health
`/health` reports process liveness. `/ready` requires moderation Redis and, when media inspection is enabled, configured/reachable vision inference readiness. Existing AOS operational health tracks the moderation companion separately from application liveness. Durable lifecycle metrics expose queue/work/callback state; companion metrics expose latency, errors and dependency readiness.

## Data Model
`AOS Moderation Job` is the durable evaluation/case record with opaque hash naming. Important indexed access paths are review queue (`status, creation`), target history (`target_doctype, target_name, creation`) and policy/status (`policy_version, status, creation`). `evaluation_key` is unique.

## Cross-feature Dependencies
Moderation consumes Media, Ads, Reviews, Shorts, Video Processing outputs, transactional outbox, Notifications through owning features, search-index refreshes through owning features, and operational health. It does not own those domains.

## Testing
Pure companion tests cover policy, text evasion/false positives, multimodal precedence, missing evidence and provider failures. Image-search tests mock embedding boundaries rather than live model downloads. Frappe tests cover unique logical evaluations, content-version/stale callbacks, callback policy version, Desk authorization/manual precedence, schema indexes and owning-feature integration. Full acceptance is `bench --site <site> migrate` then `bench --site <site> run-tests --app aos`, plus companion/image-search test suites. Tests must use hardened valid fixtures and transactional cleanup.

## Performance / Scalability
Text/media item counts, text length, source image bytes, decoded pixel count, inference dimensions, per-image inference bytes, aggregate inference bytes, provider timeout, retry count and queue jobs are bounded. Current defaults cap inference derivatives at 1024 px, 768 KiB per image and 4 MiB total per evaluation, while the authoritative Media source remains subject to the owning feature/Media limits. There is no synchronous heavy inference in customer HTTP creation paths. Vision work may be scaled independently by scaling image-search/OpenCLIP workers and moderation workers.

## Caching
No process-local cache is correctness authority. OpenCLIP prompt vectors/model instances are worker-local performance caches only; policy version and durable decisions live in shared state.

## Responsibilities
The moderation domain provides classification normalization, one policy, decisions, cases, human review coordination and auditability; owning domains apply their own state transitions.

## Boundaries
No public moderation inference API exists. Internal callback/staff methods are not a mobile/web contract. Live audiovisual moderation, OCR and speech transcription are not falsely claimed as implemented.

## Architecture
`owning feature -> persistent moderation job/outbox -> private moderation API/RQ -> text + vision evidence -> canonical policy -> signed callback -> owning feature transition / Desk review`.

## Fields
See `AOS Moderation Job`: target identity, source, evaluation key, content fingerprint/version, policy version, processing status, decision/source/reviewer/time, retry/error fields, normalized signals/scores/reasons, model versions, missing evidence, bounded source items and timing fields.

## API
There is no public v1 Moderation API. Internal service callback: `aos.api.internal.moderation.handle_callback`. Internal staff action: `aos.api.internal.moderation.review`.

## Transaction / Concurrency Model
See Transactions and Idempotency / Concurrency above; all authoritative race protection is durable database state/versioning, never Python-local locks.

### Actual automatic consumers

The canonical moderation job schema exposes only the hardened automatic consumers that exist today: `ad`, `review`, and `short`. Profiles, Sellers, Live, private Messages/Chat, and generic Media are not advertised as moderation content kinds unless a real feature-owned adapter and lifecycle are implemented. Reports remain signals/context rather than automatic proof of a violation.

## Semantic text moderation (v13)

Rules are deliberately supplementary. The mandatory semantic provider is the stateless `text-safety` service, backed by the pinned multilingual NLI model `MoritzLaurer/multilingual-MiniLMv2-L6-mnli-xnli` at revision `acf08db83390e23428c560cb578a865b39196993`. Production mounts model files locally and runs with Hugging Face/Transformers offline; runtime correctness never depends on an external model registry.

The provider emits multi-label evidence for the canonical AOS categories. Its hypotheses describe policy-violating meaning (promotion, solicitation, threats, harassment, explicit sexual content, scams, etc.), not mere topic words, so informational discussion is not automatically a violation. `aos_text_rules:6` remains a high-precision supplemental detector for deterministic patterns and obfuscation. Neither detector owns the final decision: `infra/moderation/app/policy.py` remains authoritative.

Because the semantic provider is a zero-shot/NLI evidence source rather than a calibrated probability model, moderate uncorroborated semantic scores are audit-only. Strong semantic evidence can still reject; same-category deterministic or multimodal evidence can lower the review threshold. Explicit prohibited-commerce language (for example firearm sales/solicitation) is handled by high-precision contextual rules and emits correlated canonical evidence such as `weapons` plus `illegal_goods`.

The semantic provider does not apply moderation thresholds. `TEXT_SAFETY_EVIDENCE_FLOOR` (default `0.05`) is only a bounded transport/audit floor so the central policy receives moderate evidence that would previously have been suppressed. High-precision contextual rules cover deterministic solicitations such as pornographic material offered for sale/contact without turning isolated ambiguous words or informational discussion into blanket violations.

Structured values are normalized before semantic inference. Empty JSON containers such as `[]`/`{}`, `null`, whitespace and punctuation-only values are not text evidence. Non-empty JSON string collections are flattened to their user-authored string values rather than classifying JSON syntax. Shorts therefore omit an empty hashtag list entirely and flatten validated non-empty hashtags to natural text (for example `travel beach`). Malformed internal structured text fails closed to review instead of being silently treated as safe. The `text-safety` runtime repeats this filtering defensively so an adapter regression cannot turn serialization syntax into safety evidence.

If semantic text moderation is required and unavailable, text-bearing content is routed to manual review. A provider outage never becomes an automatic allow. The model is a stateless internal inference service and may be replicated independently from moderation workers for HA/throughput.

Provision the pinned model once before starting production services:

```bash
mkdir -p models/multilingual-MiniLMv2-L6-mnli-xnli
docker compose --profile tools run --rm text-safety-model-fetch
```

Then build/start `text-safety`, `moderation-api`, and `moderation-worker`. For production-like scaling, place multiple text-safety replicas behind an internal service/load balancer; do not load the model into every orchestration worker.

## Initial production placement and scale-out (2026-11-11)

**Planned placement (not runtime attestation):** Frappe moderation orchestration is consumed on APP-01/02; the planned VIDEO-AI-01 provides a bounded AI/text-safety execution pool, with asynchronous jobs and retries via QUEUE-01/Redis and authoritative review state in DB-01.

**Initial failure boundary:** Loss of VIDEO-AI-01, QUEUE-01 or provider evidence must not silently allow unsafe content. Single inference host introduces moderation capacity/availability risk; manual Desk approval does not change fail-safe automated policy.

**Scaling triggers and path:** Track pending review age, queue/retry depth, model inference p95, throughput, GPU/CPU/RAM model contention and manual-review queue. Scale isolated inference pools behind internal routing, not by loading models into every Frappe worker or relaxing policy.

**Acceptance evidence:** Prove missing-evidence fail-safe, reviewer permissions, delayed/replayed callbacks, model restart and content-state reconciliation against production-like media load.

The fixed initial procurement is **one existing AX102-1 plus seven planned Hetzner Cloud hosts**; there is no blanket HA or one-million-user capacity claim. See [production architecture and trade-offs](https://github.com/Janja-Programmers/aos/issues/29) and [deployment acceptance gates](https://github.com/Janja-Programmers/aos/issues/57). This section describes a planned placement, not proof of provisioning or authorization to cut over real traffic.
