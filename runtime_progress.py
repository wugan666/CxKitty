"""运行时结构化进度记录。

所有写入均在目标目录中先生成临时文件，再通过 ``os.replace`` 原子替换。
进度记录属于旁路能力，任何文件系统异常都不会影响主任务。
"""

import json
import os
import sys
import tempfile
import threading
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Callable


def _percent(current: int, total: int) -> float:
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


class RuntimeProgress:
    """维护并原子写入每次运行独立的 v2 进度文件。"""

    def __init__(self, path: Path | None = None) -> None:
        project_root = (
            Path(sys.executable).resolve().parent
            if getattr(sys, "frozen", False)
            else Path(__file__).resolve().parent
        )
        env_run_id = os.environ.get("CXKITTY_RUN_ID")
        self.run_id = _safe_run_id(env_run_id or uuid.uuid4().hex)
        self.job_id = os.environ.get("CXKITTY_JOB_ID") or self.run_id
        os.environ.setdefault("CXKITTY_RUN_ID", self.run_id)
        os.environ.setdefault("CXKITTY_JOB_ID", self.job_id)
        progress_path = os.environ.get("CXKITTY_PROGRESS_PATH")
        if path is not None:
            self.path = Path(path)
        elif progress_path:
            configured_path = Path(progress_path).expanduser()
            self.path = (
                configured_path if configured_path.is_absolute() else project_root / configured_path
            )
        else:
            self.path = project_root / "logs" / "runtime" / "runs" / f"{self.run_id}.json"
        self._lock = threading.RLock()
        self._status = self._new_status()

    def _new_status(self) -> dict[str, Any]:
        return {
            "schema_version": 2,
            "job_id": self.job_id,
            "run_id": self.run_id,
            "detected": True,
            "running": False,
            "state": "idle",
            "raw_state": "idle",
            "source": "runtime",
            "pid": os.getpid(),
            "ppid": os.getppid(),
            "account_index": _account_index_from_env(),
            "started_at": None,
            "finished_at": None,
            "exit_code": None,
            "sequence": 0,
            "last_update": "",
            "message": "等待任务启动",
            "selection": "",
            "batch": {
                "current": 0,
                "total": 0,
                "completed": 0,
                "failed": 0,
                "percent": 0.0,
            },
            "course": {"name": "", "index": 0, "total": 0},
            "chapter": {"label": "", "name": "", "index": 0, "total": 0},
            "task": {
                "type": "",
                "title": "",
                "current": 0,
                "total": 0,
                "percent": 0.0,
                "unit": "",
            },
            "counters": {"videos": 0, "documents": 0, "questions": 0},
        }

    def _mutate(self, callback: Callable[[dict[str, Any]], None]) -> None:
        try:
            with self._lock:
                callback(self._status)
                self._status["sequence"] += 1
                self._status["last_update"] = _now()
                self._write_locked()
        except Exception:
            # 进度只是观测旁路，绝不能反向中断课程任务。
            return

    def _write_locked(self) -> None:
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
                temp_file.flush()
                os.fsync(temp_file.fileno())
            os.replace(temp_path, self.path)
        except Exception:
            if temp_path is not None:
                try:
                    temp_path.unlink(missing_ok=True)
                except OSError:
                    pass

    def start(self, selection: str, batch_total: int) -> None:
        def apply(status: dict[str, Any]) -> None:
            # main.py 会在初始化和解析选择器后各调用一次 start。
            # 第二次只补全选择语句和批次总数，不重置运行身份与进度。
            if status["started_at"] is None:
                status.update(
                    {
                        "running": True,
                        "state": "running",
                        "raw_state": "running",
                        "started_at": _now(),
                        "finished_at": None,
                        "exit_code": None,
                        "message": "任务已启动",
                    }
                )
            status["selection"] = str(selection)
            status["batch"]["total"] = max(0, int(batch_total))

        self._mutate(apply)

    def update_batch(
        self,
        *,
        current: int,
        total: int,
        completed: int,
        failed: int,
        message: str,
    ) -> None:
        def apply(status: dict[str, Any]) -> None:
            processed = completed + failed
            status["batch"] = {
                "current": max(0, int(current)),
                "total": max(0, int(total)),
                "completed": max(0, int(completed)),
                "failed": max(0, int(failed)),
                "percent": _percent(processed, total),
            }
            status["message"] = message

        self._mutate(apply)

    def update_course(self, *, name: str, index: int, total: int) -> None:
        def apply(status: dict[str, Any]) -> None:
            status["course"] = {
                "name": str(name),
                "index": max(0, int(index)),
                "total": max(0, int(total)),
            }
            status["chapter"] = {"label": "", "name": "", "index": 0, "total": 0}
            status["task"] = {
                "type": "",
                "title": "",
                "current": 0,
                "total": 0,
                "percent": 0.0,
                "unit": "",
            }
            status["message"] = f"正在处理 {name}"

        self._mutate(apply)

    def update_chapter(
        self,
        *,
        label: str,
        name: str,
        index: int,
        total: int,
    ) -> None:
        def apply(status: dict[str, Any]) -> None:
            status["chapter"] = {
                "label": str(label),
                "name": str(name),
                "index": max(0, int(index)),
                "total": max(0, int(total)),
            }
            status["task"] = {
                "type": "",
                "title": "",
                "current": 0,
                "total": 0,
                "percent": 0.0,
                "unit": "",
            }
            status["message"] = f"正在处理章节 {label} {name}"

        self._mutate(apply)

    def update_task(
        self,
        *,
        task_type: str,
        title: str,
        current: int,
        total: int,
        percent: float,
        unit: str,
        message: str = "",
        counter: str | None = None,
        counter_increment: int = 0,
    ) -> None:
        def apply(status: dict[str, Any]) -> None:
            status["task"] = {
                "type": str(task_type),
                "title": str(title),
                "current": max(0, int(current)),
                "total": max(0, int(total)),
                "percent": round(min(100.0, max(0.0, float(percent))), 2),
                "unit": str(unit),
            }
            if message:
                status["message"] = str(message)
            if counter in status["counters"] and counter_increment:
                status["counters"][counter] += int(counter_increment)

        self._mutate(apply)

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
            resolved_exit_code = exit_code
            if resolved_exit_code is None:
                if state == "completed":
                    resolved_exit_code = 0
                elif state == "interrupted":
                    resolved_exit_code = 130
                elif state == "failed":
                    resolved_exit_code = 1
            status["running"] = False
            status["state"] = "failed" if state == "interrupted" else state
            status["raw_state"] = state
            status["finished_at"] = _now()
            status["exit_code"] = resolved_exit_code
            status["message"] = message
            status["batch"]["completed"] = max(0, int(completed))
            status["batch"]["failed"] = max(0, int(failed))
            status["batch"]["percent"] = _percent(
                completed + failed,
                status["batch"]["total"],
            )

        self._mutate(apply)


runtime_progress = RuntimeProgress()


__all__ = ["RuntimeProgress", "runtime_progress"]
