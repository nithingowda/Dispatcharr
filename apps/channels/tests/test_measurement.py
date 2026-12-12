import functools
import http.server
import shutil
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from apps.channels import measurement


class MeasurementTests(unittest.TestCase):
    def test_two_workers_never_scan_together(self):
        redis = Mock()
        mutex = threading.Lock()
        redis.lock.return_value.acquire.side_effect = lambda: mutex.acquire(blocking=False)
        redis.lock.return_value.release.side_effect = mutex.release
        redis.zrange.return_value = ["5"]
        pipe = redis.pipeline.return_value
        pipe.__enter__ = Mock(return_value=pipe)
        pipe.__exit__ = Mock(return_value=False)
        started, finish = threading.Event(), threading.Event()

        def run_scan(*args):
            started.set()
            return finish.wait(3)

        with patch.object(measurement, "scan", side_effect=run_scan) as scan:
            first = threading.Thread(target=measurement.process_one, args=(redis,))
            first.start()
            try:
                self.assertTrue(started.wait(2))
                self.assertFalse(measurement.process_one(redis))
            finally:
                finish.set()
                first.join()
            scan.assert_called_once_with(5, redis)

    def test_busy_worker_leaves_queue_untouched(self):
        redis = Mock()
        redis.lock.return_value.acquire.return_value = False
        self.assertFalse(measurement.process_one(redis))
        redis.zrange.assert_not_called()

    def test_one_job_per_lock_and_release_on_timeout(self):
        redis = Mock()
        redis.zrange.return_value = ["42"]
        pipe = redis.pipeline.return_value
        pipe.__enter__ = Mock(return_value=pipe)
        pipe.__exit__ = Mock(return_value=False)
        with patch.object(measurement, "scan", side_effect=TimeoutError) as scan:
            measurement.process_one(redis)
            scan.assert_called_once_with(42, redis)
        redis.zrange.assert_called_once_with(measurement.QUEUE, 0, 0)
        pipe.zrem.assert_called_once_with(measurement.QUEUE, 42)
        redis.lock.return_value.release.assert_called_once()

    def test_reject_local_file(self):
        self.assertEqual(measurement.measure("file:///tmp/video", None), {})

    @unittest.skipUnless(shutil.which("ffmpeg"), "FFmpeg unavailable")
    def test_http_remux(self):
        with tempfile.TemporaryDirectory() as folder:
            subprocess.run([
                "ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i",
                "testsrc2=size=320x180:rate=25", "-f", "lavfi", "-i", "sine",
                "-t", "8", "-map", "0:v", "-map", "1:a", "-map", "1:a",
                "-metadata:s:a:0", "language=eng", "-metadata:s:a:1", "language=kan",
                "-c:v", "mpeg2video", "-c:a", "ac3", "-f", "mpegts", folder + "/test.ts",
            ], check=True, timeout=20)
            handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=folder)
            with http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    stats = measurement.measure(f"http://127.0.0.1:{server.server_port}/test.ts", None)
                finally:
                    server.shutdown()
                    thread.join()
            self.assertEqual(stats["resolution"], "320x180")
            self.assertEqual(stats["source_fps"], 25)
            self.assertEqual(stats["audio_codec"], "ac3")
            self.assertEqual(len(stats["audio_streams"]), 2)
            self.assertGreater(stats["ffmpeg_output_bitrate"], 0)
