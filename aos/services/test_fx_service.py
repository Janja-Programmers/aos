"""Regression coverage for last-successful-rate semantics and FX selection."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import MagicMock, patch

from aos.services.fx_service import (
    FXSnapshot,
    get_fx_snapshot,
    is_market_currency_quoted,
    market_currency_codes,
)


def _row(currency: str, rate: float, version: str = "valid-version"):
    # Provider timestamps are persisted as naive UTC datetimes.
    timestamp = (datetime.now(timezone.utc) - timedelta(days=7)).replace(tzinfo=None, microsecond=0)
    return SimpleNamespace(
        currency=currency,
        rate_vs_base=rate,
        base_currency="USD",
        rate_version=version,
        provider_timestamp=timestamp,
        last_updated=timestamp,
    )


class TestFXService(TestCase):
    def _snapshot(self, rows):
        cache = MagicMock()
        settings = SimpleNamespace(base_currency="USD", fx_max_stale_hours=24)
        with (
            patch("aos.services.fx_service.get_aos_settings_snapshot", return_value=settings),
            patch("aos.services.fx_service.frappe.get_all", return_value=rows),
            patch("aos.services.fx_service.frappe.cache", return_value=cache),
        ):
            snapshot = get_fx_snapshot(use_cache=False)
        return snapshot

    def test_last_successful_snapshot_remains_usable_when_older_than_day(self):
        snapshot = self._snapshot([_row("USD", 1.0), _row("KES", 129.5)])
        self.assertTrue(snapshot.fresh)
        self.assertEqual(snapshot.rates["KES"], 129.5)
        self.assertEqual(snapshot.rate_version, "valid-version")

    def test_mixed_versions_reject_entire_snapshot(self):
        snapshot = self._snapshot([_row("USD", 1.0), _row("KES", 129.5, version="other")])
        self.assertFalse(snapshot.fresh)
        self.assertEqual(snapshot.rates, {})

    def test_non_finite_rate_rejects_entire_snapshot(self):
        snapshot = self._snapshot([_row("USD", 1.0), _row("KES", float("inf"))])
        self.assertFalse(snapshot.fresh)
        self.assertEqual(snapshot.rates, {})

    def test_missing_provider_timestamp_rejects_entire_snapshot(self):
        row = _row("KES", 130)
        row.provider_timestamp = None
        snapshot = self._snapshot([_row("USD", 1), row])
        self.assertFalse(snapshot.fresh)

    def test_market_selector_exposes_only_quoted_currencies_and_base(self):
        snap = FXSnapshot("USD", "version", None, {"USD": 1, "KES": 130}, True)
        with patch("aos.services.fx_service.get_fx_snapshot", return_value=snap):
            self.assertEqual(market_currency_codes(), {"USD", "KES"})
            self.assertTrue(is_market_currency_quoted("KES"))
            self.assertTrue(is_market_currency_quoted("USD"))
            self.assertFalse(is_market_currency_quoted("MRO"))
            self.assertFalse(is_market_currency_quoted("VEF"))
            self.assertFalse(is_market_currency_quoted("KZ"))

    def test_clean_site_allows_only_configured_base_without_quotes(self):
        snap = FXSnapshot("USD", "", None, {}, False)
        with patch("aos.services.fx_service.get_fx_snapshot", return_value=snap):
            self.assertEqual(market_currency_codes(), {"USD"})
            self.assertTrue(is_market_currency_quoted("USD"))
            self.assertFalse(is_market_currency_quoted("KES"))
