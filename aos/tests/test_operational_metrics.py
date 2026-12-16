from __future__ import annotations

import json
import secrets
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from werkzeug.wrappers import Request

import frappe
from frappe.tests.utils import FrappeTestCase

from aos.api.metrics import prometheus
from aos.utils import metrics


class TestOperationalMetrics(FrappeTestCase):
	def setUp(self):
		frappe.local.response = {}
		with metrics._LOCK:
			metrics._REQUESTS.clear()
			metrics._DURATIONS.clear()
			metrics._DURATION_SUM.clear()
			metrics._DURATION_BUCKETS.clear()
			metrics._EXCEPTIONS.clear()
			metrics._RATE_LIMIT_REJECTIONS.clear()
			metrics._CATALOG_EVENTS.clear()

	def _outbox_summary(self):
		services = {
			service: {
				"created_total": 2,
				"dispatched_total": 3,
				"completed_total": 1,
				"failed_total": 1,
				"retried_total": 1,
				"dead_lettered_total": 0,
				"callback_timeouts_total": 1,
				"redispatch_accepted_total": 1,
				"redispatch_skipped_total": 0,
				"redispatch_failure_total": 1,
				"duplicate_active_dispatch_total": 1,
				"callback_replay_total": 1,
				"old_generation_rejection_total": 1,
				"token_mismatch_total": 1,
				"transaction_rollback_total": 1,
				"duration_seconds_sum": 1.25,
				"duration_seconds_count": 1,
			}
			for service in (
				"video_processing",
				"moderation",
				"search_indexing",
				"notification_delivery",
				"analytics_ingestion",
			)
		}
		return {
			"queue_depth": 2,
			"claimed_count": 1,
			"stale_lease_count": 0,
			"callback_overdue_count": 1,
			"oldest_queued_age_seconds": 30,
			"dead_letter_count": 0,
			"by_service": {service: {"Queued": 1} for service in services},
			"lifecycle_by_service": services,
		}

	def _render(self):
		health = {
			"checks": [
				{"name": "frappe_redis", "status": "healthy"},
				{"name": "database", "status": "healthy"},
				{"name": "minio", "status": "healthy"},
				{"name": "livekit_health", "status": "healthy"},
			]
		}
		backup = {
			"ready": True,
			"checks": [
				{
					"name": "latest_backup_artifact",
					"status": "healthy",
					"details": {"latest_backup_age_hours": 1},
				},
				{"name": "offsite_backup_scope", "status": "healthy", "details": {}},
				{"name": "backup_encryption", "status": "healthy", "details": {}},
				{
					"name": "restore_rehearsal",
					"status": "healthy",
					"details": {"restore_rehearsal_age_days": 1},
				},
			],
		}
		config = {"ready": True, "summary": {"errors": 0}}
		with patch(
			"aos.services.transactional_outbox.outbox_monitoring_summary", return_value=self._outbox_summary()
		):
			with patch("aos.utils.operational_health.validate_readiness", return_value=health):
				with patch("aos.utils.backup_metrics_snapshot.load_backup_metrics_snapshot", return_value=backup):
					with patch("aos.utils.production_config.validate_production_config", return_value=config):
						return metrics.render_metrics()

	def test_metric_families_exist_with_low_cardinality_labels(self):
		metrics.record_rate_limit_rejection("sensitive")
		metrics.on_error()
		output = self._render()
		required = {
			"aos_http_requests_total",
			"aos_http_request_duration_seconds",
			"aos_unhandled_exceptions_total",
			"aos_rate_limit_rejections_total",
			"aos_catalog_events_total",
			"aos_maps_events_total",
			"aos_maps_latency_band_total",
			"aos_background_jobs_created_total",
			"aos_background_jobs_dispatched_total",
			"aos_background_jobs_completed_total",
			"aos_background_jobs_failed_total",
			"aos_background_jobs_retried_total",
			"aos_background_jobs_dead_lettered_total",
			"aos_background_callback_timeouts_total",
			"aos_background_redispatch_accepted_total",
			"aos_background_redispatch_skipped_total",
			"aos_background_redispatch_failures_total",
			"aos_background_duplicate_active_dispatch_total",
			"aos_background_callback_replay_total",
			"aos_background_old_generation_callback_rejections_total",
			"aos_background_callback_token_mismatches_total",
			"aos_background_callback_transaction_rollbacks_total",
			"aos_background_queue_depth",
			"aos_background_oldest_queued_job_age_seconds",
			"aos_background_claimed_jobs",
			"aos_background_stale_leases",
			"aos_background_callback_overdue",
			"aos_background_job_duration_seconds",
			"aos_dependency_ready",
			"aos_backup_age_seconds",
			"aos_backup_verification_status",
			"aos_backup_offsite_status",
			"aos_backup_encryption_status",
			"aos_restore_rehearsal_age_seconds",
			"aos_production_readiness_status",
			"aos_missing_required_configuration",
			"aos_disk_free_bytes",
		}
		for name in required:
			self.assertIn(name, output)
		allowed_label_names = {
			"method",
			"surface",
			"status_class",
			"category",
			"event",
			"outcome",
			"policy",
			"service",
			"state",
			"dependency",
			"le",
		}
		for line in output.splitlines():
			if "{" not in line or line.startswith("#"):
				continue
			label_block = line.split("{", 1)[1].split("}", 1)[0]
			for pair in label_block.split(","):
				name, value = pair.split("=", 1)
				if name == "band":
					self.assertTrue(line.startswith("aos_maps_latency_band_total{"))
				elif name == "purpose":
					self.assertIn(line.split("{", 1)[0], {"aos_media_events_total", "aos_media_bytes_total"})
					self.assertIn(value.strip('"'), metrics._ALLOWED_MEDIA_PURPOSES)
				else:
					self.assertIn(name, allowed_label_names)


	def test_dependency_metrics_never_run_deep_operational_health(self):
		readiness = {
			"checks": [
				{"name": "database", "status": "healthy"},
				{"name": "redis_cache", "status": "healthy"},
				{"name": "redis_queue", "status": "healthy"},
			]
		}
		lines: list[str] = []
		with patch("aos.utils.operational_health.validate_readiness", return_value=readiness):
			with patch(
				"aos.utils.operational_health.validate_operational_health",
				side_effect=AssertionError("deep diagnostics must not run on metrics scrape"),
			):
				metrics._safe_dependency_metrics(lines)
		output = "\n".join(lines)
		self.assertIn('dependency="database"', output)
		self.assertIn('dependency="redis"', output)

	def test_metrics_never_include_sensitive_values_or_dynamic_ids(self):
		secret = "super-secret-token@example.com"
		with metrics._LOCK:
			metrics._REQUESTS[("GET", "api", "2xx")] = 1
		output = self._render()
		self.assertNotIn(secret, output)
		self.assertNotIn("user@example.com", output)
		self.assertNotIn("SHR-CCCCCCCCCCCCCCCCCCCC", output)
		self.assertNotIn("/api/method/", output)
		self.assertNotIn("Authorization", output)

	def test_metrics_endpoint_requires_token_or_loopback(self):
		frappe.local.request_ip = "203.0.113.9"
		with patch.dict(
			"os.environ",
			{"AOS_METRICS_TOKEN": "strong-metrics-token-0123456789", "AOS_METRICS_ALLOW_LOOPBACK": "false"},
			clear=False,
		):
			with patch("aos.utils.metrics.frappe.get_request_header", return_value=None):
				denied = prometheus()
		self.assertEqual(denied["error"], "PERMISSION_DENIED")
		self.assertEqual(frappe.local.response.get("http_status_code"), 403)

	def test_metrics_endpoint_returns_openmetrics_for_valid_token(self):
		frappe.local.request_ip = "203.0.113.9"
		token = "strong-metrics-token-0123456789"
		with patch.dict(
			"os.environ", {"AOS_METRICS_TOKEN": token, "AOS_METRICS_ALLOW_LOOPBACK": "false"}, clear=False
		):
			with patch("aos.utils.metrics.frappe.get_request_header", side_effect={"X-AOS-Metrics-Token": token}.get):
				with patch("aos.api.metrics.render_metrics", return_value="# HELP test metric\ntest 1\n"):
					response = prometheus()
		self.assertIsNone(response)
		from frappe.utils.response import build_response

		self.assertEqual(frappe.local.response.get("type"), "download")
		serialized = build_response()
		self.assertEqual(serialized.status_code, 200)
		self.assertEqual(serialized.mimetype, "application/openmetrics-text")
		self.assertEqual(serialized.mimetype_params.get("version"), "1.0.0")
		self.assertEqual(serialized.mimetype_params.get("charset"), "utf-8")
		self.assertEqual(serialized.get_data(), b"# HELP test metric\ntest 1\n")
		self.assertNotIn(token, str(frappe.local.response))

	def test_metrics_header_survives_frappe_guest_authentication(self):
		"""Exercise real Frappe authentication and HTTP response serialization."""
		from frappe.auth import validate_auth
		from frappe.utils.response import build_response

		from aos.api import metrics as endpoints

		credential = secrets.token_hex(32)
		invalid = secrets.token_hex(32)
		methods = (
			("prometheus", "render_metrics"),
			("background_jobs", "render_background_metrics"),
			("backup_readiness", "render_backup_metrics"),
		)
		cases = (
			({}, False),
			({"X-AOS-Metrics-Token": invalid}, False),
			({"X-Forwarded-For": "127.0.0.1", "X-Real-IP": "127.0.0.1"}, False),
			({"X-AOS-Metrics-Token": credential}, True),
		)
		with patch.dict("os.environ", {"AOS_METRICS_TOKEN": credential, "AOS_METRICS_ALLOW_LOOPBACK": "false"}):
			# Isolate unrelated installed-app hooks, not Frappe's authentication gate.
			with patch("frappe.auth.validate_auth_via_hooks"):
				for method, renderer in methods:
					for headers, allowed in cases:
						with self.subTest(method=method, allowed=allowed, header_names=tuple(headers)), ExitStack() as stack:
							request = Request.from_values(path=f"/api/method/aos.api.metrics.{method}", headers=headers)
							stack.enter_context(patch.object(frappe.local, "request", request, create=True))
							stack.enter_context(patch.object(frappe.local, "session", SimpleNamespace(user="Guest")))
							stack.enter_context(patch.object(frappe.local, "response", {}))
							render = stack.enter_context(patch.object(endpoints, renderer, return_value="# EOF\n"))
							validate_auth()
							self.assertEqual(frappe.session.user, "Guest")
							response = getattr(endpoints, method)()
							if allowed:
								render.assert_called_once_with()
								self.assertIsNone(response)
								serialized = build_response()
								self.assertEqual(serialized.status_code, 200)
								self.assertEqual(serialized.mimetype, "application/openmetrics-text")
								self.assertEqual(serialized.mimetype_params.get("version"), "1.0.0")
								self.assertEqual(serialized.mimetype_params.get("charset"), "utf-8")
								self.assertEqual(serialized.get_data(), b"# EOF\n")
							else:
								render.assert_not_called()
								self.assertEqual(response["error"], "PERMISSION_DENIED")
								self.assertEqual(frappe.local.response["http_status_code"], 403)

	def test_redis_aggregation_is_consistent_across_simulated_workers(self):
		class FakeRedis:
			def __init__(self): self.hashes = {}
			def hincrby(self, key, field, amount):
				self.hashes.setdefault(key, {})[field] = int(self.hashes.setdefault(key, {}).get(field, 0)) + int(amount)
			def hincrbyfloat(self, key, field, amount):
				self.hashes.setdefault(key, {})[field] = float(self.hashes.setdefault(key, {}).get(field, 0)) + float(amount)
			def hgetall(self, key):
				raise AssertionError("pickle wrapper must not read numeric metrics")

			def execute_command(self, command, key):
				if command != "HGETALL":
					raise AssertionError(command)
				return {str(k).encode(): str(v).encode() for k, v in self.hashes.get(key, {}).items()}

		redis = FakeRedis()
		with patch.dict("os.environ", {"AOS_ENVIRONMENT": "production", "AOS_METRICS_ALLOW_PROCESS_FALLBACK": "false"}, clear=False):
			with patch("aos.utils.metrics._redis_cache", return_value=redis):
				for _worker in range(2):
					frappe.local.request = SimpleNamespace(path="/api/method/aos.test", method="GET")
					frappe.local.response = {"http_status_code": 200}
					metrics.before_request()
					metrics.after_request()
					with metrics._LOCK:
						metrics._REQUESTS.clear()  # simulate another worker process
				requests, counts, _sums, _buckets, _errors, _limits, ready = metrics._http_snapshot()
		self.assertEqual(ready, 1)
		self.assertEqual(requests[("GET", "api", "2xx")], 2)
		self.assertEqual(counts[("GET", "api")], 2)

	def test_production_does_not_fall_back_to_process_local_counters(self):
		with metrics._LOCK:
			metrics._REQUESTS[("GET", "api", "2xx")] = 99
		with patch.dict("os.environ", {"AOS_ENVIRONMENT": "production"}, clear=False):
			with patch("aos.utils.metrics._redis_cache", side_effect=RuntimeError("redis unavailable")):
				requests, _counts, _sums, _buckets, _errors, _limits, ready = metrics._http_snapshot()
		self.assertEqual(ready, 0)
		self.assertEqual(requests, {})

	def test_raw_metric_hash_reader_preserves_existing_keys_and_numeric_values(self):
		from unittest.mock import Mock

		cache = Mock()
		cache.hgetall.side_effect = AssertionError("pickle wrapper must not be used")
		cache.execute_command.return_value = {b"integer": b"3", b"fraction": b"1.25", b"bad": b"invalid"}
		for key in metrics._REDIS_KEYS.values():
			with self.subTest(key=key):
				self.assertEqual(metrics._read_metric_hash(cache, key), {"integer": 3.0, "fraction": 1.25})
				cache.execute_command.assert_called_with("HGETALL", key)
		cache.hgetall.assert_not_called()
		cache.execute_command.return_value = {}
		self.assertEqual(metrics._read_metric_hash(cache, metrics._REDIS_KEYS["requests"]), {})

	def test_media_metric_purpose_values_are_bounded(self):
		from unittest.mock import Mock

		cache = Mock()
		purpose = next(iter(metrics.MEDIA_PURPOSES))
		hashes = {
			metrics._REDIS_KEYS["media_events"]: {
				f"upload_completed|{purpose}|success": 2,
				"upload_completed|unknown|rejected": 1,
				"upload_completed|unregistered-purpose|success": 99,
			},
			metrics._REDIS_KEYS["media_bytes"]: {purpose: 128, "unregistered-purpose": 999},
		}
		cache.execute_command.side_effect = lambda command, key: hashes.get(key, {})
		lines: list[str] = []
		with patch.object(metrics, "_redis_cache", return_value=cache):
			metrics._safe_media_metrics(lines)
		output = "\n".join(lines)
		self.assertIn(f'purpose="{purpose}"', output)
		self.assertIn('purpose="unknown"', output)
		self.assertNotIn("unregistered-purpose", output)
		self.assertIn(f'aos_media_bytes_total{{purpose="{purpose}"}} 128', output)


