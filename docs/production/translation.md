# AOS Translation — unified backend deployment and operations

## Scope and architecture

Translation is a first-class backend domain (`aos/services/translation`) and **not** a Chat endpoint. Its public namespace is `aos.api.v1.translation`; its cache DocType is `AOS Content Translation`. Original user text is owned and authorized by Ads, Reviews, Shorts, Live, Chat and Profiles. The inference process is a private, self-hosted CTranslate2 MT service with a separate fastText/GlotLID language identifier. Localization remains the *sole* source of preferred target language. Chat permits an optional per-call target/source override; other content does not.

## Model/license gate — required before serving real traffic

The former NLLB-200 checkpoint was non-commercially licensed and is **not used** by this source configuration. The implementation targets **M2M100 418M (MIT)** via CTranslate2 and **GlotLID v3 (Apache-2.0 plus notices)** for source-language identification. Model checkpoint choice is provisional until real-world African-language evaluation, hardware load measurement, dependency/license review and checksum pinning. No model weights ship in the backend ZIP and this implementation was not tested on actual weights.

Authoritative reference model cards:
- https://huggingface.co/facebook/m2m100_418M
- https://huggingface.co/cis-lmu/glotlid
- Conversion guide: https://github.com/OpenNMT/CTranslate2/blob/master/docs/guides/transformers.md

### Prepare weights outside the container

On an **approved build machine** with licensed/vetted model assets, download `facebook/m2m100_418M` at a pinned Git revision and run the official converter:

```bash
# Example ONLY: use your pinned local checkpoint path, not the unpinned Hub name.
ct2-transformers-converter \
    --model /srv/models/m2m100-source \
    --output_dir /srv/models/m2m100-418m-ct2 \
    --quantization int8 \
    --copy_files tokenizer_config.json special_tokens_map.json vocab.json sentencepiece.bpe.model
```

Confirm the files actually present in the selected checkpoint before passing `--copy_files`; copied M2M100 tokenizer files must be loadable with `AutoTokenizer.from_pretrained(output_dir, local_files_only=True)`. Keep an immutable revision and SHA-256 inventory of model and tokenizer assets. Convert with verified CTranslate2/Transformers versions only. Mount the **GlotLID v3** `model_v3.bin` (or verifiably matching `model.bin`) as `./models/glotlid-v3/model.bin`. Preserve its LICENSE and NOTICE files.

Set `TRANSLATION_MODEL_BUILD` to a stable name incorporating checkpoint SHA/revision, quantization, tokenizer and text/LID pipeline versions (e.g. `m2m100-418m@<gitsha>-ct2int8-glotlidv3-textv1`). Never silently change weights behind the same build key. The default intentionally leaves this blank; `/ready` will not claim production readiness until explicitly configured.

### Environment and deployment

- `TRANSLATION_MODEL_HOST_PATH`: local converted M2M100 checkpoint directory.
- `TRANSLATION_LID_MODEL_HOST_PATH`: approved local GlotLID checkpoint directory.
- `TRANSLATION_MODEL_BUILD`: immutable calibrated build identity; mandatory.
- `TRANSLATION_INTERNAL_TOKEN`: required strong shared secret in Frappe and Docker; service binds to loopback by default.
- `TRANSLATION_MAX_CHARS=5000` maximum per item; model token budget is independently configured.
- `TRANSLATION_LID_MIN_CONFIDENCE=0.80` initial **uncalibrated** abstention threshold. Calibrate with regional/language datasets.
- `TRANSLATION_MEMORY_LIMIT`/`TRANSLATION_CPU_LIMIT`: set only after actual model+LID concurrency benchmarking. GlotLID v3 has a substantial memory footprint; default limits are not validated.

**Dependency lock status:** `infra/translation/requirements.lock` was generated for the old runtime. The implementation adds pinned `fasttext==0.9.3` in the Docker build/requirements manifest, but the dependency hash lock **could not be regenerated in this offline workspace**. Regenerate and commit a complete `uv`-produced hash lock (`ci/update-locks.sh`) before deployment; then remove the temporary separate pip install layer. Do not treat the current container image as a production-reproducible artifact until the lock is refreshed and Docker builds successfully on the target CPU/OS/Python version.

### Migrate schema

Run the normal Frappe `bench --site <site> migrate` after backing up the staging database. The after-model-sync patches install `uniq_translation_key` / lookup indexes, then drop the obsolete `AOS Message Translation` DocType. This is a **destructive pre-production migration**; old cached translations are intentionally not preserved. Backend deploy and API client updates must be coordinated: the old `aos.api.v1.chat.translate_message` endpoint has been removed.

### Public endpoints

| Method | Frappe method | Purpose |
|---|---|---|
| POST | `aos.api.v1.translation.translate_content` | Translate authorized kind/ID/field; returns PENDING (HTTP 202), READY or ORIGINAL |
| POST | `aos.api.v1.translation.translate_batch` | Max 20 individually authorized requests with per-item results |
| GET | `aos.api.v1.translation.get_translation_status` | Poll by opaque translation ID; performs current authorization and source-hash check |
| GET | `aos.api.v1.translation.get_translation_languages` | Provider/Localization supported-language intersection |

Example request:

```json
{"content_type":"short_comment","content_id":"COMMENT-ID","field":"comment"}
```

Chat may also supply `target_language` or `source_language` (source correction). When Chat lock is enabled, send `access_context: {"lock_token":"..."}` for both the translation request and subsequent status polls. The lock token is **not** sent to workers or persisted. The Frappe enqueued job runs after the request transaction commits; workers repeat source access/version checks and save only a model-build-matched result. Permissions always recheck during status reads, including cached reads.

Supported registry keys: `ad.title`, `ad.description`, `ad_attribute_value.value_text` (free text only), `review.title`, `review.comment`, `short.caption`, `short_comment.comment`, `live_stream.title`, `live_message.content`, `chat_message.content`, `profile.bio`. Unsupported or invisible content returns a non-disclosing not-found/validation response; `source_language` ambiguity is surfaced rather than assuming English. Current M2M100 registry intentionally excludes Chinese-script variants because a separate quality-approved script routing policy is required.

### Operational checks

1. Run `pytest -q infra/translation/tests/` and Frappe bench domain permission tests on staging.
2. Confirm `/health` 200 and `/ready` 200 with `model_loaded=true` **and** `lid_loaded=true` before accepting traffic.
3. Exercise authorized and unauthorized translations in **each domain**, then modify/delete/moderate a source during inference and verify no stale/private result leaks.
4. Verify account purge clears stored profile-biography translations; Frappe source deletes call cache-purge hooks. SQL bulk deletion does **not** trigger Frappe on_trash hooks and must invoke explicit purge/reconciliation.
5. Benchmark inference memory, latency, Frappe queue throughput, cache hit ratio and mixed-language quality on real staging hardware. Test Long Text segmentation, URLs, mentions and RTL/mixed-script content before launch.
6. Status PENDING jobs older than ten minutes are marked FAILED by the maintenance sweep; FAILED rows are retryable after a two-minute cooldown, and ephemeral Live caches expire after seven days.

### Known unverified gates

Real model correctness/quality, tokenizer copy compatibility, complete hashed dependency lock, live Frappe migration, full cross-domain permission matrix, rate-limit saturation, and CPU/MariaDB/Redis queue-load integration were **not tested in the offline source-editing environment**. Do not equate source validation with staging acceptance.
