"""运行时结构化进度记录。

每次运行（WebUI 托管任务或命令行运行）各写一份独立 JSON 文件，供 WebUI 读取。
写入先生成临时文件再 ``os.replace``，读取端永远看到完整文件；高频更新会被合并，
最多每 ``MIN_WRITE_INTERVAL`` 秒落盘一次，终态立即落盘。
进度记录属于旁路能力，任何文件系统异常都不会影响主任务。
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

SCHEMA_VERSION = 3
MIN_WRITE_INTERVAL = 0.5


def _percent(current: float, total: float) -> float:
    if total <= 0:
        return 0.0
    return round(min(100.0, max(0.0, current * 100.0 / total)), 2)


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _safe_run_id(value: str) -> str:
    """将运行 ID 约束为可安全用作文件名的短字符串。"""
    cleaned = "".join(
        character if character.isalnum() or character in "-_" else "_" for character in value
    )
    cleaned = cleaned.strip("_-")[:96]
    return cleaned or uuid.uuid4().hex


def _account_index_from_env() -> int | None:
    value = os.environ.get("CXKITTY_ACCOUNT_INDEX")
    if value is None:
        return None
    try:
        return int(value)
    except ValueError:
        return None


def project_root() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def _empty_task() -> dict[str, Any]:
    return {"type": "", "title": "", "current": 0, "total": 0, "percent": 0.0, "unit": ""}


class RuntimeProgress:
    """维护并原子写入每次运行独立的进度文件。

    结构说明：
    - ``task``：最近一次更新的任务（兼容旧版前端的单任务视图）
    - ``active_tasks``：课程内并行执行的全部活动任务
    """

    def __init__(self, path: Path | None = None) -> None:
        env_run_id = os.environ.get("CXKITTY_RUN_ID")
        self.run_id = _safe_run_id(env_run_id or uuid.uuid4().hex)
        self.job_id = os.environ.get("CXKITTY_JOB_ID") or self.run_id
        os.environ.setdefault("CXKITTY_RUN_ID", self.run_id)
        progress_path = os.environ.get("CXKITTY_PROGRESS_PATH")
        if path is not None:
            self.path = Path(path)
        elif progress_path:
            configured = Path(progress_path).expanduser()
            self.path = configured if configured.is_absolute() else project_root() / configured
        else:
            self.path = project_root() / "logs" / "runtime" / "runs" / f"{self.run_id}.json"
        self._lock = threading.RLock()
        self._status = self._new_status()
        self._last_write = 0.0
        self._timer: threading.Timer | None = None

    def _new_status(self) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "job_id": self.job_id,
            "run_id": self.run_id,
            "managed": bool(os.environ.get("CXKITTY_PROGRESS_PATH")),
            "running": False,
            "state": "idle",
            "raw_state": "idle",
            "pid": os.getpid(),
            "account_index": _account_index_from_env(),
            "account_name": "",
            "started_at": None,
            "finished_at": None,
            "exit_code": None,
            "sequence": 0,
            "last_update": "",
            "message": "等待任务启动",
            "selection": "",
            "batch": {"current": 0, "total": 0, "completed": 0, "failed": 0, "percent": 0.0},
            "course": {"name": "", "index": 0, "total": 0},
            "chapter": {"label": "", "name": "", "index": 0, "total": 0},
            "chapters": {"total": 0, "finished": 0, "pending": 0},
            "task": _empty_task(),
            "active_tasks": {},
            "counters": {"videos": 0, "documents": 0, "questions": 0, "failed_tasks": 0},
        }

    # ------------------------------------------------------------------ 写入

    def _mutate(self, callback: Callable[[dict[str, Any]], None], *, force: bool = False) -> None:
        try:
            with self._lock:
                callback(self._status)
                self._status["sequence"] += 1
                self._status["last_update"] = _now()
                self._schedule_write_locked(force)
        except Exception:
            # 进度只是观测旁路，绝不能反向中断课程任务。
            return

    def _schedule_write_locked(self, force: bool) -> None:
        elapsed = time.monotonic() - self._last_write
        if force or elapsed >= MIN_WRITE_INTERVAL:
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None
            self._write_locked()
            return
        if self._timer is None:
            self._timer = threading.Timer(MIN_WRITE_INTERVAL - elapsed, self._flush)
            self._timer.daemon = True
            self._timer.start()

    def _flush(self) -> None:
        with self._lock:
            self._timer = None
            self._write_locked()

    def _write_locked(self) -> None:
        self._last_write = time.monotonic()
        temp_path: Path | None = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=self.path.parent,
                prefix=f".{self.path.name}.",
                suffix=".tmp",
                delete=False,
            ) as temp_file:
                temp_path = Path(temp_file.name)
                json.dump(self._status, temp_file, ensure_ascii=False, separators=(",", ":"))
            os.replace(temp_path, self.path)
            temp_path = None
        except Exception:
            pass
        finally:
            if temp_path is not None:
                try:
                    temp_path.unlink(missing_ok=True)
                except OSError:
                    pass

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return json.loads(json.dumps(self._status))

    # ------------------------------------------------------------------ 生命周期

    def start(self, selection: str, batch_total: int, *, account_name: str = "") -> None:
        def apply(status: dict[str, Any]) -> None:
            # main.py 会在初始化和解析选择器后各调用一次 start；第二次只补全批次信息。
            if status["started_at"] is None:
                status.update(
                    {
                        "running": True,
                        "state": "running",
                        "raw_state": "running",
                        "started_at": _now(),
                        "message": "任务已启动",
                    }
                )
            status["selection"] = str(selection)
            status["batch"]["total"] = max(0, int(batch_total))
            if account_name:
                status["account_name"] = str(account_name)

        self._mutate(apply, force=True)

    def update_batch(
        self, *, current: int, total: int, completed: int, failed: int, message: str
    ) -> None:
        def apply(status: dict[str, Any]) -> None:
            status["batch"] = {
                "current": max(0, int(current)),
                "total": max(0, int(total)),
                "completed": max(0, int(completed)),
                "failed": max(0, int(failed)),
                "percent": _percent(completed + failed, total),
            }
            status["message"] = message

        self._mutate(apply)

    def update_course(self, *, name: str, index: int, total: int) -> None:
        def apply(status: dict[str, Any]) -> None:
            status["course"] = {"name": str(name), "index": max(0, int(index)), "total": max(0, int(total))}
            status["chapter"] = {"label": "", "name": "", "index": 0, "total": 0}
            status["chapters"] = {"total": 0, "finished": 0, "pending": 0}
            status["task"] = _empty_task()
            status["active_tasks"] = {}
            status["message"] = f"正在处理 {name}"

        self._mutate(apply)

    def update_chapter(self, *, label: str, name: str, index: int, total: int) -> None:
        def apply(status: dict[str, Any]) -> None:
            status["chapter"] = {
                "label": str(label),
                "name": str(name),
                "index": max(0, int(index)),
                "total": max(0, int(total)),
            }
            status["message"] = f"正在处理章节 {label} {name}"

        self._mutate(apply)

    def update_chapter_stats(self, *, total: int, finished: int, pending: int) -> None:
        def apply(status: dict[str, Any]) -> None:
            status["chapters"] = {
                "total": max(0, int(total)),
                "finished": max(0, int(finished)),
                "pending": max(0, int(pending)),
            }

        self._mutate(apply)

    def update_task(
        self,
        *,
        task_type: str,
        title: str,
        current: float,
        total: float,
        percent: float,
        unit: str,
        message: str = "",
        counter: str | None = None,
        counter_increment: int = 0,
        task_id: str | None = None,
        chapter: str = "",
    ) -> None:
        def apply(status: dict[str, Any]) -> None:
            task = {
                "type": str(task_type),
                "title": str(title),
                "current": max(0, int(current)),
                "total": max(0, int(total)),
                "percent": round(min(100.0, max(0.0, float(percent))), 2),
                "unit": str(unit),
            }
            status["task"] = task
            if task_id:
                previous = status["active_tasks"].get(task_id, {})
                status["active_tasks"][task_id] = {
                    **task,
                    "id": task_id,
                    "chapter": chapter or previous.get("chapter", ""),
                    "message": str(message) or previous.get("message", ""),
                    "started_at": previous.get("started_at") or _now(),
                }
            if message:
                status["message"] = str(message)
            if counter in status["counters"] and counter_increment:
                status["counters"][counter] += int(counter_increment)

        self._mutate(apply)

    def end_task(self, task_id: str, *, failed: bool = False) -> None:
        def apply(status: dict[str, Any]) -> None:
            status["active_tasks"].pop(task_id, None)
            if failed:
                status["counters"]["failed_tasks"] += 1

        self._mutate(apply)

    def task_reporter(self, task_id: str, chapter: str = "") -> Callable[..., None]:
        """返回绑定了任务 ID 的进度回调，供并行任务的解决器使用。"""

        def report(**kwargs: Any) -> None:
            self.update_task(task_id=task_id, chapter=chapter, **kwargs)

        return report

    def finish(
        self,
        state: str,
        message: str,
        *,
        completed: int,
        failed: int,
        exit_code: int | None = None,
    ) -> None:
        def apply(status: dict[str, Any]) -> None:
            resolved = exit_code
            if resolved is None:
                resolved = {"completed": 0, "interrupted": 130, "failed": 1}.get(state)
            status["running"] = False
            status["state"] = "failed" if state == "interrupted" else state
            status["raw_state"] = state
            status["finished_at"] = _now()
            status["exit_code"] = resolved
            status["message"] = message
            status["active_tasks"] = {}
            status["batch"]["completed"] = max(0, int(completed))
            status["batch"]["failed"] = max(0, int(failed))
            status["batch"]["percent"] = _percent(completed + failed, status["batch"]["total"])

        self._mutate(apply, force=True)


runtime_progress = RuntimeProgress()


__all__ = ["RuntimeProgress", "runtime_progress", "SCHEMA_VERSION"]