class TestBackupMetricsSnapshot(unittest.TestCase):
    def setUp(self):
        from aos.utils import backup_metrics_snapshot as snapshot

        self.snapshot = snapshot
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "private" / "backup-readiness.json"
        patcher = patch.object(snapshot, "_path", return_value=self.path)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.now = 1_800_000_000.0
        clock = patch.object(snapshot.time, "time", side_effect=lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)
        self.report = {"ready": True, "checks": [
            {"name": "latest_backup_artifact", "status": "healthy", "details": {
                "latest_backup_age_hours": 25, "latest_backup_age_seconds": 25 * 3600, "max_backup_age_hours": 26,
                "secret": "never-persist-this"}},
            {"name": "offsite_backup_scope", "status": "healthy", "details": {
                "sync_marker_age_hours": 2, "sync_marker_age_seconds": 2 * 3600, "max_sync_age_hours": 26}},
            {"name": "restore_rehearsal", "status": "healthy", "details": {
                "restore_rehearsal_age_days": 1, "restore_rehearsal_age_seconds": 86400, "max_age_days": 30}},
            {"name": "backup_encryption", "status": "healthy", "details": {}},
        ]}

    def publish(self):
        self.snapshot._write(self.snapshot._project(self.report, self.now))

    def test_snapshot_round_trip_redacted_and_age_advanced(self):
        self.publish()
        self.assertNotIn("never-persist-this", self.path.read_text())
        self.now += 60
        report = self.snapshot.load_backup_metrics_snapshot()
        self.assertTrue(report["ready"])
        self.assertTrue(report["snapshot_ready"])
        self.assertEqual(report["snapshot_age_seconds"], 60)
        self.assertAlmostEqual(report["checks"][0]["details"]["latest_backup_age_hours"], 25 + 1/60)

    def test_underlying_deadline_expires_before_snapshot(self):
        self.publish()
        self.now += 3601
        result = self.snapshot.load_backup_metrics_snapshot()
        self.assertTrue(result["snapshot_ready"])
        self.assertFalse(result["ready"])
        self.assertEqual(result["checks"][0]["status"], "unhealthy")

    def test_offsite_and_rehearsal_deadlines_advance(self):
        self.report["checks"][0]["details"]["latest_backup_age_seconds"] = 0
        self.report["checks"][1]["details"]["sync_marker_age_seconds"] = 25.9 * 3600
        self.report["checks"][2]["details"]["restore_rehearsal_age_seconds"] = 29.99 * 86400
        self.publish()
        self.now += 900
        result = self.snapshot.load_backup_metrics_snapshot()
        checks = {item["name"]: item["status"] for item in result["checks"]}
        self.assertEqual(checks["offsite_backup_scope"], "unhealthy")
        self.assertEqual(checks["restore_rehearsal"], "unhealthy")
        self.assertFalse(result["ready"])

    def test_missing_stale_future_invalid_or_oversized_fail_closed(self):
        self.assertFalse(self.snapshot.load_backup_metrics_snapshot()["snapshot_ready"])
        self.publish()
        self.now += self.snapshot._MAX_AGE_SECONDS + 1
        self.assertFalse(self.snapshot.load_backup_metrics_snapshot()["snapshot_ready"])
        self.publish()
        self.now -= 1
        self.assertFalse(self.snapshot.load_backup_metrics_snapshot()["snapshot_ready"])
        for raw in (b"{", b"x" * 4097, b'{"version":1,"version":1}', b'{"version":true}'):
            self.path.write_bytes(raw)
            self.assertFalse(self.snapshot.load_backup_metrics_snapshot()["snapshot_ready"])

    def test_permissions_symlink_and_nonregular_files_fail_closed(self):
        self.publish()
        self.path.chmod(0o644)
        self.assertFalse(self.snapshot.load_backup_metrics_snapshot()["snapshot_ready"])
        self.path.unlink()
        target = self.path.with_name("other")
        target.write_text("{}")
        self.path.symlink_to(target)
        self.assertFalse(self.snapshot.load_backup_metrics_snapshot()["snapshot_ready"])
        self.path.unlink()
        self.path.mkdir()
        self.assertFalse(self.snapshot.load_backup_metrics_snapshot()["snapshot_ready"])

    def test_incomplete_healthy_report_is_not_healthy_snapshot(self):
        self.report["checks"].pop()
        self.publish()
        self.assertFalse(self.snapshot.load_backup_metrics_snapshot()["ready"])

    def test_rounded_age_without_exact_evidence_fails_closed(self):
        del self.report["checks"][0]["details"]["latest_backup_age_seconds"]
        self.publish()
        self.assertFalse(self.snapshot.load_backup_metrics_snapshot()["ready"])

    def test_exact_age_does_not_round_down_or_accept_future(self):
        from datetime import UTC, datetime, timedelta
        from aos.utils.backup_readiness import _exact_age_seconds

        now = datetime(2026, 1, 1, tzinfo=UTC)
        self.assertEqual(_exact_age_seconds(now - timedelta(seconds=3599.5), now), 3599.5)
        self.assertIsNone(_exact_age_seconds(now + timedelta(seconds=1), now))
        self.assertIsNone(_exact_age_seconds(None, now))

    def test_unknown_evidence_is_not_zero_age_or_healthy(self):
        lines = []
        metrics._safe_backup_metrics(lines)
        output = "\n".join(lines)
        self.assertIn("aos_backup_snapshot_ready 0", output)
        self.assertIn("aos_backup_verification_status 0", output)
        self.assertIn("aos_backup_age_seconds NaN", output)
        self.assertIn("aos_restore_rehearsal_age_seconds NaN", output)

    def test_scrape_never_runs_validator(self):
        self.publish()
        with patch("aos.utils.backup_readiness.validate_backup_readiness", side_effect=AssertionError("deep verification forbidden")) as verify:
            lines = []
            metrics._safe_backup_metrics(lines)
        verify.assert_not_called()
        self.assertIn("aos_backup_snapshot_ready 1", lines)
        self.assertIn("aos_backup_readiness 1", lines)

    def test_refresh_failure_replaces_old_healthy_evidence(self):
        self.publish()
        with patch("aos.utils.backup_readiness.validate_backup_readiness", side_effect=RuntimeError("private")):
            with self.assertRaisesRegex(RuntimeError, "Backup metrics verification failed"):
                self.snapshot.refresh_backup_metrics_snapshot()
        self.assertFalse(self.snapshot.load_backup_metrics_snapshot()["ready"])

    def test_refresh_passes_explicit_verification_time(self):
        with patch("aos.utils.backup_readiness.validate_backup_readiness", return_value=self.report) as verify:
            result = self.snapshot.refresh_backup_metrics_snapshot()
        self.assertTrue(result["ready"])
        self.assertEqual(verify.call_args.kwargs["now"].timestamp(), self.now)


