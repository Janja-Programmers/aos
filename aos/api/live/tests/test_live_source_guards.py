from __future__ import annotations

import json
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]
LIVE_SCOPE = (
    ROOT / "aos/api/live",
    ROOT / "aos/api/v1/live",
    ROOT / "aos/services/live",
)


def _source(path: str) -> str:
    return (ROOT / path).read_text(encoding="utf-8")


class TestLiveSourceGuards(unittest.TestCase):
    def test_public_v1_surface_is_complete_and_thin(self):
        source = _source("aos/api/v1/live/__init__.py")
        endpoints = re.findall(r"^def ([a-z_]+)\(\*\*kwargs\):", source, flags=re.MULTILINE)
        self.assertEqual(len(endpoints), 24)
        self.assertEqual(len(endpoints), len(set(endpoints)))
        self.assertIn("_client_kwargs(kwargs)", source)
        self.assertIn("run_live_api(", source)

    def test_no_internal_commit_in_live_domain(self):
        violations: list[str] = []
        paths = []
        for root in LIVE_SCOPE:
            paths.extend(root.rglob("*.py"))
        paths.extend(
            [
                ROOT / "aos/tasks/live.py",
                ROOT / "aos/patches/v1_0/install_live_indexes.py",
                ROOT / "aos/patches/v1_0/install_live_runtime_indexes.py",
                ROOT / "aos/services/livekit/admin.py",
                ROOT / "aos/services/livekit_service.py",
            ]
        )
        for path in paths:
            if "tests" in path.parts:
                continue
            if "frappe.db.commit(" in path.read_text(encoding="utf-8"):
                violations.append(str(path.relative_to(ROOT)))
        self.assertEqual(violations, [])

    def test_external_room_calls_are_shared_and_background_isolated(self):
        admin = _source("aos/services/livekit/admin.py")
        tasks = _source("aos/tasks/live.py")
        live_api = _source("aos/api/live/live.py")
        calls = _source("aos/services/calls/livekit.py")
        reconciliation = _source("aos/services/calls/reconciliation.py")
        self.assertIn("asyncio.wait_for", admin)
        self.assertIn("ADMIN_RETRY_ATTEMPTS", admin)
        self.assertIn("LiveKitService.get_admin_url()", admin)
        self.assertNotIn("LiveKitService.get_ws_url()", admin)
        self.assertIn("remove_participant", admin)
        self.assertIn("from aos.services.livekit.admin import", tasks)
        self.assertIn("from aos.services.livekit.admin import delete_room", calls)
        self.assertIn("from aos.services.livekit.admin import list_participants", reconciliation)
        self.assertIn("enqueue_after_commit=True", live_api)
        self.assertIn("cleanup_live_room", tasks)
        self.assertIn("reconcile_live_state", tasks)

    def test_livekit_public_and_admin_endpoints_are_separated(self):
        config = _source("aos/utils/aos_config.py")
        service = _source("aos/services/livekit_service.py")
        admin = _source("aos/services/livekit/admin.py")
        env_example = _source(".env.example")
        production = _source("aos/utils/production_config.py")
        health = _source("aos/utils/operational_health.py")

        self.assertIn("admin_endpoint: str", config)
        self.assertIn('"LIVEKIT_ADMIN_ENDPOINT"', config)
        self.assertIn('default="http://127.0.0.1:7880"', config)
        self.assertIn("def get_admin_url", service)
        self.assertIn("LiveKitService.get_admin_url()", admin)
        self.assertIn("LIVEKIT_ADMIN_ENDPOINT=http://127.0.0.1:7880", env_example)
        self.assertIn("LiveKit admin and public endpoints must be separate", production)
        self.assertIn('"LIVEKIT_ADMIN_ENDPOINT", "http://127.0.0.1:7880"', health)

    def test_live_activation_requires_confirmed_room_and_issues_no_starting_token(self):
        live_api = _source("aos/api/live/live.py")
        tasks = _source("aos/tasks/live.py")
        stream = _source("aos/aos/doctype/aos_live_stream/aos_live_stream.py")
        start = live_api.split("def start_live_impl", 1)[1].split("# JOIN LIVE", 1)[0]
        self.assertIn("live.status = STARTING_STATUS", start)
        self.assertIn('"session": None', start)
        self.assertIn('aos.tasks.live.activate_live_room', start)
        activate = tasks.split("def activate_live_room", 1)[1].split("def ensure_live_room", 1)[0]
        self.assertLess(activate.index("ensure_room(row.room_name)"), activate.index("live.status = STATUS_LIVE"))
        self.assertIn("_mark_start_failed", activate)
        self.assertIn("STARTING_STATUS", stream)
        self.assertIn("FAILED_STATUS", stream)
        self.assertIn("self.status != STARTING_STATUS", stream)

    def test_live_ids_are_opaque_and_multi_node_safe(self):
        schema = json.loads(_source("aos/aos/doctype/aos_live_stream/aos_live_stream.json"))
        controller = _source("aos/aos/doctype/aos_live_stream/aos_live_stream.py")
        validation = _source("aos/services/live/validation.py")
        self.assertFalse(schema.get("autoname"))
        self.assertNotIn("naming_series", schema.get("field_order", []))
        self.assertIn('new_prefixed_name("LIVE")', controller)
        self.assertIn(r'^LIVE-[0-9a-f]{32}$', validation)

    def test_livekit_identity_and_grants_do_not_embed_private_user_values(self):
        identity = _source("aos/services/live/livekit.py")
        service = _source("aos/services/livekit_service.py")
        self.assertIn("hmac.new", identity)
        self.assertNotIn("email", identity.lower())
        self.assertNotIn('f"aos:{role}:{user}', identity)
        viewer_block = service.split("LIVE_ROLE_VIEWER:", 1)[1].split("},", 1)[0]
        self.assertIn('"can_publish": False', viewer_block)
        self.assertIn('"can_publish_data": False', viewer_block)


    def test_live_supports_five_simultaneous_cohosts_with_multi_guest_payload(self):
        constants = _source("aos/api/live/constants.py")
        serializers = _source("aos/api/live/serializers.py")
        cohost = _source("aos/api/live/cohost.py")
        controller = _source("aos/aos/doctype/aos_live_cohost/aos_live_cohost.py")

        self.assertIn("LIVE_COHOST_MAX_ACTIVE_SLOTS = 5", constants)
        self.assertIn('"active_cohosts": active_cohosts', serializers)
        self.assertIn('"active_cohost_count": len(active_cohosts)', serializers)
        self.assertIn('"has_active_cohosts": bool(active_cohosts)', serializers)
        self.assertIn('"cohost_slots": {', serializers)
        self.assertIn("preload_live_cohost_state", serializers)
        self.assertIn("serialize_live_cohosts(active_rows", serializers)
        self.assertNotIn('"active_cohost": active_cohost', serializers)
        self.assertIn("FOR UPDATE", cohost)
        self.assertIn("LIVE_COHOST_MAX_ACTIVE_SLOTS", controller)

    def test_host_cohost_invite_resolves_opaque_identity_server_side(self):
        endpoints = _source("aos/services/live/endpoints.py")
        cohost = _source("aos/api/live/cohost.py")
        self.assertIn('"livekit_identity"', endpoints)
        self.assertIn("LIVEKIT_PARTICIPANT_ID_RE", endpoints)
        self.assertIn("_get_active_invite_candidate_by_identity", cohost)
        self.assertIn("_lock_and_revalidate_invite_candidate_view", cohost)
        self.assertIn("FOR UPDATE", cohost)
        self.assertIn('host_payload["livekit_identity"]', cohost)
        self.assertIn("candidate_private_payload", cohost)
        invite = cohost.split("def invite_live_cohost_impl", 1)[1].split(
            "# VIEWER REQUESTS CO-HOSTING", 1
        )[0]
        self.assertNotIn('host_payload["session_id"]', invite)

    def test_webhook_is_verified_and_replay_safe(self):
        source = _source("aos/services/live/webhooks.py")
        self.assertIn("WebhookReceiver", source)
        self.assertIn("TokenVerifier", source)
        self.assertIn("event_id", source)
        self.assertIn("is_duplicate_entry_error", source)
        self.assertNotIn("raw_body=", source)

    def test_webhook_watermarks_are_monotonic_and_cannot_resurrect_state(self):
        source = _source("aos/services/live/webhooks.py")
        self.assertIn("get_datetime(event_created_at) <= get_datetime(previous_created_at)", source)
        self.assertIn("get_datetime(event_at) <= joined_floor", source)
        self.assertIn("STATUS_FAILED", source)
        room_finished = source.split("def _finish_room", 1)[1].split("def ", 1)[0]
        self.assertIn("STATUS_STARTING", room_finished)
        self.assertIn("STATUS_FAILED", room_finished)
        self.assertNotIn("live.status = STATUS_LIVE", room_finished)

    def test_realtime_publications_are_after_commit(self):
        source = _source("aos/api/live/realtime.py")
        marker = "frappe.publish_realtime("
        starts = [m.start() for m in re.finditer(re.escape(marker), source)]
        self.assertGreater(len(starts), 0)
        for start in starts:
            snippet = source[start : start + 400]
            self.assertIn("after_commit=True", snippet)



    def test_new_uniqueness_boundaries_are_declared(self):
        paths_and_fields = {
            "aos/aos/doctype/aos_live_stream/aos_live_stream.json": "active_host_key",
            "aos/aos/doctype/aos_live_cohost/aos_live_cohost.json": "active_workflow_key",
            "aos/aos/doctype/aos_live_message/aos_live_message.json": "active_idempotency_key",
        }
        for path, fieldname in paths_and_fields.items():
            with self.subTest(path=path):
                payload = json.loads(_source(path))
                field = next(item for item in payload["fields"] if item.get("fieldname") == fieldname)
                self.assertEqual(field.get("unique"), 1)

    def test_live_token_ttl_is_distinct_and_bounded(self):
        constants = _source("aos/services/live/constants.py")
        settings = _source("aos/utils/aos_settings.py")
        self.assertIn("LIVEKIT_LIVE_TOKEN_TTL_DEFAULT_MINUTES = 15", constants)
        self.assertIn("LIVEKIT_LIVE_TOKEN_TTL_MAX_MINUTES = 30", constants)
        self.assertIn("livekit_live_token_ttl_minutes", settings)

    def test_rate_limit_registry_covers_live_surface_and_signed_webhook(self):
        entries = json.loads(_source("ci/public-endpoint-rate-limits.json"))
        registry = {item["endpoint"]: item for item in entries}
        for endpoint in ("start_live", "send_reaction", "invite_live_cohost", "list_live_cohosts"):
            item = registry[f"aos.api.v1.live.__init__.{endpoint}"]
            self.assertIn(item["policy"], {"baseline_authenticated", "baseline_guest"})
        webhook = registry["aos.api.v1.livekit.__init__.handle_webhook"]
        self.assertEqual(webhook["policy"], "signed_internal_exempt")

    def test_transactional_surface_covers_state_and_token_races(self):
        source = _source("aos/services/live/endpoints.py")
        for endpoint in (
            "start_live",
            "join_live",
            "end_live",
            "get_live_token",
            "get_live_cohost_token",
            "track_join",
            "track_leave",
            "add_live_message",
            "reply_live_message",
            "send_reaction",
        ):
            self.assertIn(f'"{endpoint}"', source)

    def test_savepoint_boundary_preserves_outer_transaction_callbacks(self):
        source = _source("aos/services/live/api.py")
        self.assertIn("_snapshot_callbacks", source)
        self.assertIn("_restore_callbacks", source)
        self.assertIn("_restore_outbox_flag", source)
        self.assertIn("rollback(save_point=savepoint)", source)
        self.assertNotIn("frappe.db.rollback()", source)

    def test_webhook_failure_rolls_back_mutation_and_retries(self):
        service = _source("aos/services/live/webhooks.py")
        endpoint = _source("aos/api/v1/livekit/webhook.py")
        wrapper = _source("aos/api/v1/livekit/__init__.py")
        self.assertIn("return handle_webhook_impl()", wrapper)
        self.assertIn("_snapshot_callbacks", service)
        self.assertIn("_rollback(savepoint", service)
        self.assertIn("LIVE_WEBHOOK_RETRY", service)
        self.assertIn("MAX_WEBHOOK_BYTES", endpoint)
        self.assertIn("request.stream.read(MAX_WEBHOOK_BYTES + 1)", endpoint)
        self.assertNotIn("request.get_data(", endpoint)

    def test_reconciliation_removes_blocked_or_unavailable_connected_viewers(self):
        source = _source("aos/tasks/live.py")
        self.assertIn("tabAOS User Block", source)
        self.assertIn("account_status", source)
        self.assertIn("is_authorized", source)
        self.assertIn("enqueue_view_removal", source)

    def test_account_cleanup_queues_room_participant_removal(self):
        source = _source("aos/services/account_deletion_service.py")
        self.assertIn("enqueue_view_removal", source)
        self.assertIn("enqueue_cohost_removal", source)
        self.assertIn("cleanup_live_room", source)

    def test_live_rate_limit_keys_do_not_embed_raw_private_identifiers(self):
        for relative in (
            "aos/api/live/live.py",
            "aos/api/live/tracking.py",
            "aos/api/live/token.py",
            "aos/api/live/messages.py",
            "aos/api/live/reactions.py",
            "aos/api/live/cohost.py",
        ):
            source = _source(relative)
            self.assertIn("rate_limit_key", source)
            self.assertNotIn("aos:live:", source)

    def test_high_volume_participant_paths_use_shared_lifecycle_locks(self):
        repository = _source("aos/services/live/repository.py")
        social = _source("aos/services/social/repository.py")
        policy = _source("aos/services/live/policy.py")
        self.assertIn("LOCK IN SHARE MODE", repository)
        self.assertIn("def lock_account_pair_shared", social)
        self.assertIn("LOCK IN SHARE MODE", social)
        self.assertIn("lock_account_pair_shared", policy)

        for relative in (
            "aos/api/live/messages.py",
            "aos/api/live/tracking.py",
            "aos/api/live/token.py",
            "aos/api/live/reactions.py",
        ):
            self.assertIn("lock_live_shared", _source(relative), relative)

        live_api = _source("aos/api/live/live.py")
        join = live_api.split("def join_live_impl", 1)[1].split("# END LIVE", 1)[0]
        end = live_api.split("def end_live_impl", 1)[1]
        self.assertIn("lock_live_shared", join)
        self.assertIn("lock_live(live_id)", end)

    def test_shared_live_requests_never_upgrade_to_parent_writes(self):
        tracking = _source("aos/api/live/tracking.py")
        reactions = _source("aos/api/live/reactions.py")
        analytics = _source("aos/services/live_analytics_service.py")

        join = tracking.split("def track_join_impl", 1)[1].split("# TRACK LEAVE", 1)[0]
        self.assertNotIn("sync_view_metrics", join)
        self.assertNotIn('set_value(\n                    "AOS Live Stream"', join)
        self.assertNotIn('set_value(\n                    "AOS Live Stream"', reactions)
        self.assertNotIn("handle_reaction", reactions)

        hot_view = analytics.split("def handle_view_joined", 1)[1].split("def materialize_view_metrics", 1)[0]
        self.assertNotIn("UPDATE `tabAOS Live Stream`", hot_view)
        self.assertNotIn("sync_view_metrics", hot_view)
        self.assertNotIn("frappe.db.count(", hot_view)

    def test_hot_live_state_is_redis_backed_and_fanout_is_coalesced(self):
        ephemeral = _source("aos/services/live/ephemeral.py")
        realtime = _source("aos/api/live/realtime.py")
        tasks = _source("aos/tasks/live.py")
        tracking = _source("aos/api/live/tracking.py")

        self.assertIn("_VIEW_JOIN_LUA", ephemeral)
        self.assertIn("increment_view_metrics", ephemeral)
        self.assertIn("increment_reaction", ephemeral)
        self.assertIn("REACTION_PUBLISH_LIMIT_PER_SECOND", ephemeral)
        # Frappe RedisWrapper pickles hash values and only some wrapper methods
        # apply the site prefix. Hot counters must therefore use explicitly
        # namespaced keys plus raw Redis hash/Lua operations consistently.
        self.assertIn("cache.make_key(_reaction_key(live_id))", ephemeral)
        self.assertIn("cache.make_key(_view_key(live_id))", ephemeral)
        self.assertIn("cache.make_key(_comment_key(live_id))", ephemeral)
        self.assertIn('cache.execute_command("HGETALL", key)', ephemeral)
        self.assertNotIn("cache.hgetall(", ephemeral)
        self.assertNotIn("cache.hget(", ephemeral)
        self.assertNotIn("cache.hset(", ephemeral)
        self.assertIn("cache.make_key(_viewer_count_gate_key(live_id))", realtime)
        self.assertIn("publish_coalesced_viewer_count", realtime)
        self.assertIn("materialize_view_metrics", tasks)
        analytics = _source("aos/services/live_analytics_service.py")
        self.assertNotIn("AOS Live Stream Reaction", ephemeral)
        self.assertNotIn("AOS Live Stream Reaction", analytics)
        obsolete_reaction_dir = ROOT / "aos/aos/doctype/aos_live_stream_reaction"
        obsolete_reaction_sources = (
            "__init__.py",
            "aos_live_stream_reaction.py",
            "aos_live_stream_reaction.json",
            "test_aos_live_stream_reaction.py",
        )
        self.assertFalse(
            any((obsolete_reaction_dir / name).exists() for name in obsolete_reaction_sources),
            "obsolete per-reaction DocType source/schema must not return",
        )
        self.assertNotIn("frappe.new_doc(\n        LIVE_MESSAGE_DOCTYPE", tracking.split("def _create_viewer_joined_message", 1)[1].split("# TRACK JOIN", 1)[0])

    def test_scheduler_does_not_hold_transactions_across_livekit_io(self):
        tasks = _source("aos/tasks/live.py")
        scheduler = tasks.split("def reconcile_live_state", 1)[1].split(
            "def cleanup_live_webhook_events", 1
        )[0]
        self.assertIn("aos.tasks.live.reconcile_active_live", scheduler)
        self.assertIn("aos.tasks.live.activate_live_room", scheduler)
        self.assertIn("aos.tasks.live.cleanup_live_room", scheduler)
        self.assertNotIn("list_participants(", scheduler)
        self.assertNotIn("ensure_room(", scheduler)
        self.assertNotIn("delete_room(", scheduler)
        self.assertNotIn(" FOR UPDATE", scheduler)

    def test_live_end_cleanup_is_bounded_and_recoverable(self):
        live_doc = _source("aos/aos/doctype/aos_live_stream/aos_live_stream.py")
        tasks = _source("aos/tasks/live.py")
        self.assertIn("aos.tasks.live.finalize_ended_live_views", live_doc)
        self.assertNotIn("def _close_active_view_sessions", live_doc)
        finalizer = tasks.split("def finalize_ended_live_views", 1)[1].split("def ", 1)[0]
        self.assertIn("LIMIT 500", finalizer)
        self.assertIn("enqueue_after_commit=True", finalizer)
        self.assertIn("pending_terminal_views", tasks)

    def test_livekit_production_config_is_distributed_bounded_and_turn_ready(self):
        compose = _source("docker-compose.yml")
        env = _source(".env.example")
        livekit = compose.split("  livekit:\n", 1)[1].split("  translation:\n", 1)[0]
        self.assertIn("livekit/livekit-server:v1.13.7", livekit)
        self.assertNotIn("container_name: aos-livekit", livekit)
        self.assertIn("redis:", livekit)
        self.assertIn("LIVEKIT_REDIS_ADDRESS", livekit)
        self.assertIn("tls:\n            enabled: ${LIVEKIT_REDIS_TLS_ENABLED", livekit)
        self.assertIn("udp_port: ${LIVEKIT_UDP_PORT:-7882}", livekit)
        self.assertNotIn("LIVEKIT_UDP_PORT_RANGE", livekit)
        self.assertNotIn("port_range_start", livekit)
        self.assertNotIn("port_range_end", livekit)
        self.assertIn("auto_create: false", livekit)
        self.assertIn("algorithm: twochoice", livekit)
        self.assertIn("LIVEKIT_TURN_UDP_PORT:-3478", livekit)
        self.assertIn("per_user_relay_allocation_limit", livekit)
        self.assertNotIn("LIVEKIT_TURN_DOMAIN", livekit)
        self.assertNotIn("LIVEKIT_TURN_TLS_PORT", livekit)
        self.assertNotIn("LIVEKIT_TURN_CERT_DIR", livekit)
        self.assertNotIn("cert_file: /etc/livekit/tls", livekit)
        self.assertNotIn("key_file: /etc/livekit/tls", livekit)
        self.assertIn("LIVEKIT_REDIS_TLS_ENABLED=false", env)
        self.assertIn("LIVEKIT_UDP_PORT=7882", env)
        self.assertIn("LIVEKIT_TURN_UDP_PORT=3478", env)
        self.assertNotIn("LIVEKIT_TURN_DOMAIN=turn.example.com", env)
        self.assertNotIn("LIVEKIT_TURN_TLS_PORT=5349", env)

    def test_notification_deduplication_is_database_enforced(self):
        payload = json.loads(_source("aos/aos/doctype/aos_notification/aos_notification.json"))
        field = next(item for item in payload["fields"] if item.get("fieldname") == "dedupe_key")
        self.assertEqual(field.get("unique"), 1)
        self.assertTrue(field.get("hidden"))
        source = _source("aos/services/live/notifications.py")
        self.assertIn("sha256", source)
        self.assertIn("dedupe_key", source)
        self.assertIn("frappe.db.exists", source)
        self.assertNotIn("JSON_EXTRACT", source)

    def test_live_cover_accepts_only_canonical_media_identity(self):
        endpoints = _source("aos/services/live/endpoints.py")
        start_spec = endpoints.split('"start_live":', 1)[1].split('"share_live_to_chat"', 1)[0]
        self.assertIn('"live_cover_media"', start_spec)
        self.assertNotIn('"cover_image"', start_spec)
        self.assertNotIn('"media_id"', start_spec)
        media = _source("aos/api/live/media.py")
        self.assertIn('LIVE_COVER_PURPOSE = "live_cover"', media)
        self.assertIn("MediaService().validate_media_for_use", media)
        self.assertIn("service.attach_media", media)

    def test_live_has_one_canonical_current_state_document(self):
        live_docs = sorted((ROOT / "docs/features/live").glob("*.md"))
        self.assertEqual([item.name for item in live_docs], ["README.md"])
        readme = live_docs[0].read_text(encoding="utf-8")
        for heading in (
            "Domain boundaries",
            "Lifecycle",
            "Tokens and permissions",
            "Verified webhooks",
            "Scaling and counters",
            "Infrastructure and networking",
            "Operations and reconciliation",
            "Tests",
        ):
            self.assertIn(heading, readme)


    def test_live_message_delete_helpers_and_scoped_read_limits_are_present(self):
        messages = _source("aos/api/live/messages.py")
        constants = _source("aos/api/live/constants.py")
        for helper in (
            "def _collect_descendant_message_ids",
            "def _soft_delete_messages",
            "def _sync_reply_counts",
        ):
            self.assertIn(helper, messages)
        self.assertIn('rate_limit_key("live", "message", "list", live_id, rate_kind, rate_identity)', messages)
        self.assertIn('rate_limit_key("live", "message", "list", "global", rate_kind, rate_identity)', messages)
        self.assertIn('rate_kind = "user" if current_user else "ip"', messages)
        self.assertIn("LIST_COMMENTS_GLOBAL_LIMIT_PER_MINUTE_PER_IDENTITY", constants)
        self.assertIn('rate_limit_key("live", "message", "add", live_id, "user", user)', messages)
        self.assertIn('rate_limit_key("live", "message", "add", "global", "user", user)', messages)
        self.assertIn('rate_limit_key("live", "message", "reply", live_id, "user", user)', messages)
        self.assertIn('rate_limit_key("live", "message", "reply", "global", "user", user)', messages)
        self.assertIn("ADD_COMMENT_GLOBAL_LIMIT_PER_MINUTE_PER_USER", constants)
        self.assertIn("REPLY_COMMENT_GLOBAL_LIMIT_PER_MINUTE_PER_USER", constants)
        self.assertIn('frappe.get_traceback(),\n            "Delete Live Message Failed"', messages)
        self.assertIn('include_replies = _parse_bool(kwargs.get("include_replies"))', messages)
        self.assertIn('parent_filter_sql = "" if include_replies', messages)
        self.assertIn('def _serialize_messages_with_reply_context', messages)
        self.assertIn('item["reply_to"] = {', messages)
        endpoints = _source("aos/services/live/endpoints.py")
        self.assertIn('"include_replies"', endpoints)


