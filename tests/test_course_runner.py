"""CourseRunner 行为测试：不访问网络，用假章节/任务点验证调度逻辑。"""

import threading
import time
import unittest
from types import SimpleNamespace
from unittest import mock

import config
import course_runner
from cxapi import PointDocumentDto, PointVideoDto, PointWorkDto
from cxapi.exception import ChapterNotOpened
from runtime_progress import RuntimeProgress


def make_point(cls, chapter, card, title, *, need=True, locked_until=None, state=None):
    point = cls.__new__(cls)
    point.knowledge_id = chapter
    point.card_index = card
    point.title = title
    point.work_id = f"w{chapter}{card}"
    point._need = need
    point._state = state

    def fetch_attachment():
        if locked_until is not None and not locked_until():
            raise ChapterNotOpened("章节未开放")
        point.attachment = {}

    point.fetch_attachment = fetch_attachment
    point.parse_attachment = lambda: point._need
    point.fetch = lambda: True
    point.fetch_all = lambda: []
    return point


class FakeChap:
    def __init__(self, chapters_points):
        self.name = "测试课程"
        self.points = chapters_points
        self.chapters = [
            SimpleNamespace(
                label=f"{i + 1}", name=f"第{i + 1}章", chapter_id=i, point_total=len(p), point_finished=0
            )
            for i, p in enumerate(chapters_points)
        ]
        self.refreshed = []

    def __len__(self):
        return len(self.chapters)

    def __getitem__(self, index):
        return self.points[index]

    def fetch_point_status(self):
        pass

    def refresh_chapter(self, index):
        self.refreshed.append(index)


class FakeResolver:
    log = []
    active = {"video": 0, "light": 0}
    peak = {"video": 0, "light": 0}
    lock = threading.Lock()
    fail_titles = set()

    def __init__(self, kind, dto, progress_callback=None, **_):
        self.kind = kind
        self.dto = dto
        self.cb = progress_callback

    def execute(self):
        lane = "video" if self.kind == "video" else "light"
        with FakeResolver.lock:
            FakeResolver.active[lane] += 1
            FakeResolver.peak[lane] = max(FakeResolver.peak[lane], FakeResolver.active[lane])
        if self.cb:
            self.cb(task_type=self.kind, title=self.dto.title, current=1, total=2, percent=50, unit="")
        time.sleep(0.05)
        with FakeResolver.lock:
            FakeResolver.active[lane] -= 1
            FakeResolver.log.append(self.dto.title)
        if self.dto.title in FakeResolver.fail_titles:
            raise RuntimeError("boom")
        return True


class CourseRunnerTest(unittest.TestCase):
    def setUp(self):
        FakeResolver.log = []
        FakeResolver.active = {"video": 0, "light": 0}
        FakeResolver.peak = {"video": 0, "light": 0}
        FakeResolver.fail_titles = set()
        patches = [
            mock.patch.object(course_runner, "MediaPlayResolver", lambda media_dto, **kw: FakeResolver("video", media_dto, **kw)),
            mock.patch.object(course_runner, "DocumentResolver", lambda document_dto, **kw: FakeResolver("document", document_dto, **kw)),
            mock.patch.object(course_runner, "QuestionResolver", lambda exam_dto, **kw: FakeResolver("work", exam_dto, **kw)),
            mock.patch.object(config, "VIDEO_WAIT", 0),
            mock.patch.object(config, "DOCUMENT_WAIT", 0),
            mock.patch.object(config, "WORK_WAIT", 0),
            mock.patch.object(config, "WORK_EN", True),
            mock.patch.object(config, "VIDEO_EN", True),
            mock.patch.object(config, "DOCUMENT_EN", True),
            mock.patch.dict(config.WORK, {"export": False}),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        self.progress = RuntimeProgress(path=None)
        self.progress._write_locked = lambda: None

    def run_course(self, chap, **kw):
        runner = course_runner.CourseRunner(chap, progress=self.progress, video_lanes=1, light_lanes=2, scan_workers=3, **kw)
        return runner, runner.run()

    def test_parallel_lanes_and_order(self):
        chap = FakeChap([
            [make_point(PointVideoDto, 0, 0, "v1"), make_point(PointDocumentDto, 0, 1, "d1")],
            [make_point(PointVideoDto, 1, 0, "v2"), make_point(PointWorkDto, 1, 1, "w2")],
            [make_point(PointVideoDto, 2, 0, "v3"), make_point(PointDocumentDto, 2, 1, "d3")],
        ])
        runner, ok = self.run_course(chap)
        self.assertTrue(ok, runner.failures)
        self.assertEqual(FakeResolver.peak["video"], 1)  # 视频单通道
        self.assertGreaterEqual(FakeResolver.peak["light"], 1)
        videos = [t for t in FakeResolver.log if t.startswith("v")]
        self.assertEqual(videos, ["v1", "v2", "v3"])  # 视频按章节顺序
        self.assertEqual(len(FakeResolver.log), 6)
        self.assertTrue(all(c.point_finished == c.point_total for c in chap.chapters))
        self.assertEqual(self.progress.snapshot()["active_tasks"], {})

    def test_failure_is_isolated(self):
        FakeResolver.fail_titles = {"v1"}
        chap = FakeChap([[make_point(PointVideoDto, 0, 0, "v1")], [make_point(PointVideoDto, 1, 0, "v2")]])
        runner, ok = self.run_course(chap)
        self.assertFalse(ok)
        self.assertIn("v2", FakeResolver.log)
        self.assertEqual(len(runner.failures), 1)
        self.assertEqual(self.progress.snapshot()["counters"]["failed_tasks"], 1)

    def test_skip_finished_and_empty_chapters(self):
        chap = FakeChap([[make_point(PointVideoDto, 0, 0, "v1")], [], [make_point(PointVideoDto, 2, 0, "v3")]])
        chap.chapters[0].point_finished = 1
        called = []
        original = chap.__getitem__
        with mock.patch.object(FakeChap, "__getitem__", lambda self, i: (called.append(i), original(i))[1]):
            runner, ok = self.run_course(chap)
        self.assertTrue(ok)
        self.assertEqual(called, [2])

    def test_locked_chapters_unlock_sequentially(self):
        done = set()
        unlocked = lambda need: (lambda: need in done)
        chap = FakeChap([
            [make_point(PointVideoDto, 0, 0, "v1")],
            [make_point(PointVideoDto, 1, 0, "v2", locked_until=unlocked("v1"))],
            [make_point(PointVideoDto, 2, 0, "v3", locked_until=unlocked("v2"))],
        ])
        original_execute = FakeResolver.execute

        def execute(resolver):
            result = original_execute(resolver)
            done.add(resolver.dto.title)
            return result

        with mock.patch.object(FakeResolver, "execute", execute):
            runner, ok = self.run_course(chap)
        self.assertTrue(ok, runner.failures)
        self.assertEqual(FakeResolver.log, ["v1", "v2", "v3"])

    def test_permanently_locked_chapter_reports_failure(self):
        chap = FakeChap([[make_point(PointVideoDto, 0, 0, "v1", locked_until=lambda: False)]])
        runner, ok = self.run_course(chap)
        self.assertFalse(ok)
        self.assertTrue(any("未开放" in f for f in runner.failures))


if __name__ == "__main__":
    unittest.main()