class TestMetricsPeerAuthorization(unittest.TestCase):
    def allowed(self, peer="127.0.0.1", headers=None, token="", supplied="", opt_in="true", environment="staging", proxyfix=False, authorization=""):
        environ = {"REMOTE_ADDR": peer}
        if proxyfix:
            environ["werkzeug.proxy_fix.orig"] = {"REMOTE_ADDR": peer}
        request = SimpleNamespace(environ=environ, remote_addr=peer, headers=headers or {})
        local = SimpleNamespace(request=request, request_ip="127.0.0.1")
        with patch.dict("os.environ", {"AOS_METRICS_TOKEN": token, "AOS_METRICS_ALLOW_LOOPBACK": opt_in, "AOS_ENVIRONMENT": environment}):
            request_headers = {"X-AOS-Metrics-Token": supplied, "Authorization": authorization}
            with patch.object(metrics.frappe, "local", local), patch.object(metrics.frappe, "get_request_header", side_effect=request_headers.get):
                return metrics.metrics_access_allowed()

    def test_direct_loopback_requires_explicit_nonproduction_opt_in(self):
        self.assertTrue(self.allowed())
        self.assertTrue(self.allowed(peer="::1"))
        self.assertFalse(self.allowed(opt_in="false"))
        self.assertFalse(self.allowed(environment="production"))
        self.assertFalse(self.allowed(peer="127.0.0.2"))

    def test_forged_frappe_identity_and_forwarding_are_not_authorization(self):
        self.assertFalse(self.allowed(peer="198.51.100.2"))
        for name in ("X-Real-IP", "X-Forwarded-For", "X-Forwarded-Proto", "Forwarded"):
            self.assertFalse(self.allowed(headers={name: "127.0.0.1"}))
        self.assertFalse(self.allowed(proxyfix=True))

    def test_token_has_no_loopback_fallback(self):
        self.assertFalse(self.allowed(token="test-token"))
        self.assertFalse(self.allowed(token="test-token", supplied="invalid"))
        self.assertFalse(self.allowed(token="test-token", supplied="\u00e9"))
        self.assertTrue(self.allowed(peer="198.51.100.2", token="test-token", supplied="test-token", headers={"X-Forwarded-For": "198.51.100.2"}, environment="production"))

    def test_standard_authorization_and_ambiguous_credentials_are_rejected(self):
        credential = secrets.token_hex(32)
        self.assertFalse(self.allowed(token=credential, authorization="Bearer " + credential))
        self.assertFalse(self.allowed(token=credential, supplied=credential, authorization="Bearer " + credential))
        self.assertFalse(self.allowed(supplied=credential))
        self.assertFalse(self.allowed(token=credential, supplied=credential + "," + credential))
        self.assertTrue(self.allowed(token=credential, supplied=credential))