class TestLiveWebhookTransport(unittest.TestCase):
    def setUp(self):
        from importlib.util import module_from_spec, spec_from_file_location
        import sys
        from types import SimpleNamespace
        from unittest.mock import Mock, patch

        self.limit = 131_072
        self.frappe = SimpleNamespace(request=None)
        self.verify = Mock(return_value={"ok": True, "outcome": "room_observed"})
        self.fail = Mock(side_effect=lambda message, **kwargs: kwargs)
        self.ok = Mock(side_effect=lambda message, **kwargs: kwargs)
        modules = {
            "frappe": self.frappe,
            "aos.api.shared.responses": SimpleNamespace(fail=self.fail, ok=self.ok),
            "aos.services.live.webhooks": SimpleNamespace(
                MAX_WEBHOOK_BYTES=self.limit, handle_verified_webhook=self.verify
            ),
        }
        spec = spec_from_file_location(
            "_live_webhook_transport_under_test", ROOT / "aos/api/v1/livekit/webhook.py"
        )
        self.assertIsNotNone(spec)
        module = module_from_spec(spec)
        with patch.dict(sys.modules, modules):
            spec.loader.exec_module(module)
        self.handle = module.handle_webhook_impl

    def request(self, *, cached=None, stream_body=b"", content_length=None, authorization="signed"):
        from types import SimpleNamespace
        from unittest.mock import Mock

        stream = Mock()
        stream.read.return_value = stream_body
        request = SimpleNamespace(
            content_length=content_length,
            stream=stream,
            headers={"Authorization": authorization},
        )
        if cached is not None:
            request._cached_data = cached
        self.frappe.request = request
        return stream

    def test_cached_signed_bytes_are_forwarded_without_reading_consumed_stream(self):
        body = ' { "event": "room_started", "name": "café" }\n'.encode()
        stream = self.request(cached=body, content_length=len(body))
        self.handle()
        stream.read.assert_not_called()
        self.verify.assert_called_once_with(body.decode(), "signed")

    def test_unread_stream_fallback_is_bounded(self):
        body = b'{"event":"room_started"}'
        stream = self.request(stream_body=body)
        self.handle()
        stream.read.assert_called_once_with(self.limit + 1)
        self.verify.assert_called_once_with(body.decode(), "signed")

    def test_empty_cached_body_does_not_fall_back_to_stream(self):
        stream = self.request(cached=b"", stream_body=b"unexpected")
        self.verify.return_value = {"ok": False, "error": "LIVE_WEBHOOK_INVALID"}
        self.assertEqual(self.handle()["http_status"], 401)
        stream.read.assert_not_called()
        self.verify.assert_called_once_with("", "signed")

    def test_oversized_cached_body_is_rejected_before_verification(self):
        stream = self.request(cached=b"x" * (self.limit + 1))
        self.assertEqual(self.handle()["http_status"], 413)
        stream.read.assert_not_called()
        self.verify.assert_not_called()

    def test_oversized_stream_is_rejected_after_bounded_read(self):
        stream = self.request(stream_body=b"x" * (self.limit + 1))
        self.assertEqual(self.handle()["http_status"], 413)
        stream.read.assert_called_once_with(self.limit + 1)
        self.verify.assert_not_called()

    def test_oversized_content_length_rejects_before_body_access(self):
        stream = self.request(cached=b"x", content_length=self.limit + 1)
        self.assertEqual(self.handle()["http_status"], 413)
        stream.read.assert_not_called()
        self.verify.assert_not_called()

    def test_invalid_utf8_is_rejected_without_verification(self):
        stream = self.request(cached=b"\xff")
        self.assertEqual(self.handle()["http_status"], 400)
        stream.read.assert_not_called()
        self.verify.assert_not_called()

    def test_signature_inputs_are_preserved_and_tampering_is_rejected(self):
        import hashlib
        import hmac

        body = b' { "event": "room_started" }\n'
        key = b"synthetic-test-key"
        authorization = hmac.new(key, body, hashlib.sha256).hexdigest()

        def verifier(raw_body, supplied_signature):
            expected = hmac.new(key, raw_body.encode("utf-8"), hashlib.sha256).hexdigest()
            if not hmac.compare_digest(expected, supplied_signature):
                return {"ok": False, "error": "LIVE_WEBHOOK_INVALID"}
            return {"ok": True, "outcome": "room_observed"}

        self.verify.side_effect = verifier
        self.request(cached=body, authorization=authorization)
        self.assertEqual(self.handle()["data"]["outcome"], "room_observed")
        self.request(cached=body.strip(), authorization=authorization)
        self.assertEqual(self.handle()["http_status"], 401)


if __name__ == "__main__":
    unittest.main()
