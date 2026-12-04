from __future__ import annotations

from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import MagicMock, patch

from aos.services.shorts import service
from aos.services.shorts.endpoints import ENDPOINT_SPECS
from aos.services.shorts.errors import ShortsError, ShortsConflictError
from aos.services.shorts.validation import parse_volume
from aos.services import video_processing_service


class TestShortsAudioVolume(TestCase):
    def test_public_contract_and_bounds(self):
        for endpoint in ('create_short', 'update_short'):
            self.assertTrue({'original_sound_volume', 'added_sound_volume'} <= ENDPOINT_SPECS[endpoint].fields)
        for value in (0, 0.25, '0', '0.5', 1):
            self.assertEqual(parse_volume(value, field='volume'), float(value))
        for value in (True, None, '', -0.1, 1.1, 'NaN', 'inf', [], {}):
            with self.subTest(value=value), self.assertRaises(ShortsError):
                parse_volume(value, field='volume')

    def test_partial_draft_update_preserves_other_track_and_invalidates_generation(self):
        doc = SimpleNamespace(name='short', content_type='Video', lifecycle_status='Draft',
                              processing_status='Queued', processing_generation=3,
                              original_sound_volume=0.8, processing_error=None)
        relation = SimpleNamespace(name='relation', sound='sound', volume=0.4, is_original_audio=0)
        with patch.object(service.frappe, 'db', new_callable=MagicMock) as db, patch.object(service, '_replace_sound') as replace:
            db.get_value.return_value = relation
            self.assertTrue(service._update_audio_settings(doc, 'owner', {'added_sound_volume': 0}))
            replace.assert_called_once_with('short', 'sound', volume=0.0)
            self.assertEqual(doc.original_sound_volume, 0.8)
            self.assertEqual(doc.processing_generation, 4)
            self.assertEqual(doc.processing_status, 'Queued')
            db.sql.assert_called_once()
            replace.reset_mock()
            self.assertTrue(service._update_audio_settings(doc, 'owner', {'original_sound_volume': 0}))
            self.assertEqual(doc.original_sound_volume, 0.0)
            replace.assert_not_called()

    def test_volume_only_edit_rejects_invalid_states_and_no_selected_sound(self):
        doc = SimpleNamespace(name='short', content_type='Video', lifecycle_status='Processing')
        with self.assertRaises(ShortsConflictError):
            service._update_audio_settings(doc, 'owner', {'original_sound_volume': 0})
        doc.lifecycle_status = 'Draft'
        with patch.object(service.frappe, 'db', new_callable=MagicMock) as db:
            db.get_value.return_value = None
            with self.assertRaises(ShortsError):
                service._update_audio_settings(doc, 'owner', {'added_sound_volume': 0})
        with self.assertRaises(ShortsError):
            service._requested_audio_volumes({'original_sound_volume': 0}, 'Photo')

    def test_processing_sound_input_keeps_zero(self):
        row = SimpleNamespace(sound='sound', start_ms=0, duration_ms=0, volume=0.0,
                              is_original_audio=0, sound_media='media', status='active', reuse_allowed=1)
        with patch.object(video_processing_service.frappe, 'db', new_callable=MagicMock) as db, patch.object(video_processing_service, '_media_input', return_value={}):
            db.sql.return_value = [row]
            self.assertEqual(video_processing_service._sound_input('short')['volume'], 0.0)
