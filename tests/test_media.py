import time
import unittest

import requests

from cxapi.exception import APIError
from resolver.media import MediaPlayResolver


class FakeVideo:
    title = "fake"

    def __init__(self, duration, start_time=0, failures=0):
        self.duration = duration
        self.start_time = start_time
        self.failures = failures
        self.reports = []

    def play_report(self, t):
        if self.failures:
            self.failures -= 1
            raise requests.ConnectionError("net")
        self.reports.append(t)
        return {"isPassed": t >= self.duration}


class MediaTest(unittest.TestCase):
    def test_reports_follow_real_time(self):
        video = FakeVideo(duration=120)
        started = time.monotonic()
        self.assertTrue(MediaPlayResolver(video, speed=60, report_rate=58).execute())
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 4.5)
        self.assertEqual(video.reports[0], 0)
        self.assertEqual(video.reports[-1], 120)
        gaps = [b - a for a, b in zip(video.reports, video.reports[1:])]
        self.assertTrue(all(g >= 58 or b == 120 for g, b in zip(gaps, video.reports[1:])), video.reports)

    def test_network_error_is_retried(self):
        video = FakeVideo(duration=30, failures=1)
        self.assertTrue(MediaPlayResolver(video, speed=60, report_rate=58).execute())
        self.assertEqual(video.reports[-1], 30)

    def test_resume_from_start_time(self):
        video = FakeVideo(duration=100, start_time=90)
        self.assertTrue(MediaPlayResolver(video, speed=20, report_rate=58).execute())
        self.assertEqual(video.reports[0], 90)


if __name__ == "__main__":
    unittest.main()
