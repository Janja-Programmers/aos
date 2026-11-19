"""FX refresh: malformed provider data never replaces the last good snapshot."""

from __future__ import annotations

import json
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import MagicMock, patch

from aos.tasks.fx import _provider_time, update_exchange_rates


class _Response:
    def __init__(self, payload):
        self.raw = json.dumps(payload).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self, _limit):
        return self.raw


def _payload(**changes):
    current = int(datetime.now(timezone.utc).timestamp())
    result = {
        "success": True,
        "source": "USD",
        "timestamp": current,
        "quotes": {"USDUSD": 1.0, "USDKES": 130.0},
    }
    result.update(changes)
    return result


class TestFXRefresh(TestCase):
    def _refresh_with(self, payload):
        fake = MagicMock()
        fake.local.site = "test-site"
        fake.cache.return_value.lock.return_value = nullcontext()
        fake.db.get_value.return_value = None
        fake.get_meta.return_value.has_field.return_value = True
        fake.get_all.side_effect = lambda doctype, **_kwargs: (
            ["USD", "KES", "MRO", "VEF", "KZ"] if doctype == "Currency" else []
        )
        fake.new_doc.return_value.is_new.return_value = True
        settings = SimpleNamespace(base_currency="USD", refresh_hours=12, fx_max_stale_hours=24)
        with (
            patch("aos.tasks.fx.frappe", fake),
            patch("aos.tasks.fx.get_aos_settings_snapshot", return_value=settings),
            patch("aos.tasks.fx.get_fx_api_key", return_value="test-token"),
            patch("aos.tasks.fx.urllib.request.urlopen", return_value=_Response(payload)),
            patch("aos.tasks.fx.clear_localization_cache"),
        ):
            update_exchange_rates()
        return fake

    def test_invalid_timestamp_is_not_replaced_by_server_time(self):
        for value in (None, "invalid", True, -1, 0, 10**40):
            with self.subTest(timestamp=value):
                self.assertIsNone(_provider_time({"timestamp": value}))

    def test_missing_and_future_provider_timestamps_preserve_previous_rates(self):
        future = int((datetime.now(timezone.utc) + timedelta(hours=2)).timestamp())
        for value in (None, future):
            with self.subTest(timestamp=value):
                fake = self._refresh_with(_payload(timestamp=value))
                fake.new_doc.assert_not_called()
                fake.db.delete.assert_not_called()
                fake.log_error.assert_called()

    def test_invalid_quotes_preserve_previous_rates(self):
        for quotes in (None, [], {}, {"USDKES": "NaN"}):
            with self.subTest(quotes=quotes):
                fake = self._refresh_with(_payload(quotes=quotes))
                fake.new_doc.assert_not_called()
                fake.db.delete.assert_not_called()

    def test_nonfinite_and_nonpositive_unsupported_quotes_are_ignored(self):
        fake = self._refresh_with(_payload(quotes={
            "USDUSD": 2.0, "USDKES": 130.0, "USDMRO": float("inf"),
            "USDVEF": "NaN", "USDKZ": -4,
        }))
        self.assertEqual(fake.new_doc.call_count, 2)
        fake.logger.return_value.warning.assert_called_once()
        fake.new_doc.return_value.insert.assert_called()

    def test_partial_provider_snapshot_does_not_delete_existing_quotes(self):
        # Existing quote for an enabled currency must not disappear when
        # a transient provider response includes fewer quotes.
        fake = MagicMock()
        fake.local.site = "test-site"
        fake.cache.return_value.lock.return_value = nullcontext()
        fake.db.get_value.return_value = None
        fake.get_meta.return_value.has_field.return_value = True
        fake.get_all.side_effect = lambda doctype, **_kwargs: (
            ["USD", "KES", "EUR"] if doctype == "Currency" else ["USD", "KES", "EUR"]
        )
        with (
            patch("aos.tasks.fx.frappe", fake),
            patch("aos.tasks.fx.get_aos_settings_snapshot", return_value=SimpleNamespace(base_currency="USD", refresh_hours=12, fx_max_stale_hours=24)),
            patch("aos.tasks.fx.get_fx_api_key", return_value="test-token"),
            patch("aos.tasks.fx.urllib.request.urlopen", return_value=_Response(_payload())),
        ):
            update_exchange_rates()
        fake.new_doc.assert_not_called()
        fake.db.delete.assert_not_called()
        fake.log_error.assert_called_once()

    def test_scheduler_checks_hourly_but_fetch_is_interval_guarded(self):
        from aos.hooks import scheduler_events

        self.assertIn("aos.tasks.fx.update_exchange_rates", scheduler_events["hourly"])
        self.assertNotIn("aos.tasks.fx.update_exchange_rates", scheduler_events["daily"])
        fake = MagicMock()
        fake.local.site = "test-site"
        fake.cache.return_value.lock.return_value = nullcontext()
        fake.db.get_value.return_value = datetime.now() - timedelta(hours=1)
        with (
            patch("aos.tasks.fx.frappe", fake),
            patch("aos.tasks.fx.get_aos_settings_snapshot", return_value=SimpleNamespace(base_currency="USD", refresh_hours=12)),
            patch("aos.tasks.fx.get_fx_api_key", return_value="test-token"),
            patch("aos.tasks.fx.urllib.request.urlopen") as network,
        ):
            update_exchange_rates()
        network.assert_not_called()
