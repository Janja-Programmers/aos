# Translation clean architecture — backend changes

- New independent Frappe domain `aos.services.translation` (typed content ref, allowlist registry, policy adapters, Localization language resolution, worker orchestration, cache repository, lifecycle hooks, daily sweep).
- Four public Translation API methods: translate single, bounded batch, poll, supported languages. No arbitrary raw-text translation endpoint. Async PENDING jobs use Frappe `enqueue_after_commit`.
- New neutral cache DocType + MariaDB patch. Old `AOS Message Translation`, Chat translation source and endpoint removed; account deletion/purge and Chat tests updated.
- Inference service port 8100: CTranslate2 M2M100 (MIT), optional GlotLID v3 (Apache 2.0 + notices), explicit source detection, immutable build IDs; no default English source, fail-closed readiness.
- Actual model binaries are external artifacts. See `docs/production/translation.md` for unverified model/dependency/bench gates.
- No Flutter/Web integration changes are included in this backend package. Existing old Chat translation clients require migration to the new API.
