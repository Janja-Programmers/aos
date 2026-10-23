"""Post-migration schema invariants for AOS.

Frappe executes one-time application patches and DocType model synchronization
before the ``after_migrate`` hook. Composite/manual indexes that are not
expressible in DocType JSON therefore need an idempotent final reassertion so a
later DocType reload cannot leave a migrated site without production-critical
indexes.
"""
from __future__ import annotations

from collections.abc import Callable

from aos.patches.v1_0 import (
    add_outbox_indexes,
    install_media_indexes,
    install_accounts_indexes,
    install_activity_indexes,
    install_call_indexes,
    install_call_public_indexes,
    install_catalog_indexes,
    install_chat_indexes,
    install_live_indexes,
    install_live_runtime_indexes,
    install_localization_schema,
    install_marketplace_discovery_indexes,
    install_notification_indexes,
    install_review_indexes,
    install_verification_indexes,
    install_wishlist_indexes,
    install_report_indexes,
    install_social_indexes,
    install_shorts_indexes,
    install_translation_indexes,
)
from aos.services.sellers import schema as seller_schema
from aos.services.moderation import schema as moderation_schema


# Current-schema installers are idempotent and safe after every model sync;
# fresh-site deploys have no data-conversion steps.
_SCHEMA_INVARIANT_INSTALLERS: tuple[Callable[[], None], ...] = (
    install_localization_schema.execute,
    add_outbox_indexes.execute,
    install_accounts_indexes.execute,
    install_media_indexes.execute,
    install_verification_indexes.execute,
    seller_schema.execute,
    install_shorts_indexes.execute,
    install_live_indexes.execute,
    install_live_runtime_indexes.execute,
    install_chat_indexes.execute,
    install_call_indexes.execute,
    install_call_public_indexes.execute,
    install_catalog_indexes.execute,
    install_marketplace_discovery_indexes.execute,
    install_wishlist_indexes.execute,
    install_review_indexes.execute,
    install_social_indexes.execute,
    install_report_indexes.execute,
    install_activity_indexes.execute,
    install_notification_indexes.execute,
    install_translation_indexes.execute,
    moderation_schema.execute,
)


def after_migrate() -> None:
    """Reassert current manual schema indexes after every DocType sync."""
    for install in _SCHEMA_INVARIANT_INSTALLERS:
        install()
