"""Database-backed FX snapshots for Marketplace Discovery.

External providers are never called on request/read paths.  A complete refresh
writes one versioned snapshot; readers reject stale/mixed snapshots instead of
silently inventing conversions.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import math
from typing import Dict

import frappe
from frappe.utils import get_datetime

from aos.services.currency_conversion import ConversionResult, convert_amount
from aos.utils.aos_settings import get_aos_settings_snapshot

CACHE_TTL = 60 * 5


@dataclass(frozen=True)
class FXSnapshot:
    base_currency: str
    rate_version: str
    as_of: object | None
    rates: Dict[str, float]
    fresh: bool  # Valid latest successful snapshot; age alone does not revoke a quote.


def _site_key() -> str:
    site = str(getattr(getattr(frappe, "local", None), "site", "") or "default").strip()
    return f"aos:{site}:fx:snapshot:v3"


def clear_fx_cache() -> None:
    try:
        frappe.cache().delete_value(_site_key())
    except Exception:
        pass


def get_fx_snapshot(*, use_cache: bool = True) -> FXSnapshot:
    settings = get_aos_settings_snapshot()
    base = str(settings.base_currency or "").strip()
    # FX pricing must remain database-backed when Redis is unavailable, just
    # like Settings and Localization. Cache is an optimization, not an authority.
    cache = None
    try:
        cache = frappe.cache()
    except Exception:
        pass
    key = _site_key()
    if use_cache and cache is not None:
        try:
            cached = cache.get_value(key)
            if isinstance(cached, dict) and cached.get("base_currency") == base:
                as_of = get_datetime(cached.get("as_of")) if cached.get("as_of") else None
                fresh = bool(
                    cached.get("usable")
                    and as_of
                    and as_of <= datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(minutes=5)
                )
                return FXSnapshot(base, str(cached.get("rate_version") or ""), as_of, dict(cached.get("rates") or {}), fresh)
        except Exception:
            pass

    rows = frappe.get_all(
        "AOS Exchange Rate",
        fields=["currency", "rate_vs_base", "base_currency", "rate_version", "provider_timestamp", "last_updated"],
        order_by="currency asc",
        limit=500,
    )
    rates: Dict[str, float] = {}
    versions = set()
    bases = set()
    timestamps: set[datetime] = set()
    invalid = False
    for row in rows:
        versions.add(str(row.rate_version or ""))
        bases.add(str(row.base_currency or ""))
        try:
            rate = float(row.rate_vs_base)
            timestamp = get_datetime(row.provider_timestamp) if row.provider_timestamp else None
        except (TypeError, ValueError, OverflowError):
            invalid = True
            continue
        if not math.isfinite(rate) or rate <= 0 or timestamp is None:
            invalid = True
            continue
        rates[str(row.currency)] = rate
        timestamps.add(timestamp)
    coherent = bool(
        base and rows and not invalid and len(versions) == 1 and "" not in versions
        and bases == {base} and len(timestamps) == 1
    )
    as_of = next(iter(timestamps)) if coherent else None
    version = next(iter(versions)) if coherent else ""
    fresh = bool(
        as_of and as_of <= datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(minutes=5)
    )
    if fresh:
        rates[base] = 1.0
    else:
        rates.clear()
    payload = {"base_currency": base, "rate_version": version, "as_of": str(as_of or ""), "rates": rates, "usable": fresh}
    if cache is not None:
        try:
            cache.set_value(key, payload, expires_in_sec=CACHE_TTL)
        except Exception:
            # A failed cache write cannot invalidate a coherent DB snapshot.
            pass
    return FXSnapshot(base, version, as_of, rates, fresh)


def convert_result(amount: float, from_currency: str, to_currency: str) -> ConversionResult:
    source = str(from_currency or "").strip()
    target = str(to_currency or "").strip()
    snapshot = get_fx_snapshot()
    if source == target and source:
        return convert_amount(amount, source, target, 1.0, 1.0, snapshot.base_currency)
    if not snapshot.fresh:
        return ConversionResult(float(amount or 0), source, target, False, False, None, "FX_RATE_UNAVAILABLE")
    return convert_amount(
        amount,
        source,
        target,
        snapshot.rates.get(source),
        snapshot.rates.get(target),
        snapshot.base_currency,
    )


def convert(amount: float, from_currency: str, to_currency: str) -> float:
    """Compatibility-free convenience: unavailable conversion raises explicitly."""
    result = convert_result(amount, from_currency, to_currency)
    if not result.available:
        raise RuntimeError("FX_RATE_UNAVAILABLE")
    return result.amount


def is_market_currency_quoted(currency: str) -> bool:
    """Only offer a currency when a coherent FX quote can price it.

    The configured base needs no database quote: its conversion rate is 1.
    A clean site can therefore initialize its base preference before its first
    provider fetch without inventing prices for foreign currencies.
    """
    code = str(currency or "").strip().upper()
    snapshot = get_fx_snapshot()
    return bool(code and snapshot.base_currency and (
        code == snapshot.base_currency or (snapshot.fresh and code in snapshot.rates)
    ))


def market_currency_codes() -> set[str]:
    """Current rate-covered codes for the public Localization selector."""
    snapshot = get_fx_snapshot()
    if not snapshot.base_currency:
        return set()
    if snapshot.fresh:
        return set(snapshot.rates)
    return {snapshot.base_currency}
