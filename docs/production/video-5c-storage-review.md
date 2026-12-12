# VIDEO-5C companion S3 migration — review candidate

Production uses Hetzner Object Storage, not a MinIO storage server. The companion
services use Boto3 1.43.18 / Botocore 1.43.18, matching the Maps operator pin.
Frappe Media already uses the canonical host[:port] contract; its accepted
adapter, presigning, multipart lifecycle and live APP-01 runtime are unchanged.

Both companion services consume AOS_OBJECT_STORAGE_ENDPOINT (host[:port], not
a URL), AOS_OBJECT_STORAGE_SECURE, AOS_OBJECT_STORAGE_REGION, and
AOS_OBJECT_STORAGE_PATH_STYLE. Production uses fsn1.your-objectstorage.com,
true, fsn1, false. Production credential injection uses the absolute
AOS_OBJECT_STORAGE_ACCESS_KEY_FILE and AOS_OBJECT_STORAGE_SECRET_KEY_FILE paths
to owner-only regular files mounted read-only. Do not set inline credentials in
production. Do not deploy production via the local/shared staging compose
topology. No live bucket policy changes or credential delivery in this PR.

The storage_client.py implementation is identical across the two isolated build
contexts. Keep them in sync. Staging compose explicitly provides its local S3
endpoint and non-production test credentials; the SDK no longer falls back to
minio:9000 from code. Reconcile staging credential scope before rollout.

## Release gates (not yet complete)

1. Regenerate the four affected hashed runtime/test locks with the repository's
   Python 3.14.6 / uv 0.13.4 lock process and security floors. Review the lock
   diff; never disable --require-hashes. Until then this PR is review-only.
2. Run both service suites, lint, dependency and vulnerability audits, builds,
   and container smoke checks. Verify all existing job/callback contracts.
3. Prove native Hetzner read/write/HEAD and multipart behavior with synthetic
   fixtures; no permission changes. Validate explicit denial of other prefixes,
   listing and deletion. Admin/app custody cleans exact test objects.
4. Moderation reads Ad image/video references outside the existing Shorts/Sounds
   VIDEO policy. Keep this separate from SDK compatibility; do not grant blanket
   reads or deploy moderation with administrator/app credentials. Reconcile
   actual Media purposes and obtain separate approval for necessary access.
5. Do not rebuild or deploy production images or transfer credentials before
   accepted lock/CI/source-review evidence. PRODUCTION=HOLD.
