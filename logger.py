import logging
import os
import sys
from logging.handlers import RotatingFileHandler

import config

log_file_name = ""


def _safe_run_id(value: str) -> str:
    """清理环境传入的 run_id，避免路径分隔符或上级目录注入。"""
    cleaned = "".join(
        character if character.isalnum() or character in "-_" else "_" for character in value
    )
    return cleaned.strip("_-")[:96] or "run"


def set_log_filename(phone: str) -> None:
    """设置当前账号的日志文件名。"""
    global log_file_name
    log_file_name = phone


class Logger:
    """项目日志封装。"""

    def __init__(self, name: str, level: int = logging.INFO, fmt: str | None = None) -> None:
        self.level = level
        self.fmt = fmt or "%(asctime)s [%(name)s] %(levelname)s -> %(message)s"
        config.LOGS_PATH.mkdir(parents=True, exist_ok=True)
        self.logger = logging.getLogger(name)
        self.logger.setLevel(level)
        self.logger.propagate = False
        self._ensure_handler()

    def _ensure_handler(self) -> None:
        formatter = logging.Formatter(self.fmt)

        # WebUI 托管任务需要把业务日志同步到 stdout，供独立任务日志流实时采集。
        managed_job = bool(os.environ.get("CXKITTY_JOB_ID"))
        has_managed_stream = any(
            getattr(handler, "_cxkitty_managed_stream", False)
            for handler in self.logger.handlers
        )
        if managed_job and not has_managed_stream:
            stream_handler = logging.StreamHandler(sys.stdout)
            stream_handler.setLevel(self.level)
            stream_handler.setFormatter(formatter)
            stream_handler._cxkitty_managed_stream = True  # type: ignore[attr-defined]
            self.logger.addHandler(stream_handler)

        has_file_handler = any(
            isinstance(handler, RotatingFileHandler)
            for handler in self.logger.handlers
        )
        if log_file_name and not has_file_handler:
            env_run_id = os.environ.get("CXKITTY_RUN_ID")
            run_id = _safe_run_id(env_run_id) if env_run_id else None
            suffix = f"_{run_id}" if run_id else ""
            file_handler = RotatingFileHandler(
                config.LOGS_PATH / f"cxkitty_{log_file_name}{suffix}.log",
                maxBytes=5 * 1024 * 1024,
                backupCount=2,
                encoding="utf8",
            )
            file_handler.setLevel(self.level)
            file_handler.setFormatter(formatter)
            self.logger.addHandler(file_handler)

    def _write(self, level: int, msg, *, exc_info: bool = False) -> None:
        self._ensure_handler()
        self.logger.log(level, msg, exc_info=exc_info)

    def debug(self, msg) -> None:
        self._write(logging.DEBUG, msg)

    def info(self, msg) -> None:
        self._write(logging.INFO, msg)

    def warning(self, msg) -> None:
        self._write(logging.WARNING, msg)

    def error(self, msg, exc_info: bool = False) -> None:
        self._write(logging.ERROR, msg, exc_info=exc_info)


__all__ = ["set_log_filename", "Logger"]
