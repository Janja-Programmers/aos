"""Selected Sound timing contract and update-state regression tests."""
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import MagicMock, patch

from aos.services.shorts import service
from aos.services.shorts.endpoints import ENDPOINT_SPECS
from aos.services.shorts.errors import ShortsError, ShortsConflictError
from aos.services.shorts.validation import parse_sound_trim


class TestShortsSoundTrim(TestCase):
    def test_contract_and_strict_range(self):
        for name in ('create_short', 'update_short'):
            self.assertTrue({'sound_start_ms', 'sound_end_ms'} <= ENDPOINT_SPECS[name].fields)
        self.assertIsNone(parse_sound_trim({}))
        self.assertEqual(parse_sound_trim({'sound_start_ms': '5000', 'sound_end_ms': 15000}), (5000, 15000))
        self.assertEqual(parse_sound_trim({'sound_start_ms': 0, 'sound_end_ms': 0}), (0, 0))
        for start, end in [(None, 1), (True, 1), (0, False), (0, 1.5), (-1, 10), (5, 5), (10, 1), (0, 600001)]:
            with self.subTest(start=start, end=end), self.assertRaises(ShortsError):
                parse_sound_trim({'sound_start_ms': start, 'sound_end_ms': end})
        with self.assertRaises(ShortsError):
            parse_sound_trim({'sound_start_ms': 0})

    def test_selected_sound_duration_is_authoritative(self):
        with patch.object(service.frappe, 'db', new_callable=MagicMock) as db, patch.object(service, '_validate_sound'):
            db.get_value.return_value = 20.5
            self.assertEqual(service._validate_selected_trim('sound', (1000, 20500)), (1000, 19500))
            for end in (20501, 600000):
                with self.assertRaises(ShortsError):
                    service._validate_selected_trim('sound', (0, end))
            db.get_value.return_value = None
            with self.assertRaises(ShortsError):
                service._validate_selected_trim('sound', (0, 1))
            self.assertEqual(service._validate_selected_trim('sound', (0, 0)), (0, 0))
            with self.assertRaises(ShortsError):
                service._validate_selected_trim(None, (0, 1))

    def test_trim_update_preserves_gain_and_invalidates_only_video(self):
        for content_type in ('Video', 'Photo'):
            with self.subTest(content_type=content_type):
                doc = SimpleNamespace(name='short', content_type=content_type, lifecycle_status='Draft',
                                      processing_status='Queued' if content_type == 'Video' else 'Not Required',
                                      processing_generation=3, original_sound_volume=0.8, processing_error=None)
                relation = SimpleNamespace(name='relation', sound='sound', volume=0.0,
                                           is_original_audio=0, start_ms=0, duration_ms=0)
                with patch.object(service.frappe, 'db', new_callable=MagicMock) as db, patch.object(service, '_validate_sound'), patch.object(service, '_replace_sound') as replace:
                    db.get_value.side_effect = [relation, 20.0]
                    self.assertTrue(service._update_audio_settings(doc, 'owner', {'sound_start_ms': 5000, 'sound_end_ms': 15000}))
                    replace.assert_called_once_with('short', 'sound', volume=None, timing=(5000, 10000))
                    self.assertEqual(doc.original_sound_volume, 0.8)
                    self.assertEqual(doc.processing_generation, 4 if content_type == 'Video' else 3)
                    self.assertEqual(db.sql.call_count, 1 if content_type == 'Video' else 0)

    def test_same_sound_timing_persisted_without_replacing_relation(self):
        relation = SimpleNamespace(name='relation', sound='sound', is_original_audio=0)
        with patch.object(service.frappe, 'db', new_callable=MagicMock) as db:
            db.get_value.return_value = relation
            service._replace_sound('short', 'sound', timing=(5000, 10000))
            db.set_value.assert_called_once_with('AOS Short Sound', 'relation', {'start_ms': 5000, 'duration_ms': 10000})
            db.set_value.reset_mock()
            service._replace_sound('short', 'sound', timing=(0, 0))
            db.set_value.assert_called_once_with('AOS Short Sound', 'relation', {'start_ms': 0, 'duration_ms': 0})

    def test_video_state_and_no_sound_rejection(self):
        doc = SimpleNamespace(name='short', content_type='Video', lifecycle_status='Published')
        timing = {'sound_start_ms': 0, 'sound_end_ms': 1000}
        with self.assertRaises(ShortsConflictError):
            service._update_audio_settings(doc, 'owner', timing)
        doc.lifecycle_status = 'Draft'
        with patch.object(service.frappe, 'db', new_callable=MagicMock) as db:
            db.get_value.return_value = None
            with self.assertRaises(ShortsError):
                service._update_audio_settings(doc, 'owner', timing)
