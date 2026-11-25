"""Admin-facing job monitoring for AOS background work.

The checks in this module are intentionally read-only. They summarize Frappe
queue state and AOS external-service job doctypes without exposing payloads,
tracebacks, request bodies, tokens, secrets, or raw upstream error messages.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

import frappe
from frappe.utils import add_to_date, cint, now_datetime

from aos.api.shared.public_errors import is_sensitive_exception_message
from aos.utils import aos_config
from aos.utils.health_model import (
	AVAILABLE,
	DISABLED,
	DISABLED_CONDITION,
	HEALTHY,
	OPTIONAL,
	REQUIRED,
	UNAVAILABLE,
	UNHEALTHY,
	UNKNOWN,
	UNKNOWN_CONDITION,
	health_check,
	summarize_health,
)

JobMonitorStatus = str


@dataclass(frozen=True)
class ServiceJobSpec:
	name: str
	doctype: str
	category: str
	active_statuses: tuple[str, ...]
	failed_statuses: tuple[str, ...] = ("Failed",)
	terminal_statuses: tuple[str, ...] = ()
	enabled_env: str | None = None
	default_enabled: bool = True


SERVICE_JOB_SPECS: tuple[ServiceJobSpec, ...] = (
	ServiceJobSpec(
		name="video_processing_jobs",
		doctype="AOS Video Processing Job",
		category="video_processing",
		active_statuses=("Queued", "Dispatching", "Processing"),
		terminal_statuses=("Ready", "Failed", "Cancelled"),
	),
	ServiceJobSpec(
		name="moderation_jobs",
		doctype="AOS Moderation Job",
		category="moderation",
		active_statuses=("Queued", "Dispatching", "Processing"),
		terminal_statuses=("Allowed", "Review Required", "Rejected", "Failed", "Cancelled"),
		enabled_env="MODERATION_ENABLED",
	),
	ServiceJobSpec(
		name="search_ranking_jobs",
		doctype="AOS Search Index Job",
		category="search_ranking",
		active_statuses=("Queued", "Dispatching", "Processing"),
		terminal_statuses=("Indexed", "Deleted", "Failed", "Cancelled"),
		enabled_env="SEARCH_RANKING_ENABLED",
	),
	ServiceJobSpec(
		name="analytics_pipeline_jobs",
		doctype="AOS Analytics Ingest Job",
		category="analytics_pipeline",
		active_statuses=("Queued", "Dispatching", "Processing"),
		terminal_statuses=("Ingested", "Skipped", "Failed", "Cancelled"),
		enabled_env="ANALYTICS_PIPELINE_ENABLED",
	),
	ServiceJobSpec(
		name="notification_delivery_jobs",
		doctype="AOS Notification Delivery Job",
		category="notification_delivery",
		active_statuses=("Queued", "Dispatching", "Processing"),
		terminal_statuses=("Delivered", "Skipped", "Failed", "Cancelled"),
		enabled_env="NOTIFICATION_DELIVERY_ENABLED",
	),
)

DEFAULT_MONITORED_QUEUES: tuple[str, ...] = ("short", "default", "long")

SERVICE_QUEUE_ENV_KEYS: tuple[str, ...] = (
	"VIDEO_FRAPPE_QUEUE",
	"MODERATION_FRAPPE_QUEUE",
	"SEARCH_RANKING_FRAPPE_QUEUE",
	"ANALYTICS_FRAPPE_QUEUE",
	"NOTIFICATION_FRAPPE_QUEUE",
)


def _clean(value: Any) -> str:
	return str(value or "").strip()


def _bool_env(env: Mapping[str, Any] | None, key: str, default: bool) -> bool:
	value = _clean((env or {}).get(key) if env is not None else aos_config.get_env(key))
	if not value:
		return bool(default)
	return value.lower() in {"1", "true", "yes", "y", "on"}


def _env(env: Mapping[str, Any] | None, key: str, default: str = "") -> str:
	if env is not None:
		return _clean(env.get(key) or default)
	return _clean(aos_config.get_env(key, default) or default)


def _safe_int(value: Any) -> int:
	try:
		return max(0, int(value or 0))
	except Exception:
		return 0


def _check(
	checks: list[dict[str, Any]],
	*,
	name: str,
	category: str,
	status: JobMonitorStatus,
	message: str,
	details: Mapping[str, Any] | None = None,
	requirement: str = REQUIRED,
	condition: str = AVAILABLE,
) -> None:
	checks.append(
		health_check(
			name=name,
			category=category,
			status=status,
			requirement=requirement,
			condition=condition,
			message=message,
			details=details,
		)
	)


def _limited_names(values: list[Any] | tuple[Any, ...], limit: int = 5) -> list[str]:
	safe: list[str] = []
	for value in list(values or [])[: max(0, limit)]:
		text = _clean(value)
		if not text:
			continue
		if is_sensitive_exception_message(text):
			safe.append("[redacted]")
		else:
			safe.append(text[:140])
	return safe


def _status_from_service_job_stats(stats: Mapping[str, Any]) -> tuple[JobMonitorStatus, str]:
	stale_count = _safe_int(stats.get("stale_active_count"))
	long_running_count = _safe_int(stats.get("long_running_count"))
	retry_risk_count = _safe_int(stats.get("retry_risk_count"))
	failed_count = _safe_int(stats.get("failed_count"))

	if stale_count or long_running_count:
		return "unhealthy", "Some active service jobs are stale or long-running."
	if retry_risk_count:
		return "degraded", "Some service jobs are near or past their retry limit."
	if failed_count:
		return "degraded", "Some service jobs failed recently or remain failed."
	return "healthy", "Service jobs are flowing normally."


def _service_job_check_from_stats(stats: Mapping[str, Any]) -> dict[str, Any]:
	if bool(stats.get("inspection_failed")):
		return health_check(
			name=_clean(stats.get("name")) or "aos_service_jobs",
			category=_clean(stats.get("category")) or "service_job",
			status=UNKNOWN,
			requirement=REQUIRED,
			condition=UNKNOWN_CONDITION,
			message="Service job state could not be inspected.",
			details={"doctype": _clean(stats.get("doctype"))},
		)
	status, message = _status_from_service_job_stats(stats)
	counts_by_status = {
		_clean(key): _safe_int(value)
		for key, value in dict(stats.get("counts_by_status") or {}).items()
		if _clean(key)
	}
	details = {
		"doctype": _clean(stats.get("doctype")),
		"counts_by_status": counts_by_status,
		"active_count": _safe_int(stats.get("active_count")),
		"failed_count": _safe_int(stats.get("failed_count")),
		"stale_active_count": _safe_int(stats.get("stale_active_count")),
		"long_running_count": _safe_int(stats.get("long_running_count")),
		"retry_risk_count": _safe_int(stats.get("retry_risk_count")),
		"stale_threshold_minutes": _safe_int(stats.get("stale_threshold_minutes")),
		"long_running_threshold_minutes": _safe_int(stats.get("long_running_threshold_minutes")),
		"sample_failed_jobs": _limited_names(list(stats.get("sample_failed_jobs") or [])),
		"sample_stale_jobs": _limited_names(list(stats.get("sample_stale_jobs") or [])),
	}
	if stats.get("enabled") is False:
		return health_check(
			name=_clean(stats.get("name")),
			category=_clean(stats.get("category")) or "service_job",
			status=DISABLED,
			requirement=OPTIONAL,
			condition=DISABLED_CONDITION,
			message="Service job monitor is disabled by configuration.",
			details={"doctype": details["doctype"]},
		)
	return health_check(
		name=_clean(stats.get("name")),
		category=_clean(stats.get("category")) or "service_job",
		status=status,
		requirement=REQUIRED,
		condition=AVAILABLE,
		message=message,
		details=details,
	)

def _doctype_exists(doctype: str) -> bool:
	try:
		return bool(frappe.db.exists("DocType", doctype))
	except Exception:
		return False


def _sql_in_placeholders(values: tuple[str, ...]) -> str:
	return ", ".join(["%s"] * len(values)) or "%s"


def _collect_one_service_job_stats(
	spec: ServiceJobSpec,
	*,
	env: Mapping[str, Any] | None,
	stale_threshold_minutes: int,
	long_running_threshold_minutes: int,
	failure_window_hours: int,
) -> dict[str, Any]:
	enabled = True
	if spec.enabled_env:
		enabled = _bool_env(env, spec.enabled_env, spec.default_enabled)
	base = {
		"name": spec.name,
		"doctype": spec.doctype,
		"category": spec.category,
		"enabled": enabled,
		"counts_by_status": {},
		"active_count": 0,
		"failed_count": 0,
		"stale_active_count": 0,
		"long_running_count": 0,
		"retry_risk_count": 0,
		"stale_threshold_minutes": stale_threshold_minutes,
		"long_running_threshold_minutes": long_running_threshold_minutes,
		"failure_window_hours": failure_window_hours,
		"sample_failed_jobs": [],
		"sample_stale_jobs": [],
	}
	if not enabled:
		return base
	if not _doctype_exists(spec.doctype):
		return {
			**base,
			"stale_active_count": 1,
			"sample_stale_jobs": ["doctype-missing"],
		}

	table = f"`tab{spec.doctype}`"
	stale_cutoff = add_to_date(now_datetime(), minutes=-stale_threshold_minutes)
	long_running_cutoff = add_to_date(now_datetime(), minutes=-long_running_threshold_minutes)
	failure_cutoff = add_to_date(now_datetime(), hours=-failure_window_hours)

	active_placeholders = _sql_in_placeholders(spec.active_statuses)
	failed_placeholders = _sql_in_placeholders(spec.failed_statuses)
	active_rows = frappe.db.sql(
		f"SELECT status, COUNT(*) AS count FROM {table} WHERE status IN ({active_placeholders}) GROUP BY status",
		spec.active_statuses,
		as_dict=True,
	)
	failed_rows = frappe.db.sql(
		f"SELECT status, COUNT(*) AS count FROM {table} WHERE status IN ({failed_placeholders}) AND modified >= %s GROUP BY status",
		(*spec.failed_statuses, failure_cutoff),
		as_dict=True,
	)
	counts_by_status: dict[str, int] = {}
	for row in [*active_rows, *failed_rows]:
		status_name = _clean(row.get("status"))
		if status_name:
			counts_by_status[status_name] = _safe_int(row.get("count"))
	active_count = sum(_safe_int(row.get("count")) for row in active_rows)
	failed_count = sum(_safe_int(row.get("count")) for row in failed_rows)
	stale_active_count = frappe.db.sql(
		f"""
        SELECT COUNT(*)
        FROM {table}
        WHERE status IN ({active_placeholders})
          AND COALESCE(started_at, dispatched_at, modified, creation) < %s
        """,
		(*spec.active_statuses, stale_cutoff),
	)[0][0]
	long_running_count = frappe.db.sql(
		f"""
        SELECT COUNT(*)
        FROM {table}
        WHERE status = 'Processing'
          AND COALESCE(started_at, modified, creation) < %s
        """,
		(long_running_cutoff,),
	)[0][0]
	retry_risk_count = frappe.db.sql(
		f"""
        SELECT COUNT(*)
        FROM {table}
        WHERE status IN ({active_placeholders})
          AND COALESCE(max_attempts, 0) > 0
          AND COALESCE(attempt_count, 0) >= COALESCE(max_attempts, 0)
        """,
		spec.active_statuses,
	)[0][0]
	sample_failed = frappe.db.sql(
		f"""
        SELECT name
        FROM {table}
        WHERE status IN ({failed_placeholders})
          AND modified >= %s
        ORDER BY modified DESC
        LIMIT 5
        """,
		(*spec.failed_statuses, failure_cutoff),
		pluck=True,
	)
	sample_stale = frappe.db.sql(
		f"""
        SELECT name
        FROM {table}
        WHERE status IN ({active_placeholders})
          AND COALESCE(started_at, dispatched_at, modified, creation) < %s
        ORDER BY COALESCE(started_at, dispatched_at, modified, creation) ASC
        LIMIT 5
        """,
		(*spec.active_statuses, stale_cutoff),
		pluck=True,
	)

	return {
		**base,
		"counts_by_status": counts_by_status,
		"active_count": active_count,
		"failed_count": failed_count,
		"stale_active_count": stale_active_count,
		"long_running_count": long_running_count,
		"retry_risk_count": retry_risk_count,
		"sample_failed_jobs": sample_failed,
		"sample_stale_jobs": sample_stale,
	}


def _collect_service_job_stats(
	*,
	env: Mapping[str, Any] | None,
	stale_threshold_minutes: int,
	long_running_threshold_minutes: int,
	failure_window_hours: int,
) -> list[dict[str, Any]]:
	return [
		_collect_one_service_job_stats(
			spec,
			env=env,
			stale_threshold_minutes=stale_threshold_minutes,
			long_running_threshold_minutes=long_running_threshold_minutes,
			failure_window_hours=failure_window_hours,
		)
		for spec in SERVICE_JOB_SPECS
	]


def _status_from_queue_stats(
	stats: Mapping[str, Any], *, backlog_warn: int, backlog_unhealthy: int
) -> tuple[JobMonitorStatus, str]:
	queued = _safe_int(stats.get("queued_count"))
	failed = _safe_int(stats.get("failed_count"))
	started = _safe_int(stats.get("started_count"))
	if queued >= backlog_unhealthy:
		return "unhealthy", "Queue backlog is above the unhealthy threshold."
	if queued >= backlog_warn:
		return "degraded", "Queue backlog is above the warning threshold."
	if failed:
		return "degraded", "Queue has failed jobs in its failed-job registry."
	if started >= backlog_warn:
		return "degraded", "Queue has a high number of started jobs."
	return "healthy", "Queue backlog is within expected limits."


def _queue_check_from_stats(
	stats: Mapping[str, Any], *, backlog_warn: int, backlog_unhealthy: int
) -> dict[str, Any]:
	queue = _clean(stats.get("queue")) or "unknown"
	if stats.get("status") == "unhealthy":
		return health_check(
			name=f"frappe_queue:{queue}",
			category="frappe_queue",
			status=UNHEALTHY,
			requirement=REQUIRED,
			condition=UNAVAILABLE,
			message="Queue could not be inspected.",
			details={"queue": queue},
		)
	if bool(stats.get("inspection_failed")):
		return health_check(
			name=f"frappe_queue:{queue}",
			category="frappe_queue",
			status=UNKNOWN,
			requirement=REQUIRED,
			condition=UNKNOWN_CONDITION,
			message="One or more queue registries could not be inspected.",
			details={"queue": queue},
		)
	status, message = _status_from_queue_stats(
		stats, backlog_warn=backlog_warn, backlog_unhealthy=backlog_unhealthy
	)
	return health_check(
		name=f"frappe_queue:{queue}",
		category="frappe_queue",
		status=status,
		requirement=REQUIRED,
		condition=AVAILABLE,
		message=message,
		details={
			"queue": queue,
			"queued_count": _safe_int(stats.get("queued_count")),
			"failed_count": _safe_int(stats.get("failed_count")),
			"started_count": _safe_int(stats.get("started_count")),
			"scheduled_count": _safe_int(stats.get("scheduled_count")),
			"deferred_count": _safe_int(stats.get("deferred_count")),
			"backlog_warning_threshold": backlog_warn,
			"backlog_unhealthy_threshold": backlog_unhealthy,
		},
	)

def _monitored_queues(env: Mapping[str, Any] | None) -> list[str]:
	queues = list(DEFAULT_MONITORED_QUEUES)
	for key in SERVICE_QUEUE_ENV_KEYS:
		value = _env(env, key, "")
		if value and value not in queues:
			queues.append(value)
	return queues


def _resolve_monitored_queue_name(queue_name: str, generate_qname: Callable[[str], str]) -> str:
	prefix = generate_qname("")
	if not prefix.endswith(":") or not prefix[:-1]:
		raise ValueError("Invalid bench queue namespace")
	if ":" not in queue_name:
		if not queue_name:
			raise ValueError("Empty queue name")
		return generate_qname(queue_name)
	if not queue_name.startswith(prefix) or not queue_name[len(prefix):] or ":" in queue_name[len(prefix):]:
		raise ValueError("Invalid monitored queue namespace")
	return queue_name


def _collect_queue_stats(*, env: Mapping[str, Any] | None) -> list[dict[str, Any]]:
	try:
		from frappe.utils.background_jobs import generate_qname, get_redis_conn
		from rq import Queue
		from rq.registry import (
			DeferredJobRegistry,
			FailedJobRegistry,
			ScheduledJobRegistry,
			StartedJobRegistry,
		)

		conn = get_redis_conn()
	except Exception:
		return [{"queue": "all", "status": "unhealthy"}]

	def registry_count(registry_cls: Any, queue: Any) -> tuple[int, bool]:
		try:
			return registry_cls(queue=queue).get_job_count(cleanup=False), False
		except TypeError:
			try:
				return registry_cls(queue.name, connection=conn).get_job_count(cleanup=False), False
			except Exception:
				return 0, True
		except Exception:
			return 0, True

	rows: list[dict[str, Any]] = []
	for queue_name in _monitored_queues(env):
		try:
			queue = Queue(_resolve_monitored_queue_name(queue_name, generate_qname), connection=conn)
			failed, failed_error = registry_count(FailedJobRegistry, queue)
			started, started_error = registry_count(StartedJobRegistry, queue)
			scheduled, scheduled_error = registry_count(ScheduledJobRegistry, queue)
			deferred, deferred_error = registry_count(DeferredJobRegistry, queue)
			rows.append(
				{
					"queue": queue_name,
					"queued_count": len(queue),
					"failed_count": failed,
					"started_count": started,
					"scheduled_count": scheduled,
					"deferred_count": deferred,
					"inspection_failed": any(
						(failed_error, started_error, scheduled_error, deferred_error)
					),
				}
			)
		except Exception:
			rows.append({"queue": queue_name, "status": "unhealthy"})
	return rows

def _collect_worker_stats() -> dict[str, Any]:
	try:
		from frappe.utils.background_jobs import get_workers

		workers = list(get_workers() or [])
		return {"worker_count": len(workers)}
	except Exception:
		return {"worker_count": 0, "inspection_failed": True}

def _worker_check_from_stats(stats: Mapping[str, Any]) -> dict[str, Any]:
	count = _safe_int(stats.get("worker_count"))
	healthy = count > 0 and not bool(stats.get("inspection_failed"))
	return health_check(
		name="frappe_workers",
		category="background_jobs",
		status=HEALTHY if healthy else UNHEALTHY,
		requirement=REQUIRED,
		condition=AVAILABLE if healthy else UNAVAILABLE,
		message="Frappe workers are registered." if healthy else "No healthy Frappe workers could be verified.",
		details={"worker_count": count},
	)


def _collect_scheduler_stats() -> dict[str, Any]:
	try:
		from frappe.utils.scheduler import is_scheduler_inactive

		return {"active": not bool(is_scheduler_inactive())}
	except Exception:
		return {"active": False, "inspection_failed": True}


def _scheduler_check_from_stats(stats: Mapping[str, Any]) -> dict[str, Any]:
	active = bool(stats.get("active")) and not bool(stats.get("inspection_failed"))
	return health_check(
		name="frappe_scheduler",
		category="background_jobs",
		status=HEALTHY if active else UNHEALTHY,
		requirement=REQUIRED,
		condition=AVAILABLE if active else UNAVAILABLE,
		message="Frappe scheduler is enabled." if active else "Frappe scheduler is inactive or could not be verified.",
		details={},
	)


def _background_error_check_from_stats(stats: Mapping[str, Any]) -> dict[str, Any]:
	if bool(stats.get("inspection_failed")):
		return health_check(
			name="frappe_background_job_errors",
			category="background_jobs",
			status=UNKNOWN,
			requirement=REQUIRED,
			condition=UNKNOWN_CONDITION,
			message="Recent background-job errors could not be inspected.",
			details={"window_hours": _safe_int(stats.get("window_hours"))},
		)
	count = _safe_int(stats.get("error_count"))
	status = "degraded" if count else "healthy"
	message = (
		"Recent background job errors were found." if count else "No recent background job errors were found."
	)
	return health_check(
		name="frappe_background_job_errors",
		category="background_jobs",
		status=status,
		requirement=REQUIRED,
		condition=AVAILABLE,
		message=message,
		details={
			"error_count": count,
			"window_hours": _safe_int(stats.get("window_hours")),
			"sample_methods": _limited_names(list(stats.get("sample_methods") or [])),
		},
	)

def _collect_background_error_stats(*, window_hours: int) -> dict[str, Any]:
	cutoff = add_to_date(now_datetime(), hours=-window_hours)
	try:
		count = frappe.db.sql(
			"""
            SELECT COUNT(*)
            FROM `tabError Log`
            WHERE creation >= %s
              AND (
                error LIKE %s
                OR method LIKE %s
                OR method LIKE %s
              )
            """,
			(cutoff, '%"type": "background_job"%', "%aos.tasks%", "%dispatch_%"),
		)[0][0]
		methods = frappe.db.sql(
			"""
            SELECT method
            FROM `tabError Log`
            WHERE creation >= %s
              AND (
                error LIKE %s
                OR method LIKE %s
                OR method LIKE %s
              )
            ORDER BY creation DESC
            LIMIT 5
            """,
			(cutoff, '%"type": "background_job"%', "%aos.tasks%", "%dispatch_%"),
			pluck=True,
		)
	except Exception:
		return {"inspection_failed": True, "window_hours": window_hours, "sample_methods": []}
	return {"error_count": count, "window_hours": window_hours, "sample_methods": methods}


def validate_job_monitoring(
	*,
	env: Mapping[str, Any] | None = None,
	stale_threshold_minutes: int = 30,
	long_running_threshold_minutes: int = 30,
	background_error_window_hours: int = 24,
	queue_backlog_warning: int = 1000,
	queue_backlog_unhealthy: int = 10000,
	service_job_stats_provider: Callable[..., list[dict[str, Any]]] | None = None,
	queue_stats_provider: Callable[..., list[dict[str, Any]]] | None = None,
	worker_stats_provider: Callable[[], dict[str, Any]] | None = None,
	scheduler_stats_provider: Callable[[], dict[str, Any]] | None = None,
	background_error_provider: Callable[..., dict[str, Any]] | None = None,
	outbox_summary_provider: Callable[[], dict[str, Any]] | None = None,
) -> dict[str, Any]:
	"""Return a redacted job-monitoring report for AOS production operations."""

	stale_minutes = max(1, min(cint(stale_threshold_minutes) or 30, 24 * 60))
	long_minutes = max(1, min(cint(long_running_threshold_minutes) or 30, 24 * 60))
	window_hours = max(1, min(cint(background_error_window_hours) or 24, 7 * 24))
	backlog_warn = max(1, cint(queue_backlog_warning) or 1000)
	backlog_unhealthy = max(backlog_warn + 1, cint(queue_backlog_unhealthy) or 10000)

	checks: list[dict[str, Any]] = []
	service_provider = service_job_stats_provider or _collect_service_job_stats
	queue_provider = queue_stats_provider or _collect_queue_stats
	error_provider = background_error_provider or _collect_background_error_stats

	try:
		service_stats = service_provider(
			env=env,
			stale_threshold_minutes=stale_minutes,
			long_running_threshold_minutes=long_minutes,
			failure_window_hours=window_hours,
		)
	except TypeError:
		service_stats = service_provider()
	except Exception:
		service_stats = [
			{
				"name": "aos_service_jobs",
				"doctype": "AOS Service Jobs",
				"category": "service_job",
				"inspection_failed": True,
			}
		]
	for stats in service_stats:
		checks.append(_service_job_check_from_stats(stats))

	try:
		queue_stats = queue_provider(env=env)
	except TypeError:
		queue_stats = queue_provider()
	except Exception:
		queue_stats = [{"queue": "all", "status": "unhealthy"}]
	for stats in queue_stats:
		checks.append(
			_queue_check_from_stats(
				stats,
				backlog_warn=backlog_warn,
				backlog_unhealthy=backlog_unhealthy,
			)
		)

	worker_provider = worker_stats_provider or _collect_worker_stats
	scheduler_provider = scheduler_stats_provider or _collect_scheduler_stats
	try:
		checks.append(_worker_check_from_stats(worker_provider()))
	except Exception:
		checks.append(_worker_check_from_stats({"worker_count": 0, "inspection_failed": True}))
	try:
		checks.append(_scheduler_check_from_stats(scheduler_provider()))
	except Exception:
		checks.append(_scheduler_check_from_stats({"active": False, "inspection_failed": True}))

	try:
		error_stats = error_provider(window_hours=window_hours)
	except TypeError:
		error_stats = error_provider()
	except Exception:
		error_stats = {"inspection_failed": True, "window_hours": window_hours, "sample_methods": []}
	checks.append(_background_error_check_from_stats(error_stats))

	try:
		if outbox_summary_provider is None:
			from aos.services.transactional_outbox import outbox_monitoring_summary

			outbox_provider = outbox_monitoring_summary
		else:
			outbox_provider = outbox_summary_provider
		outbox = outbox_provider()
		dead_letters = _safe_int(outbox.get("dead_letter_count"))
		manual_reviews = _safe_int(outbox.get("manual_review_count"))
		stale_leases = _safe_int(outbox.get("stale_lease_count"))
		oldest_age = _safe_int(outbox.get("oldest_queued_age_seconds"))
		queue_depth = _safe_int(outbox.get("queue_depth"))
		if dead_letters or manual_reviews or stale_leases or oldest_age > stale_minutes * 60:
			outbox_status = "unhealthy"
			outbox_message = (
				"Transactional outbox has terminal review records, stale leases, or overdue records."
			)
		elif queue_depth > backlog_warn:
			outbox_status = "degraded"
			outbox_message = "Transactional outbox backlog is elevated."
		else:
			outbox_status = "healthy"
			outbox_message = "Transactional outbox recovery is healthy."
		checks.append(
			{
				"name": "transactional_outbox",
				"category": "service_job",
				"status": outbox_status,
				"message": outbox_message,
				"details": {
					"queue_depth": queue_depth,
					"claimed_count": _safe_int(outbox.get("claimed_count")),
					"stale_lease_count": stale_leases,
					"oldest_queued_age_seconds": oldest_age,
					"dead_letter_count": dead_letters,
					"manual_review_count": manual_reviews,
					"service_types": sorted((outbox.get("by_service") or {}).keys()),
				},
			}
		)
	except Exception:
		checks.append(
			health_check(
				name="transactional_outbox",
				category="service_job",
				status=UNKNOWN,
				requirement=REQUIRED,
				condition=UNKNOWN_CONDITION,
				message="Transactional outbox monitoring query could not be completed.",
				details={},
			)
		)

	normalized: list[dict[str, Any]] = []
	for check in checks:
		if "requirement" in check and "condition" in check:
			normalized.append(check)
			continue
		status = _clean(check.get("status")) or UNHEALTHY
		normalized.append(
			health_check(
				name=_clean(check.get("name")),
				category=_clean(check.get("category")) or "background_jobs",
				status=status,
				requirement=REQUIRED,
				condition=UNAVAILABLE if status == UNHEALTHY else AVAILABLE,
				message=_clean(check.get("message")),
				details=check.get("details") if isinstance(check.get("details"), Mapping) else {},
			)
		)
	return summarize_health(normalized)


def job_monitoring_summary() -> dict[str, Any]:
	"""Bench-friendly job-monitoring report."""

	return validate_job_monitoring()


def assert_job_monitoring_ready() -> dict[str, Any]:
	"""Raise when durable jobs or queues have unhealthy monitoring findings."""
	report = validate_job_monitoring()
	if not report.get("ready"):
		unhealthy = int((report.get("summary") or {}).get("unhealthy") or 0)
		raise RuntimeError(f"AOS job monitoring is not ready: {unhealthy} unhealthy check(s).")
	return report
