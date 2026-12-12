from unittest import TestCase
from unittest.mock import Mock

from rest_framework.exceptions import ValidationError
from apps.channels.preview_stats import save_preview_stats


class PreviewStatsTests(TestCase):
    def test_browser_metrics_replace_old_sample_without_provider_urls(self):
        stream = Mock(stream_stats={"ffmpeg_output_bitrate": 3000})
        save_preview_stats(stream, {"width": 1920, "height": 1080, "source_fps": 25,
                                    "downloaded_kbps": 3401.5, "variant_kbps": 3500,
                                    "license_url": "ignored"})
        self.assertEqual(stream.stream_stats["resolution"], "1920x1080")
        self.assertEqual(stream.stream_stats["downloaded_kbps"], 3401.5)
        self.assertEqual(stream.stream_stats["variant_kbps"], 3500)
        self.assertNotIn("license_url", stream.stream_stats)
        self.assertNotIn("ffmpeg_output_bitrate", stream.stream_stats)
        stream.save.assert_called_once()

    def test_invalid_sample_does_not_overwrite_stats(self):
        stream = Mock()
        with self.assertRaises(ValidationError):
            save_preview_stats(stream, {"width": 0, "height": 0})
        stream.save.assert_not_called()
