from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock

from rest_framework.exceptions import ValidationError
from apps.channels.browser_measurement import browser_measurement


class BrowserMeasurementTests(TestCase):
    def setUp(self):
        self.stream = Mock(pk=10)
        self.channel = Mock(pk=2)
        self.redis = Mock()
        self.redis.get.return_value = "browser:1:2:10:token"
        self.request = SimpleNamespace(user=Mock(pk=1), data={"lease": self.redis.get.return_value})

    def finish(self):
        return browser_measurement(self.request, self.channel, self.stream, self.redis)

    def test_save_only_playback_fields(self):
        self.request.data["stats"] = dict(width=1920, height=1080, source_fps=25,
                                          downloaded_kbps=3145, license_url="ignored")
        self.assertEqual(self.finish().data["state"], "done")
        self.assertEqual(self.stream.stream_stats["resolution"], "1920x1080")
        self.assertNotIn("license_url", self.stream.stream_stats)
        self.redis.eval.assert_called_once()

    def test_cancel_keeps_old_stats(self):
        self.assertEqual(self.finish().data["state"], "cancelled")
        self.stream.save.assert_not_called()
        self.redis.eval.assert_called_once()

    def test_stale_result_cannot_release_another_scan(self):
        self.redis.get.return_value = "other"
        self.assertEqual(self.finish().status_code, 409)
        self.redis.eval.assert_not_called()
        self.stream.save.assert_not_called()

    def test_invalid_dimensions_release_slot(self):
        self.request.data["stats"] = {"width": 0, "height": 0}
        with self.assertRaises(ValidationError):
            self.finish()
        self.redis.eval.assert_called_once()
        self.stream.save.assert_not_called()
