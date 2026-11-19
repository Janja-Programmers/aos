"""Versioned foreign-exchange refresh job.

The provider is used only here. A refresh is all-or-nothing from the reader's
perspective because all rows share one rate_version/base/timestamp. Old data is
left in place when fetch/validation fails. Read paths use the latest valid
snapshot, including through temporary provider outages.
"""
from __future__ import annotations

import json
import math
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone

import frappe
from frappe.utils import now_datetime

from aos.services.fx_service import clear_fx_cache
from aos.services.localization.cache import clear_localization_cache
from aos.utils.aos_config import get_fx_api_key
from aos.utils.aos_settings import get_aos_settings_snapshot

API_URL = "https://api.exchangerate.host/live"


def _provider_time(payload: dict) -> datetime | None:
    """Return a verified UTC timestamp; never relabel unknown data as current."""
    value = payload.get("timestamp")
    if isinstance(value, bool) or (
        not isinstance(value, (int, float))
        and not (isinstance(value, str) and value.isdecimal())
    ):
        return None
    try:
        timestamp = int(value)
        if timestamp <= 0:
            return None
        return datetime.fromtimestamp(timestamp, tz=timezone.utc).replace(tzinfo=None)
    except (OverflowError, TypeError, ValueError, OSError):
        return None


def update_exchange_rates() -> None:
    snap = get_aos_settings_snapshot(use_cache=False)
    base = str(snap.base_currency or "").strip()
    api_key = get_fx_api_key()
    if not base or not api_key:
        frappe.logger().warning("AOS FX refresh skipped: configuration incomplete.")
        return

    lock_name = f"aos:fx:refresh:{getattr(frappe.local, 'site', 'default')}"
    try:
        lock = frappe.cache().lock(lock_name, timeout=300, blocking_timeout=1)
    except TypeError:
        lock = frappe.cache().lock(lock_name, timeout=300)

    with lock:
        last = frappe.db.get_value("AOS Exchange Rate", filters={}, fieldname="last_updated", order_by="last_updated desc")
        if last and now_datetime() - last < timedelta(hours=snap.refresh_hours):
            return

        params = urllib.parse.urlencode({"access_key": api_key, "source": base})
        request = urllib.request.Request(f"{API_URL}?{params}", headers={"Accept": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=15) as response:
                raw = response.read(2_000_000)
        except urllib.error.URLError:
            frappe.log_error("FX provider unavailable.", "AOS FX Provider Unavailable")
            return
        try:
            payload = json.loads(raw.decode("utf-8"))
        except Exception:
            frappe.log_error("FX provider returned invalid JSON.", "AOS FX Invalid Response")
            return
        if payload.get("success") is not True or str(payload.get("source") or "") != base:
            frappe.log_error("FX provider response failed validation.", "AOS FX Invalid Response")
            return

        provider_at = _provider_time(payload)
        provider_now = datetime.now(timezone.utc).replace(tzinfo=None)
        if provider_at is None or not (
            provider_now - timedelta(hours=snap.fx_max_stale_hours)
            <= provider_at
            <= provider_now + timedelta(minutes=5)
        ):
            frappe.log_error("FX provider timestamp is invalid, stale or future-dated.", "AOS FX Invalid Timestamp")
            return

        quotes = payload.get("quotes")
        if not isinstance(quotes, dict):
            frappe.log_error("FX provider quotes are missing or malformed.", "AOS FX Invalid Quotes")
            return
        filters = {"enabled": 1} if frappe.get_meta("Currency").has_field("enabled") else {}
        supported = set(frappe.get_all("Currency", filters=filters, pluck="name", limit=500))
        if base not in supported:
            frappe.log_error("AOS FX base currency is disabled or missing.", "AOS FX Invalid Base")
            return
        rates: dict[str, float] = {base: 1.0}
        for key, value in quotes.items():
            if not isinstance(key, str) or not key.startswith(base):
                continue
            currency = key[len(base):]
            if currency not in supported or isinstance(value, bool):
                continue
            try:
                rate = float(value)
            except (TypeError, ValueError, OverflowError):
                continue
            if math.isfinite(rate) and rate > 0:
                rates[currency] = rate
        rates[base] = 1.0
        if len(rates) < 2:
            frappe.log_error("FX provider returned no usable rates.", "AOS FX Empty Snapshot")
            return

        missing = sorted(supported - rates.keys())
        if missing:
            frappe.logger().warning(
                "AOS FX provider has no quote for %s enabled currencies: %s",
                len(missing), ", ".join(missing),
            )
        captured_at = now_datetime()
        version = f"{base}:{int(provider_at.replace(tzinfo=timezone.utc).timestamp())}:{uuid.uuid4().hex[:12]}"

        # Refuse an incomplete provider response rather than silently dropping
        # previously supported currencies during a transient provider incident.
        # Disabling a retired Currency in master data permits its safe removal.
        existing = set(frappe.get_all("AOS Exchange Rate", pluck="name", limit=1000))
        dropped = sorted((existing & supported) - rates.keys())
        if dropped:
            frappe.log_error(
                "FX provider omitted previously available currencies: " + ", ".join(dropped),
                "AOS FX Incomplete Snapshot",
            )
            return

        # One database transaction replaces the complete supported snapshot.
        # Readers either observe the previous complete version or the new one;
        # disabled/obsolete currencies are removed with the same transaction.
        for currency, rate in rates.items():
            doc = frappe.get_doc("AOS Exchange Rate", currency) if currency in existing else frappe.new_doc("AOS Exchange Rate")
            doc.currency = currency
            doc.rate_vs_base = rate
            doc.base_currency = base
            doc.rate_version = version
            doc.provider_timestamp = provider_at
            doc.last_updated = captured_at
            if doc.is_new():
                doc.insert(ignore_permissions=True)
            else:
                doc.save(ignore_permissions=True)

        obsolete = sorted(existing - set(rates))
        if obsolete:
            frappe.db.delete("AOS Exchange Rate", {"name": ["in", obsolete]})

        # Localization clears now and after commit; FX clears after commit.
        clear_localization_cache()
        manager = getattr(frappe.db, "after_commit", None)
        if manager is not None and hasattr(manager, "add"):
            manager.add(clear_fx_cache)
        else:
            clear_fx_cache()
        frappe.logger().info("AOS FX snapshot refreshed: %s rates, base=%s, version=%s", len(rates), base, version)
