"""Pure contract tests for explicit Chat location-sharing inputs."""
from __future__ import annotations
import unittest

from aos.services.chat.errors import ChatError
from aos.services.chat.location_validation import (
    DURATIONS,
    location_coordinates,
    validate_location_share,
)


class TestChatLocationValidation(unittest.TestCase):
    def test_static_location_snapshot_accepts_no_caption(self):
        result = validate_location_share({"kind": "static", "latitude": -4.04350001, "longitude": 39.6682})
        self.assertEqual(result["kind"], "static")
        self.assertEqual(result["latitude"], -4.0435)
        self.assertIsNone(result["duration_seconds"])
        self.assertIsNone(result["label"])

    def test_live_location_requires_exact_authorized_durations(self):
        self.assertEqual(DURATIONS, {900, 3600, 28800})
        for seconds in sorted(DURATIONS):
            with self.subTest(duration=seconds):
                self.assertEqual(validate_location_share({"kind": "live", "latitude": 0, "longitude": 0,
                                                          "duration_seconds": seconds})["duration_seconds"], seconds)
        for seconds in (None, 1, 901, 86400, "900", True, 900.0):
            with self.subTest(invalid=seconds), self.assertRaises(ChatError):
                validate_location_share({"kind": "live", "latitude": 0, "longitude": 0,
                                         "duration_seconds": seconds})

    def test_static_disallows_a_timer(self):
        with self.assertRaises(ChatError):
            validate_location_share({"kind": "static", "latitude": 0, "longitude": 0,
                                     "duration_seconds": 900})

    def test_coordinates_require_finite_wgs84_ranges(self):
        for x, y in [(91, 0), (-91, 0), (0, 181), (0, -181), (float("nan"), 0),
                     (float("inf"), 0), (None, 0), (0, None), ("bogus", 2)]:
            with self.subTest(latitude=x, longitude=y), self.assertRaises(ChatError):
                location_coordinates({"latitude": x, "longitude": y})

    def test_accuracy_is_finite_and_bounded(self):
        for accuracy in (-1, float("nan"), float("inf"), 10001, "bad", True):
            with self.subTest(accuracy=accuracy), self.assertRaises(ChatError):
                location_coordinates({"latitude": 0, "longitude": 0, "accuracy_m": accuracy})
        self.assertEqual(location_coordinates({"latitude": 0, "longitude": 0, "accuracy_m": 50})["accuracy_m"], 50)

    def test_unknown_fields_fail_closed(self):
        for payload in ({"kind": "static", "latitude": 0, "longitude": 0, "tracking_enabled": True},
                        {"kind": "live", "latitude": 0, "longitude": 0, "duration_seconds": 900,
                         "recipient_override": "someone"}):
            with self.assertRaises(ChatError):
                validate_location_share(payload)

    def test_label_is_bounded(self):
        with self.assertRaises(ChatError):
            validate_location_share({"kind": "static", "latitude": 0, "longitude": 0, "label": "L" * 161})


if __name__ == "__main__":
    unittest.main()
