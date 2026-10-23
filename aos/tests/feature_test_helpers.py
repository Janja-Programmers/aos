from __future__ import annotations

import re
import time
import uuid
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any, Iterator

import frappe
from unittest.mock import patch
from frappe.utils import now_datetime

from aos.api.auth.user_controller import mark_aos_managed_website_user_creation


_MISSING_LOGIN_MANAGER = object()


class AOSFeatureTestMixin:
    """Small DB fixture helpers for feature-level API tests.

    Ordinary fixture builders are deliberately transaction-local: they never
    commit. This means a failed, interrupted, or killed test cannot strand Ads,
    Categories, Sellers, Media, Users, or related rows in the site database.
    ``cleanup_feature_rows`` begins with a rollback and keeps prefix-scoped
    deletion only as defence-in-depth for the small number of tests that
    intentionally exercise real commit boundaries.
    """

    prefix: str
    created_users: list[str]
    created_ad_names: list[str]
    created_short_names: list[str]

    def make_prefix(self, namespace: str = "feature") -> str:
        return f"{namespace}-{uuid.uuid4().hex[:10]}"

    def _track_created(self, bucket: str, value: Any) -> None:
        clean = str(value or "").strip()
        if not clean:
            return
        values = getattr(self, bucket, None)
        if values is None:
            values = []
            setattr(self, bucket, values)
        if clean not in values:
            values.append(clean)

    @contextmanager
    def request_rollback_savepoint(self, label: str = "request") -> Iterator[str]:
        """Isolate a direct API call that may issue ``frappe.db.rollback()``.

        Frappe integration tests execute request handlers inside the same outer
        database transaction as their fixtures. A production handler is correct
        to roll back its whole *request* transaction on failure, but a literal
        full rollback in a direct-call test would also erase the test baseline.
        Model the real request boundary with a nested savepoint instead: no test
        fixture is committed, request mutations are still rolled back, and the
        outer test transaction remains available for assertions and teardown.
        """
        token = "".join(ch if ch.isalnum() else "_" for ch in str(label or "request"))
        save_point = f"aos_test_{token}_{uuid.uuid4().hex[:12]}"
        frappe.db.savepoint(save_point)
        original_rollback = frappe.db.rollback

        def rollback_to_request_boundary(*args, **kwargs):
            # Respect an explicitly requested savepoint from the code under test;
            # only redirect the production no-argument full-request rollback.
            if args or kwargs.get("save_point"):
                return original_rollback(*args, **kwargs)
            return original_rollback(save_point=save_point)

        with patch.object(frappe.db, "rollback", side_effect=rollback_to_request_boundary):
            yield save_point

    @staticmethod
    def _clear_live_ephemeral_state(live_id: str) -> None:
        """Remove Redis hot state for a synthetic Live id.

        Redis is outside MariaDB transactions, so synthetic Live fixtures clear
        all per-live hot counters before use (and again during teardown). Opaque
        Live ids are collision-resistant, but deterministic cleanup still protects
        interrupted/retried test runs from stale external cache state.
        """
        clean = str(live_id or "").strip()
        if not clean:
            return
        try:
            from aos.services.live.ephemeral import (
                clear_comment_state,
                clear_reaction_state,
                clear_view_metrics,
            )

            clear_reaction_state(live_id=clean)
            clear_view_metrics(live_id=clean)
            clear_comment_state(live_id=clean)
        except Exception:
            # Redis is an optional hot-state dependency in many feature tests.
            # A cleanup failure must not mask the database behavior under test.
            pass


    @staticmethod
    def _clear_short_ephemeral_state(short_id: str) -> None:
        """Remove Redis hot state owned by one synthetic Short fixture.

        Shorts metrics/session state lives outside MariaDB transactions.  Tests
        that create Shorts must therefore clear it explicitly before an id can be
        reused and again during teardown.  Keep this best-effort so Redis outages
        do not hide database cleanup failures.
        """
        clean = str(short_id or "").strip()
        if not clean:
            return
        try:
            from aos.services.shorts.hot_metrics import clear_short_hot_state, daily_key

            clear_short_hot_state(clean)
            frappe.cache().delete_value(daily_key(clean))
        except Exception:
            pass

    def make_system_user(self, label: str, *, roles: tuple[str, ...] = ("System Manager",)) -> str:
        """Create a normal enabled System User with explicit role-derived permissions.

        Tests should use this instead of the framework Administrator account when
        they need to exercise Desk/operator authorization.
        """
        email = f"{self.prefix}-{label}@example.com"
        if not frappe.db.exists("User", email):
            user = frappe.get_doc(
                {
                    "doctype": "User",
                    "email": email,
                    "first_name": "Feature",
                    "last_name": label.title(),
                    "enabled": 1,
                    "user_type": "System User",
                    "send_welcome_email": 0,
                }
            )
            # System-user fixtures exercise role/DocType authorization, not
            # Frappe's coarse site-wide User creation throttle. Scope the
            # framework-supported import bypass to this one test fixture insert
            # and restore the exact prior flag even if the insert fails.
            previous_in_import = frappe.flags.get("in_import", False)
            frappe.flags.in_import = True
            try:
                user.insert(ignore_permissions=True)
            finally:
                frappe.flags.in_import = previous_in_import
            if roles:
                user.add_roles(*roles)
            if email not in self.created_users:
                self.created_users.append(email)
        return email

    def make_user(self, label: str, *, enabled: int = 1, with_preference: bool = True) -> str:
        email = f"{self.prefix}-{label}@example.com"
        created_user = not frappe.db.exists("User", email)
        if created_user:
            user = frappe.get_doc(
                {
                    "doctype": "User",
                    "email": email,
                    "first_name": "Feature",
                    "last_name": label.title(),
                    "enabled": enabled,
                    "user_type": "Website User",
                    "send_welcome_email": 0,
                }
            )
            mark_aos_managed_website_user_creation(user)
            user.insert(ignore_permissions=True)

        if not frappe.db.exists("AOS Profile", {"user": email}):
            frappe.get_doc(
                {
                    "doctype": "AOS Profile",
                    "user": email,
                    "display_name": f"Feature {label.title()}",
                    "account_status": "Active",
                }
            ).insert(ignore_permissions=True)

        if with_preference:
            self.ensure_user_preference(email)

        if created_user and email not in self.created_users:
            self.created_users.append(email)

        return email

    def delete_test_user(self, user: str) -> None:
        """Delete a synthetic User without depending on an Auth test's fake manager.

        Frappe User.on_trash() calls ``frappe.local.login_manager.logout`` before
        performing the rest of its framework cleanup. Authentication tests may
        deliberately replace that request-local object with a narrow mock. Keep
        the real User lifecycle, but temporarily supply only the missing logout
        capability and restore the exact prior request-local state afterwards.
        """
        original = getattr(frappe.local, "login_manager", _MISSING_LOGIN_MANAGER)
        # Never invoke an Authentication test's fake/mocked logout during fixture
        # teardown. Some mocks intentionally model only the endpoint call shape
        # (logout()) while Frappe User.on_trash() calls logout(user=...). Supply
        # a teardown-local no-op with the full call shape, run the normal Frappe
        # User lifecycle, then restore the exact previous request-local object.
        frappe.local.login_manager = SimpleNamespace(logout=lambda *args, **kwargs: None)
        try:
            frappe.delete_doc("User", user, ignore_permissions=True, force=True)
        finally:
            if original is _MISSING_LOGIN_MANAGER:
                try:
                    delattr(frappe.local, "login_manager")
                except AttributeError:
                    pass
            else:
                frappe.local.login_manager = original

    def ensure_user_preference(self, user: str):
        if frappe.db.exists("AOS User Preference", {"user": user}):
            return

        country, language, currency = self.preference_defaults()
        frappe.get_doc(
            {
                "doctype": "AOS User Preference",
                "user": user,
                "country": country,
                "language": language,
                "currency": currency,
            }
        ).insert(ignore_permissions=True)

    def preference_defaults(self) -> tuple[str, str, str]:
        from aos.services.localization import (
            validate_country,
            validate_currency,
            validate_language,
        )

        country = self._resolve_test_master(
            doctype="Country",
            configured=frappe.db.get_single_value("AOS Settings", "default_country"),
            preferred=["Kenya", "United States"],
            validator=validate_country,
        )
        language = self._resolve_test_master(
            doctype="Language",
            configured=frappe.db.get_single_value("AOS Settings", "default_language"),
            preferred=["en", "English"],
            validator=validate_language,
        )
        currency = self._resolve_test_master(
            doctype="Currency",
            configured=frappe.db.get_single_value("AOS Settings", "default_currency"),
            preferred=["KES", "USD"],
            validator=validate_currency,
        )
        return country, language, currency

    def configure_test_localization_defaults(self) -> tuple[str, str, str]:
        """Install valid localization defaults for one test and restore later.

        Fresh Frappe sites intentionally do not infer marketplace defaults. Tests
        that exercise bootstrap and locale-bundle behavior must therefore create
        an explicit, reversible fixture instead of depending on a developer's
        site configuration or on whether a core Currency happens to be enabled.
        """

        if not hasattr(self, "_localization_settings_originals"):
            fields = ["default_country", "default_language", "default_currency"]
            if frappe.get_meta("AOS Settings").has_field("base_currency"):
                fields.append("base_currency")
            self._localization_settings_originals = {
                fieldname: frappe.db.get_single_value("AOS Settings", fieldname)
                for fieldname in fields
            }

        try:
            country, language, currency = self.preference_defaults()
            settings = frappe.get_single("AOS Settings")
            settings.reload()
            settings.default_country = country
            settings.default_language = language
            settings.default_currency = currency
            if settings.meta.has_field("base_currency"):
                settings.base_currency = currency
            settings.save(ignore_permissions=True)
            self._clear_localization_test_caches()
            return country, language, currency
        except Exception:
            self.restore_localization_test_state()
            raise

    def restore_localization_test_state(self) -> None:
        originals = getattr(self, "_localization_settings_originals", None)
        if originals:
            for fieldname, value in originals.items():
                frappe.db.set_single_value("AOS Settings", fieldname, value)
            self._localization_settings_originals = None

        master_originals = getattr(self, "_localization_master_originals", None) or {}
        for (doctype, name), enabled in master_originals.items():
            if frappe.db.exists(doctype, name):
                frappe.db.set_value(
                    doctype,
                    name,
                    "enabled",
                    enabled,
                    update_modified=False,
                )
        self._localization_master_originals = {}
        self._clear_localization_test_caches()

    def _resolve_test_master(self, *, doctype: str, configured, preferred: list[str], validator) -> str:
        candidates: list[str] = []
        for value in [configured, *preferred]:
            text = str(value or "").strip()
            if text and text not in candidates:
                candidates.append(text)

        enabled_filter = {"enabled": 1} if frappe.get_meta(doctype).has_field("enabled") else {}
        for value in frappe.get_all(doctype, filters=enabled_filter, pluck="name", limit=0):
            text = str(value or "").strip()
            if text and text not in candidates:
                candidates.append(text)

        for value in candidates:
            resolved, error = validator(value)
            if resolved and not error:
                return str(resolved)

        # A freshly created test site can have all core currencies/languages
        # disabled. Enable one existing row only for the duration of this test.
        if frappe.get_meta(doctype).has_field("enabled"):
            fallback = self.first_existing_value(doctype, preferred) or frappe.db.get_value(
                doctype,
                {},
                "name",
            )
            if fallback:
                key = (doctype, str(fallback))
                originals = getattr(self, "_localization_master_originals", None)
                if originals is None:
                    originals = {}
                    self._localization_master_originals = originals
                originals.setdefault(
                    key,
                    int(frappe.db.get_value(doctype, fallback, "enabled") or 0),
                )
                frappe.db.set_value(
                    doctype,
                    fallback,
                    "enabled",
                    1,
                    update_modified=False,
                )
                self._clear_localization_test_caches()
                resolved, error = validator(fallback)
                if resolved and not error:
                    return str(resolved)

        self.fail(f"No valid enabled {doctype} fixture is available")
        raise AssertionError("unreachable")

    @staticmethod
    def _clear_localization_test_caches() -> None:
        from aos.services.localization import clear_localization_cache
        from aos.utils.aos_settings import clear_aos_settings_cache

        clear_aos_settings_cache()
        clear_localization_cache()

    @staticmethod
    def first_existing_value(doctype: str, names: list[str]) -> str | None:
        for name in names:
            if frappe.db.exists(doctype, name):
                return name
        return None

    def make_category(self) -> str:
        category = f"{self.prefix} Category"
        created = not frappe.db.exists("AOS Category", category)
        if created:
            frappe.get_doc(
                {
                    "doctype": "AOS Category",
                    "category_name": category,
                    "is_active": 1,
                }
            ).insert(ignore_permissions=True)
        if created:
            self._track_created("created_category_names", category)
        return category

    def make_location(self, *, country: str | None = None) -> str:
        country = country or self.preference_defaults()[0]
        location = f"{self.prefix} Location"
        name = frappe.db.get_value("AOS Location", {"country": country, "location": location}, "name")
        created = not bool(name)
        if created:
            doc = frappe.get_doc(
                {
                    "doctype": "AOS Location",
                    "location": location,
                    "country": country,
                    "is_active": 1,
                }
            ).insert(ignore_permissions=True)
            name = doc.name
        if created:
            self._track_created("created_location_names", name)
        return str(name)

    def make_media(
        self,
        *,
        owner: str,
        purpose: str,
        content_type: str = "image/jpeg",
        filename: str = "image.jpg",
        visibility: str | None = None,
        status: str = "Uploaded",
    ):
        from aos.services.media.media_purposes import get_media_purpose

        policy = get_media_purpose(purpose)
        resolved_visibility = visibility or (policy.visibility if policy else "Public")
        media = frappe.get_doc(
            {
                "doctype": "AOS Media Object",
                "owner_user": owner,
                "bucket": "aos-test",
                "object_key": f"tests/{self.prefix}/{uuid.uuid4().hex}/{filename}",
                "original_filename": filename,
                "content_type": content_type,
                "size_bytes": 1024,
                "visibility": resolved_visibility,
                "purpose": purpose,
                "status": status,
            }
        )
        media.insert(ignore_permissions=True)
        self._track_created("created_media_names", media.name)
        return media

    def make_seller(self, user: str):
        existing = frappe.db.get_value("AOS Seller", {"user": user}, "name")
        if existing:
            return frappe.get_doc("AOS Seller", existing)

        seller = frappe.get_doc(
            {
                "doctype": "AOS Seller",
                "user": user,
                "status": "Active",
                "seller_type": "Individual",
            }
        )
        seller.insert(ignore_permissions=True)
        self._track_created("created_seller_names", seller.name)
        return seller

    def make_ad(self, *, seller_user: str, status: str = "Active"):
        country = self.preference_defaults()[0]
        category = self.make_category()
        location = self.make_location(country=country)
        seller = self.make_seller(seller_user)
        image_media = self.make_media(owner=seller_user, purpose="ad_image")

        ad = frappe.get_doc(
            {
                "doctype": "AOS Ad",
                "title": f"{self.prefix} Test Ad",
                "category": category,
                "description": "Feature test ad description",
                "price_type": "Fixed",
                "price": 99,
                "currency": self.preference_defaults()[2],
                "country": country,
                "location": location,
                "seller": seller.name,
                "status": status,
                "images": [
                    {
                        "media": image_media.name,
                        "is_primary": 1,
                        "sort_order": 0,
                    }
                ],
            }
        )
        original_user = frappe.session.user
        try:
            frappe.set_user("Administrator")
            ad.flags.aos_status_action = "import"
            ad.insert(ignore_permissions=True)
        finally:
            frappe.set_user(original_user)

        # Track immutable document identity so teardown remains correct even if
        # the test mutates title, category, status, location, or other fields.
        self._track_created("created_ad_names", ad.name)
        return ad

    def make_conversation(self, user_a: str, user_b: str, *, with_message: bool = False):
        from aos.services.chat.membership import create_membership, direct_key

        key = direct_key(user_a, user_b)
        conv_name = frappe.db.get_value(
            "AOS Conversation",
            {"conversation_type": "direct", "direct_key": key},
            "name",
        )
        if conv_name:
            conv = frappe.get_doc("AOS Conversation", conv_name)
        else:
            conv = frappe.get_doc(
                {
                    "doctype": "AOS Conversation",
                    "conversation_type": "direct",
                    "direct_key": key,
                    "created_by": user_a,
                    "participant_count": 2,
                    "membership_version": 1,
                }
            )
            conv.insert(ignore_permissions=True)
        for user in (user_a, user_b):
            create_membership(
                conversation_id=conv.name, user=user, role="member", added_by=user_a, visible_from=conv.creation
            )
        frappe.db.set_value("AOS Conversation", conv.name, "participant_count", 2, update_modified=False)

        if with_message and not frappe.db.exists("AOS Message", {"conversation": conv.name}):
            frappe.get_doc(
                {
                    "doctype": "AOS Message",
                    "conversation": conv.name,
                    "sender": user_a,
                    "message_type": "text",
                    "content": "Feature test communication",
                    "recipient_count": 1,
                }
            ).insert(ignore_permissions=True)

        return conv

    def make_short(self, *, owner: str):
        media = self.make_media(
            owner=owner,
            purpose="short_video_raw",
            content_type="video/mp4",
            filename="short.mp4",
            visibility="Private",
        )
        short = frappe.get_doc(
            {
                "doctype": "AOS Short",
                "content_type": "Video",
                "raw_video_media": media.name,
                "lifecycle_status": "Published",
                "processing_status": "Ready",
                "moderation_status": "Approved",
                "audience": "everyone",
                "allow_comments": 1,
                "allow_downloads": 0,
                "allow_reuse": 1,
                "allow_side_by_side": 1,
                "allow_segment_reuse": 1,
                "caption": "Feature test short",
                "duration_seconds": 10,
            }
        )
        short.insert(ignore_permissions=True)
        self._track_created("created_short_names", short.name)
        self._clear_short_ephemeral_state(short.name)
        return short

    def make_report_reason(
        self,
        *,
        targets: tuple[str, ...] = ("User", "Ad", "Short", "Review"),
        enabled: bool = True,
        key_suffix: str = "abuse",
    ) -> str:
        base = re.sub(r"[^a-z0-9]+", "_", self.prefix.lower()).strip("_")
        suffix = re.sub(r"[^a-z0-9]+", "_", key_suffix.lower()).strip("_") or "reason"
        reason = f"{base}_{suffix}"[:64]
        created = not frappe.db.exists("AOS Report Reason", reason)
        if created:
            doc = frappe.get_doc(
                {
                    "doctype": "AOS Report Reason",
                    "reason_id": reason,
                    "label": f"{self.prefix} {key_suffix.replace('_', ' ').title()}",
                    "sort_order": 500,
                    "is_enabled": 1 if enabled else 0,
                }
            )
            for target_type in targets:
                doc.append("allowed_targets", {"target_type": target_type})
            doc.insert(ignore_permissions=True)
            self._track_created("created_report_reason_names", reason)
        return reason

    def make_live(self, *, host: str):
        live = frappe.get_doc(
            {
                "doctype": "AOS Live Stream",
                "title": f"{self.prefix} Live",
                "host_user": host,
                "status": "starting",
                "is_active": 0,
            }
        )
        live.insert(ignore_permissions=True)
        live.status = "live"
        live.save(ignore_permissions=True)
        self._track_created("created_live_names", live.name)
        # Redis is outside the test transaction. Start every synthetic Live
        # fixture from clean hot state even though its public id is opaque.
        self._clear_live_ephemeral_state(live.name)
        return live

    def fake_media_doc(self, *, name: str = "MEDIA-00000000000000000000000000000001", purpose: str = "profile_image"):
        return SimpleNamespace(
            name=name,
            purpose=purpose,
            status="Initialized",
            visibility="Public",
            original_filename="avatar.jpg",
            content_type="image/jpeg",
            size_bytes=1024,
            width=None,
            height=None,
            duration_seconds=None,
        )


    def _cleanup_short_rows_with_deadlock_retry(
        self,
        *,
        email_like: str,
        like: str,
        short_names: tuple[str, ...],
        max_attempts: int = 5,
        base_delay_seconds: float = 0.05,
    ) -> None:
        """Delete committed Shorts fixtures without relying on removed fields.

        Ordinary Shorts fixtures are transaction-local.  This compensating path is
        only for tests that intentionally exercise a real commit boundary.  It
        derives the target set from exact tracked Short ids plus synthetic owners,
        then removes every current Shorts relation/job before deleting the Short.
        """
        attempts = max(1, int(max_attempts or 1))
        for attempt in range(attempts):
            try:
                targets = {str(value) for value in short_names if str(value or "").strip()}
                targets.update(
                    str(value)
                    for value in frappe.get_all(
                        "AOS Short", filters={"owner": ["like", email_like]}, pluck="name", limit=0
                    )
                )

                # User-scoped rows may exist even when the Short itself rolled back.
                frappe.db.sql("DELETE FROM `tabAOS Short Comment Like` WHERE user LIKE %s", (email_like,))
                frappe.db.sql("DELETE FROM `tabAOS Short Like` WHERE user LIKE %s", (email_like,))
                frappe.db.sql("DELETE FROM `tabAOS Short Save` WHERE user LIKE %s", (email_like,))
                frappe.db.sql("DELETE FROM `tabAOS Short Repost` WHERE user LIKE %s", (email_like,))
                frappe.db.sql("DELETE FROM `tabAOS Short Feedback` WHERE user LIKE %s", (email_like,))
                frappe.db.sql("DELETE FROM `tabAOS Short View` WHERE user LIKE %s OR session_id LIKE %s", (email_like, like))
                frappe.db.sql("DELETE FROM `tabAOS Short Event` WHERE user LIKE %s OR session_id LIKE %s", (email_like, like))
                frappe.db.sql("DELETE FROM `tabAOS Short Report` WHERE reported_by LIKE %s", (email_like,))
                frappe.db.sql("DELETE FROM `tabAOS Short Mention` WHERE mentioned_by LIKE %s", (email_like,))
                frappe.db.sql("DELETE FROM `tabAOS Short Comment` WHERE user LIKE %s", (email_like,))

                if targets:
                    names = tuple(sorted(targets))
                    # Durable jobs/outbox records first so no committed worker row can
                    # retain or recreate a synthetic Short after teardown.
                    video_jobs = set(
                        frappe.get_all(
                            "AOS Video Processing Job",
                            filters={"short": ["in", names]},
                            pluck="name",
                            limit=0,
                        )
                    ) if frappe.db.exists("DocType", "AOS Video Processing Job") else set()
                    moderation_jobs = set(
                        frappe.get_all(
                            "AOS Moderation Job",
                            filters={"target_doctype": "AOS Short", "target_name": ["in", names]},
                            pluck="name",
                            limit=0,
                        )
                    ) if frappe.db.exists("DocType", "AOS Moderation Job") else set()
                    search_jobs = set(
                        frappe.get_all(
                            "AOS Search Index Job",
                            filters={"target_doctype": "AOS Short", "target_name": ["in", names]},
                            pluck="name",
                            limit=0,
                        )
                    ) if frappe.db.exists("DocType", "AOS Search Index Job") else set()
                    for doctype, job_names in (
                        ("AOS Video Processing Job", video_jobs),
                        ("AOS Moderation Job", moderation_jobs),
                        ("AOS Search Index Job", search_jobs),
                    ):
                        if job_names and frappe.db.exists("DocType", "AOS Transactional Outbox"):
                            frappe.db.sql(
                                "DELETE FROM `tabAOS Transactional Outbox` WHERE job_doctype=%s AND job_name IN %s",
                                (doctype, tuple(job_names)),
                            )
                        if job_names:
                            frappe.db.sql(
                                f"DELETE FROM `tab{doctype}` WHERE name IN %s",
                                (tuple(job_names),),
                            )
                    if frappe.db.exists("DocType", "AOS Transactional Outbox"):
                        frappe.db.sql(
                            "DELETE FROM `tabAOS Transactional Outbox` WHERE aggregate_doctype='AOS Short' AND aggregate_name IN %s",
                            (names,),
                        )

                    comments = tuple(
                        frappe.get_all(
                            "AOS Short Comment", filters={"short": ["in", names]}, pluck="name", limit=0
                        )
                    )
                    if comments:
                        frappe.db.sql("DELETE FROM `tabAOS Short Comment Like` WHERE comment IN %s", (comments,))
                    sounds = tuple(
                        frappe.get_all(
                            "AOS Sound", filters={"created_from_short": ["in", names]}, pluck="name", limit=0
                        )
                    )

                    for table in (
                        "AOS Short Moderation Decision", "AOS Short Metrics Daily",
                        "AOS Short Event", "AOS Short View", "AOS Short Feedback",
                        "AOS Short Repost", "AOS Short Save", "AOS Short Like",
                        "AOS Short Mention", "AOS Short Comment", "AOS Short Sound",
                        "AOS Short Ad", "AOS Short Hashtag", "AOS Short Mode",
                        "AOS Short Photo", "AOS Short Report",
                    ):
                        frappe.db.sql(f"DELETE FROM `tab{table}` WHERE short IN %s", (names,))
                    if sounds:
                        frappe.db.sql("DELETE FROM `tabAOS Sound Favorite` WHERE sound IN %s", (sounds,))
                        frappe.db.sql("DELETE FROM `tabAOS Sound` WHERE name IN %s", (sounds,))
                    frappe.db.sql(
                        "DELETE FROM `tabAOS Media Object` WHERE attached_doctype='AOS Short' AND attached_name IN %s",
                        (names,),
                    )
                    frappe.db.sql("DELETE FROM `tabAOS Short` WHERE name IN %s", (names,))

                frappe.db.commit()
                return
            except frappe.QueryDeadlockError:
                frappe.db.rollback()
                if attempt == attempts - 1:
                    raise
                time.sleep(base_delay_seconds * (2**attempt))
            except Exception:
                frappe.db.rollback()
                raise

    def cleanup_feature_rows(self):
        # Redis is outside the MariaDB transaction. Clear hot state while the
        # in-memory fixture ids are still available, then roll back DB fixtures.
        for live_id in getattr(self, "created_live_names", []):
            self._clear_live_ephemeral_state(live_id)
        for short_id in getattr(self, "created_short_names", []):
            self._clear_short_ephemeral_state(short_id)

        # Primary isolation is transactional. Discard every uncommitted fixture
        # and mutation before doing any compensating cleanup. This is what makes
        # ordinary feature tests crash-safe: if tearDown is never reached, the
        # database connection is still holding only uncommitted test rows.
        frappe.db.rollback()

        like = f"{self.prefix}%"
        email_like = f"{self.prefix}-%@example.com"
        path_like = f"tests/{self.prefix}/%"
        tracked_shorts = tuple(name for name in getattr(self, "created_short_names", []) if name)

        frappe.set_user("Administrator")

        # Durable jobs and their outbox records must disappear before the domain
        # rows they reference. These selectors are scoped to exact tracked Ads
        # and test-owned users, not only mutable display fields.
        tracked_ads = tuple(name for name in getattr(self, "created_ad_names", []) if name)
        for job_doctype, table, user_field in (
            ("AOS Notification Delivery Job", "tabAOS Notification Delivery Job", "user"),
            ("AOS Search Index Job", "tabAOS Search Index Job", "target_owner"),
            ("AOS Moderation Job", "tabAOS Moderation Job", "target_owner"),
        ):
            if not frappe.db.exists("DocType", job_doctype):
                continue
            job_names = set(
                frappe.get_all(job_doctype, filters={user_field: ["like", email_like]}, pluck="name", limit=0)
            )
            if tracked_ads and frappe.get_meta(job_doctype).has_field("target_name"):
                job_names.update(
                    frappe.get_all(job_doctype, filters={"target_name": ["in", tracked_ads]}, pluck="name", limit=0)
                )
            for job_name in job_names:
                if frappe.db.exists("DocType", "AOS Transactional Outbox"):
                    frappe.db.sql(
                        "DELETE FROM `tabAOS Transactional Outbox` WHERE job_doctype=%s AND job_name=%s",
                        (job_doctype, job_name),
                    )
                frappe.db.sql(f"DELETE FROM `{table}` WHERE name=%s", (job_name,))

        # Feature/action rows first.
        frappe.db.sql("DELETE FROM `tabAOS Notification` WHERE user LIKE %s OR actor LIKE %s", (email_like, email_like))
        frappe.db.sql("DELETE FROM `tabAOS Push Token` WHERE user LIKE %s OR device_id LIKE %s OR token LIKE %s", (email_like, like, like))
        frappe.db.sql("DELETE FROM `tabAOS User Activity` WHERE user LIKE %s", (email_like,))
        frappe.db.sql("DELETE FROM `tabAOS Saved Search` WHERE user LIKE %s", (email_like,))
        frappe.db.sql("DELETE FROM `tabAOS User Block` WHERE blocker_user LIKE %s OR blocked_user LIKE %s", (email_like, email_like))
        frappe.db.sql("DELETE FROM `tabAOS User Report` WHERE reported_user LIKE %s OR reported_by LIKE %s", (email_like, email_like))

        # Calls endpoints/tasks intentionally exercise real commit boundaries. A rollback
        # therefore cannot clean every synthetic Call. Resolve test-owned Calls through
        # either the initiator or participant ledger, then remove the ledger before the
        # parent Call so repeated/full-suite runs never strand Call Participant rows.
        if frappe.db.exists("DocType", "AOS Call") and frappe.db.exists("DocType", "AOS Call Participant"):
            call_names = tuple(
                frappe.db.sql(
                    """
                    SELECT DISTINCT c.name
                    FROM `tabAOS Call` c
                    LEFT JOIN `tabAOS Call Participant` p ON p.`call`=c.name
                    WHERE c.initiator LIKE %s OR p.user LIKE %s
                    """,
                    (email_like, email_like),
                    pluck=True,
                )
            )
            if call_names:
                frappe.db.sql("DELETE FROM `tabAOS Call Participant` WHERE `call` IN %s", (call_names,))
                frappe.db.sql("DELETE FROM `tabAOS Call` WHERE name IN %s", (call_names,))

        frappe.db.sql("DELETE FROM `tabAOS Live Message` WHERE user LIKE %s OR content LIKE %s", (email_like, like))
        frappe.db.sql("DELETE FROM `tabAOS Live Stream View` WHERE user LIKE %s OR session_id LIKE %s", (email_like, like))
        frappe.db.sql("DELETE FROM `tabAOS Live Stream` WHERE host_user LIKE %s OR title LIKE %s", (email_like, like))

        chat_conversations = tuple(
            frappe.db.sql(
                "SELECT DISTINCT conversation FROM `tabAOS Conversation Participant` WHERE user LIKE %s",
                (email_like,),
                pluck=True,
            )
        ) if frappe.db.exists("DocType", "AOS Conversation Participant") else ()
        if chat_conversations:
            chat_messages = tuple(
                frappe.db.sql(
                    "SELECT name FROM `tabAOS Message` WHERE conversation IN %s",
                    (chat_conversations,),
                    pluck=True,
                )
            )
            if chat_messages:
                frappe.db.sql("DELETE FROM `tabAOS Content Translation` WHERE content_type=%s AND content_id IN %s", ("chat_message", chat_messages))
                frappe.db.sql("DELETE FROM `tabAOS Message User State` WHERE message IN %s", (chat_messages,))
                frappe.db.sql("DELETE FROM `tabAOS Message Attachment` WHERE message IN %s", (chat_messages,))
                frappe.db.sql("DELETE FROM `tabAOS Message Reaction` WHERE message IN %s", (chat_messages,))
                frappe.db.sql("DELETE FROM `tabAOS Message Star` WHERE message IN %s", (chat_messages,))
                frappe.db.sql("DELETE FROM `tabAOS Message` WHERE name IN %s", (chat_messages,))
            frappe.db.sql("DELETE FROM `tabAOS Conversation Participant` WHERE conversation IN %s", (chat_conversations,))
            frappe.db.sql("DELETE FROM `tabAOS Conversation` WHERE name IN %s", (chat_conversations,))
        frappe.db.sql("DELETE FROM `tabAOS Chat Lock Credential` WHERE user LIKE %s", (email_like,))

        frappe.db.sql("DELETE FROM `tabAOS Review Reaction` WHERE user LIKE %s", (email_like,))
        frappe.db.sql(
            "DELETE FROM `tabAOS Review Report` WHERE reported_by LIKE %s OR "
            "review IN (SELECT name FROM `tabAOS Review` WHERE reviewer LIKE %s)",
            (email_like, email_like),
        )
        frappe.db.sql("DELETE FROM `tabAOS Review Image` WHERE parent IN (SELECT name FROM `tabAOS Review` WHERE reviewer LIKE %s)", (email_like,))
        frappe.db.sql("DELETE FROM `tabAOS Review` WHERE reviewer LIKE %s OR ad IN (SELECT name FROM `tabAOS Ad` WHERE title LIKE %s)", (email_like, like))

        # Shorts are high-contention tables because media/analytics workers and
        # other feature tests can touch them independently. Release locks acquired
        # by the earlier cleanup phase, then retry this entire idempotent phase on
        # a MariaDB deadlock. A deadlock rolls back the current transaction, so
        # retrying a single DELETE would be incorrect; the whole phase must replay.
        frappe.db.commit()
        self._cleanup_short_rows_with_deadlock_retry(
            email_like=email_like,
            like=like,
            short_names=tracked_shorts,
        )
        self.created_short_names = []

        frappe.db.sql("DELETE FROM `tabAOS Ad Report` WHERE reported_by LIKE %s OR ad IN (SELECT name FROM `tabAOS Ad` WHERE title LIKE %s)", (email_like, like))
        frappe.db.sql("DELETE FROM `tabAOS Wishlist` WHERE user LIKE %s OR ad IN (SELECT name FROM `tabAOS Ad` WHERE title LIKE %s)", (email_like, like))

        # ``make_ad`` records exact immutable Ad names. Delete those fixtures by
        # identity before the prefix-scoped safety sweep so a test that deliberately
        # changes an Ad title cannot strand an Active Ad while its Seller/User,
        # Category, Location, or Media fixtures are removed below. Keep this
        # idempotent because tearDown may run after a partially failed test.
        for ad_name in list(getattr(self, "created_ad_names", [])):
            if not ad_name:
                continue
            frappe.db.sql(
                "DELETE FROM `tabAOS Review Reaction` WHERE review IN "
                "(SELECT name FROM `tabAOS Review` WHERE ad=%s)",
                (ad_name,),
            )
            frappe.db.sql(
                "DELETE FROM `tabAOS Review Report` WHERE review IN "
                "(SELECT name FROM `tabAOS Review` WHERE ad=%s)",
                (ad_name,),
            )
            frappe.db.sql(
                "DELETE FROM `tabAOS Review Image` WHERE parent IN "
                "(SELECT name FROM `tabAOS Review` WHERE ad=%s)",
                (ad_name,),
            )
            frappe.db.sql("DELETE FROM `tabAOS Review` WHERE ad=%s", (ad_name,))
            frappe.db.sql("DELETE FROM `tabAOS Ad Report` WHERE ad=%s", (ad_name,))
            frappe.db.sql("DELETE FROM `tabAOS Wishlist` WHERE ad=%s", (ad_name,))
            frappe.db.sql("DELETE FROM `tabAOS Ad Image` WHERE parent=%s", (ad_name,))
            frappe.db.sql(
                "DELETE FROM `tabAOS Ad Attribute Value` "
                "WHERE parent=%s AND parenttype='AOS Ad'",
                (ad_name,),
            )
            frappe.db.sql("DELETE FROM `tabAOS Ad` WHERE name=%s", (ad_name,))

        self.created_ad_names = []
        frappe.db.sql("DELETE FROM `tabAOS Ad Image` WHERE parent IN (SELECT name FROM `tabAOS Ad` WHERE title LIKE %s)", (like,))
        frappe.db.sql("DELETE FROM `tabAOS Ad` WHERE title LIKE %s", (like,))
        frappe.db.sql(
            "DELETE FROM `tabAOS Seller Operating Hours` WHERE parent IN "
            "(SELECT name FROM `tabAOS Seller` WHERE user LIKE %s)",
            (email_like,),
        )
        for seller_name in list(getattr(self, "created_seller_names", [])):
            frappe.db.sql("DELETE FROM `tabAOS Seller Operating Hours` WHERE parent=%s", (seller_name,))
            frappe.db.sql("DELETE FROM `tabAOS Seller` WHERE name=%s", (seller_name,))
        self.created_seller_names = []
        frappe.db.sql("DELETE FROM `tabAOS Seller` WHERE user LIKE %s", (email_like,))

        # Verification evidence must be removed before private Media/Profile rows.
        frappe.db.sql(
            "DELETE FROM `tabAOS Verification Document` WHERE parent IN "
            "(SELECT name FROM `tabAOS Verification Request` WHERE user LIKE %s)",
            (email_like,),
        )
        frappe.db.sql("DELETE FROM `tabAOS Verification Request` WHERE user LIKE %s", (email_like,))
        if frappe.db.exists("DocType", "AOS Media Processing Job"):
            frappe.db.sql("DELETE FROM `tabAOS Media Processing Job` WHERE owner_user LIKE %s", (email_like,))
        for media_name in list(getattr(self, "created_media_names", [])):
            frappe.db.sql("DELETE FROM `tabAOS Media Object` WHERE name=%s", (media_name,))
        self.created_media_names = []
        frappe.db.sql("DELETE FROM `tabAOS Media Object` WHERE owner_user LIKE %s OR object_key LIKE %s", (email_like, path_like))

        for reason_name in list(getattr(self, "created_report_reason_names", [])):
            frappe.db.sql("DELETE FROM `tabAOS Report Reason Target` WHERE parent=%s", (reason_name,))
            frappe.db.sql("DELETE FROM `tabAOS Report Reason` WHERE name=%s", (reason_name,))
        self.created_report_reason_names = []
        for location_name in list(getattr(self, "created_location_names", [])):
            frappe.db.sql("DELETE FROM `tabAOS Location` WHERE name=%s", (location_name,))
        self.created_location_names = []
        for category_name in list(getattr(self, "created_category_names", [])):
            frappe.db.sql("DELETE FROM `tabAOS Category` WHERE name=%s", (category_name,))
        self.created_category_names = []
        # Prefix-scoped deletes remain as an idempotent safety net for records
        # created directly by a test instead of through these builders.
        reason_rows = frappe.db.sql(
            "SELECT name FROM `tabAOS Report Reason` WHERE label LIKE %s",
            (like,),
            as_dict=True,
        )
        for row in reason_rows:
            frappe.db.sql("DELETE FROM `tabAOS Report Reason Target` WHERE parent=%s", (row.name,))
            frappe.db.sql("DELETE FROM `tabAOS Report Reason` WHERE name=%s", (row.name,))
        frappe.db.sql("DELETE FROM `tabAOS Location` WHERE location LIKE %s", (like,))
        frappe.db.sql("DELETE FROM `tabAOS Category` WHERE category_name LIKE %s", (like,))

        frappe.db.sql("DELETE FROM `tabAOS Auth Identity` WHERE user LIKE %s", (email_like,))
        frappe.db.sql("DELETE FROM `tabAOS Auth Challenge` WHERE user LIKE %s", (email_like,))
        frappe.db.sql("DELETE FROM `tabAOS User Preference` WHERE user LIKE %s", (email_like,))
        frappe.db.sql("DELETE FROM `tabAOS Profile` WHERE user LIKE %s", (email_like,))

        for user in list(getattr(self, "created_users", [])):
            if frappe.db.exists("User", user):
                self.delete_test_user(user)

        self.restore_localization_test_state()
        frappe.db.commit()
