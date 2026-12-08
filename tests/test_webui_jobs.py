"""WebUI JobManager 测试：子进程替换为本地小脚本，不访问网络。"""

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import webui

SCRIPT = r"""
import json, os, sys, time
path = os.environ["CXKITTY_PROGRESS_PATH"]
seconds = float(sys.argv[1])
os.makedirs(os.path.dirname(path), exist_ok=True)
json.dump({"raw_state": "running", "managed": True, "chapters": {"total": 4, "finished": 1, "pending": 3},
           "active_tasks": {"t1": {"type": "video", "title": "v", "percent": 50}}}, open(path, "w"))
print("hello", flush=True)
time.sleep(seconds)
print("bye", flush=True)
sys.exit(int(sys.argv[2]))
"""


class JobManagerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.patches = [
            mock.patch.object(webui, "JOBS_ROOT", root),
            mock.patch.object(
                webui.JobRecord,
                "command",
                lambda job: [sys.executable, "-c", SCRIPT, *job.course.split(":")[1:]],
            ),
        ]
        for patch in self.patches:
            patch.start()
            self.addCleanup(patch.stop)
        self.root = root

    def wait_for(self, manager, predicate, timeout=10):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if predicate({job["job_id"]: job for job in manager.list_snapshots()}):
                return
            time.sleep(0.05)
        self.fail(f"timeout: {manager.list_snapshots()}")

    def test_limits_queue_and_completion(self):
        manager = webui.JobManager(max_jobs=2, max_per_account=1)
        result = manager.start_many([
            {"puid": "1", "course": "a:0.5:0"},
            {"puid": "1", "course": "b:0.1:0"},
            {"puid": "2", "course": "c:0.5:3"},
        ])
        states = [job["state"] for job in result["accepted"]]
        self.assertEqual(states, ["running", "queued", "running"])  # 单账号上限 1
        dup = manager.start_many([{"puid": "1", "course": "a:0.5:0"}])
        self.assertEqual(dup["rejected"][0]["code"], "duplicate_active")
        self.wait_for(manager, lambda jobs: all(j["state"] in webui.TERMINAL_JOB_STATES for j in jobs.values()))
        by_course = {job["course"]: job for job in manager.list_snapshots()}
        self.assertEqual(by_course["a:0.5:0"]["state"], "completed")
        self.assertEqual(by_course["b:0.1:0"]["state"], "completed")
        self.assertEqual(by_course["c:0.5:3"]["state"], "failed")
        logs = manager.logs(by_course["a:0.5:0"]["job_id"])
        self.assertEqual([line["text"] for line in logs["lines"]], ["hello", "bye"])
        progress = webui.job_with_progress(by_course["a:0.5:0"])
        self.assertEqual(progress["percent"], 100.0)

    def test_progress_percent_and_stop_retry(self):
        manager = webui.JobManager(max_jobs=2, max_per_account=2)
        job = manager.start_many([{"puid": "1", "course": "x:30:0"}])["accepted"][0]
        self.wait_for(manager, lambda jobs: (self.root / job["job_id"] / "progress.json").exists())
        snapshot = webui.job_with_progress(manager.get_snapshot(job["job_id"]))
        self.assertAlmostEqual(snapshot["percent"], 37.5)  # (1 + 0.5) / 4
        stopped = manager.stop_job(job["job_id"])
        self.assertEqual(stopped["state"], "cancelled")
        retried = manager.retry(job["job_id"])
        self.assertIn(retried["state"], ("running", "starting"))
        manager.stop_all()

    def test_history_persisted(self):
        manager = webui.JobManager()
        job = manager.start_many([{"puid": "9", "course": "h:0.1:0"}])["accepted"][0]
        self.wait_for(manager, lambda jobs: jobs[job["job_id"]]["state"] == "completed")
        fresh = webui.JobManager()
        self.assertEqual(fresh.load_history(), 1)
        restored = fresh.get_snapshot(job["job_id"])
        self.assertEqual(restored["state"], "completed")
        self.assertEqual([line["text"] for line in fresh.logs(job["job_id"])["lines"]], ["hello", "bye"])
        self.assertEqual(fresh.clear_history()["removed"], 1)

    def test_running_jobs_become_interrupted_after_restart(self):
        job_dir = self.root / ("a" * 32)
        job_dir.mkdir()
        (job_dir / "job.json").write_text(json.dumps({"job_id": "a" * 32, "puid": 1, "course": "0", "state": "running", "created_at": "x"}))
        manager = webui.JobManager()
        manager.load_history()
        self.assertEqual(manager.get_snapshot("a" * 32)["state"], "interrupted")


class ProgressNormalizeTest(unittest.TestCase):
    def test_legacy_v2_file(self):
        progress = webui.normalize_progress({"state": "running", "task": {"type": "video", "title": "t", "percent": 40},
                                             "chapter": {"index": 3, "total": 10}})
        self.assertEqual(progress["active_tasks"][0]["title"], "t")
        self.assertEqual(progress["chapters"]["total"], 10)

    def test_garbage(self):
        progress = webui.normalize_progress({"active_tasks": [1, 2], "chapters": "x", "counters": None})
        self.assertEqual(progress["active_tasks"], [])


if __name__ == "__main__":
    unittest.main()
