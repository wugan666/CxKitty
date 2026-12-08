"""课程章节任务的并行执行器。

一门课程的任务点分三类：视频（耗时 = 视频时长 / 倍速）、文档（瞬时）、章节测验（受搜题速度影响）。
旧实现逐个串行处理，并在每个任务后固定等待；这里改为：

1. 扫描：并发拉取全部未完成章节的任务卡片与 Attachment（``scan_workers``）。
2. 执行：视频走视频通道（``video_lanes``，默认 1 个，与旧版行为一致），文档与测验走轻量通道
   （``light_lanes``），两类通道同时工作。总耗时约等于全部视频时长，而不是所有任务耗时之和。
3. 闯关课程：锁定章节在前序任务完成后逐章解锁重试。

执行器与界面解耦：通过 ``CourseUI`` 回调通知界面，命令行 TUI 与无界面（WebUI 托管）模式共用。
"""

from __future__ import annotations

import itertools
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import requests

import config
from cxapi import ChapterContainer, PointDocumentDto, PointVideoDto, PointWorkDto
from cxapi.exception import ChapterNotOpened
from logger import Logger
from resolver import DocumentResolver, MediaPlayResolver, QuestionResolver
from runtime_progress import RuntimeProgress

logger = Logger("CourseRunner")

TASK_LABELS = {"video": "视频", "document": "文档", "work": "测验"}


@dataclass
class TaskUnit:
    """一个待执行的任务点。"""

    id: str
    kind: str  # video / document / work
    chapter_index: int
    chapter_label: str
    point: Any
    need_complete: bool = True  # False 时仅导出（work.export）
    title: str = ""
    resolver: Any = None
    state: str = "pending"  # pending / running / done / failed / skipped
    progress: dict[str, Any] = field(default_factory=dict)


class CourseUI:
    """界面回调（默认空实现，用于无界面模式）。"""

    def chapters_changed(self, chap: ChapterContainer) -> None: ...

    def task_started(self, unit: TaskUnit) -> None: ...

    def task_progress(self, unit: TaskUnit) -> None: ...

    def task_finished(self, unit: TaskUnit) -> None: ...

    def task_waiting(self, unit: TaskUnit, seconds: int) -> None: ...

    def message(self, text: str, style: str = "") -> None: ...


class _Locked(Exception):
    """章节未开放（闯关模式），稍后重试。"""


class CourseRunner:
    def __init__(
        self,
        chap: ChapterContainer,
        *,
        progress: RuntimeProgress,
        ui: CourseUI | None = None,
        video_lanes: int | None = None,
        light_lanes: int | None = None,
        scan_workers: int | None = None,
        export_name: Callable[[str, Any], str] | None = None,
    ) -> None:
        self.chap = chap
        self.progress = progress
        self.ui = ui or CourseUI()
        self.video_lanes = video_lanes or config.VIDEO_LANES
        self.light_lanes = light_lanes or config.LIGHT_LANES
        self.scan_workers = scan_workers or config.SCAN_WORKERS
        self.export_name = export_name or (lambda prefix, item: f"{prefix}_{item}.json")
        self._ids = itertools.count(1)
        self._lock = threading.Lock()
        self.units: list[TaskUnit] = []
        self.failures: list[str] = []
        self._export = bool(config.WORK.get("export"))

    # ------------------------------------------------------------------ 工具

    def _chapter_name(self, index: int) -> str:
        chapter = self.chap.chapters[index]
        return f"{chapter.label} {chapter.name}"

    def _fail(self, text: str) -> None:
        with self._lock:
            self.failures.append(text)
        logger.warning(text)

    def _needs_work(self, index: int) -> bool:
        chapter = self.chap.chapters[index]
        if chapter.point_total <= 0:
            return self._export  # 没有任务点的章节无需扫描（导出模式除外）
        return self._export or chapter.point_finished < chapter.point_total

    def _report_chapters(self) -> None:
        chapters = self.chap.chapters
        finished = sum(1 for c in chapters if c.point_total > 0 and c.point_finished >= c.point_total)
        pending = sum(1 for c in chapters if c.point_total > c.point_finished)
        self.progress.update_chapter_stats(total=len(chapters), finished=finished, pending=pending)
        self.ui.chapters_changed(self.chap)

    def _refresh_status(self) -> None:
        try:
            self.chap.fetch_point_status()
        except (requests.RequestException, ValueError, Exception) as error:  # noqa: BLE001
            logger.warning(f"任务点状态刷新失败 -> {error.__class__.__name__} {error}")
        self._report_chapters()

    # ------------------------------------------------------------------ 扫描

    def _scan(self, index: int) -> list[TaskUnit]:
        """拉取章节任务点与 Attachment，返回需要执行的任务；章节锁定时抛 _Locked。"""
        chapter = self.chap.chapters[index]
        label = self._chapter_name(index)
        points = self.chap[index]
        cache: dict[tuple, Any] = {}
        units: list[TaskUnit] = []
        refreshed = False
        for point in points:
            if isinstance(point, PointWorkDto):
                if not (config.WORK_EN or self._export):
                    continue
                kind = "work"
            elif isinstance(point, PointVideoDto):
                if not config.VIDEO_EN:
                    continue
                kind = "video"
            elif isinstance(point, PointDocumentDto):
                if not config.DOCUMENT_EN:
                    continue
                kind = "document"
            else:
                continue

            key = (point.knowledge_id, point.card_index)
            if key in cache:
                point.attachment = cache[key]
            else:
                while True:
                    try:
                        point.fetch_attachment()
                        break
                    except ChapterNotOpened:
                        # 刷新前一章节可能解锁当前章节；首章没有前置章节
                        if refreshed or index == 0:
                            raise _Locked(label)
                        refreshed = True
                        self.chap.refresh_chapter(index - 1)
                cache[key] = point.attachment

            need = point.parse_attachment()
            if kind == "work":
                need = need and config.WORK_EN
                if not need and not self._export:
                    continue
            elif not need:
                continue
            units.append(
                TaskUnit(
                    id=f"t{next(self._ids)}",
                    kind=kind,
                    chapter_index=index,
                    chapter_label=label,
                    point=point,
                    need_complete=need,
                    title=getattr(point, "title", "") or TASK_LABELS[kind],
                )
            )
        logger.info(f"章节扫描完成 待处理 {len(units)} 个任务 [{chapter.label}:{chapter.name}(Id.{chapter.chapter_id})]")
        return units

    def _scan_safe(self, index: int) -> list[TaskUnit] | _Locked | None:
        try:
            return self._scan(index)
        except _Locked as locked:
            return locked
        except Exception as error:  # noqa: BLE001 —— 单章失败不影响其他章节
            self._fail(f"章节扫描失败 [{self._chapter_name(index)}] -> {error.__class__.__name__} {error}")
            return None

    # ------------------------------------------------------------------ 执行

    def _reporter(self, unit: TaskUnit) -> Callable[..., None]:
        forward = self.progress.task_reporter(unit.id, unit.chapter_label)

        def report(**kwargs: Any) -> None:
            unit.progress = kwargs
            if kwargs.get("title"):
                unit.title = str(kwargs["title"])
            forward(**kwargs)
            self.ui.task_progress(unit)

        return report

    def _wait_after(self, unit: TaskUnit, seconds: int) -> None:
        if seconds <= 0:
            return
        self.ui.task_waiting(unit, seconds)
        time.sleep(seconds)

    def _execute(self, unit: TaskUnit) -> bool:
        point = unit.point
        report = self._reporter(unit)
        unit.state = "running"
        report(
            task_type=unit.kind,
            title=unit.title,
            current=0,
            total=0,
            percent=0.0,
            unit="",
            message=f"开始{TASK_LABELS[unit.kind]}任务",
        )
        self.ui.task_started(unit)
        succeeded = True
        try:
            if unit.kind == "video":
                if not point.fetch():
                    logger.warning(f"视频资源拉取失败，已跳过 [{unit.chapter_label}]")
                    unit.state = "skipped"
                    return True
                unit.title = point.title
                unit.resolver = MediaPlayResolver(
                    media_dto=point,
                    speed=config.VIDEO["speed"],
                    report_rate=config.VIDEO["report_rate"],
                    progress_callback=report,
                )
                self.ui.task_started(unit)
                succeeded = unit.resolver.execute()
                self._wait_after(unit, config.VIDEO_WAIT)
            elif unit.kind == "document":
                unit.resolver = DocumentResolver(document_dto=point, progress_callback=report)
                self.ui.task_started(unit)
                succeeded = unit.resolver.execute()
                self._wait_after(unit, config.DOCUMENT_WAIT)
            else:
                if self._export:
                    point.export(Path(config.EXPORT_PATH) / self.export_name("work", point.work_id))
                if unit.need_complete:
                    point.fetch_all()
                    unit.title = point.title or unit.title
                    unit.resolver = QuestionResolver(
                        exam_dto=point,
                        fallback_save=config.WORK["fallback_save"],
                        fallback_fuzzer=config.WORK["fallback_fuzzer"],
                        persubmit_delay=0,  # 测验答案先写入本地缓存、最后统一提交，无需逐题等待
                        progress_callback=report,
                    )
                    self.ui.task_started(unit)
                    succeeded = unit.resolver.execute()
                    self._wait_after(unit, config.WORK_WAIT)
        except Exception as error:  # noqa: BLE001 —— 单个任务失败不影响整门课程
            succeeded = False
            self._fail(
                f"{TASK_LABELS[unit.kind]}《{unit.title}》执行异常 [{unit.chapter_label}] -> "
                f"{error.__class__.__name__} {error}"
            )
        else:
            if not succeeded:
                self._fail(f"{TASK_LABELS[unit.kind]}《{unit.title}》未完成 [{unit.chapter_label}]")
        finally:
            if unit.state == "running":
                unit.state = "done" if succeeded else "failed"
            if unit.state == "done" and unit.need_complete:
                chapter = self.chap.chapters[unit.chapter_index]
                with self._lock:
                    chapter.point_finished = min(chapter.point_total, chapter.point_finished + 1)
                self._report_chapters()
            self.progress.end_task(unit.id, failed=unit.state == "failed")
            self.ui.task_finished(unit)
        return succeeded

    # ------------------------------------------------------------------ 主流程

    def run(self) -> bool:
        self.chap.fetch_point_status()
        self._report_chapters()
        pending = [index for index in range(len(self.chap)) if self._needs_work(index)]
        skipped = len(self.chap) - len(pending)
        if skipped:
            logger.info(f"跳过 {skipped} 个已完成或无任务点的章节")
        self.ui.message(f"正在扫描 {len(pending)} 个章节…", "yellow")

        video_pool = ThreadPoolExecutor(self.video_lanes, thread_name_prefix="video")
        light_pool = ThreadPoolExecutor(self.light_lanes, thread_name_prefix="light")
        futures: list[Future] = []

        def submit(units: list[TaskUnit]) -> None:
            for unit in units:
                self.units.append(unit)
                pool = video_pool if unit.kind == "video" else light_pool
                futures.append(pool.submit(self._execute, unit))

        try:
            locked: list[int] = []
            # 第一轮：并发扫描，扫描完一章立即投递该章任务，让执行与扫描重叠
            with ThreadPoolExecutor(self.scan_workers, thread_name_prefix="scan") as scan_pool:
                scans = {index: scan_pool.submit(self._scan_safe, index) for index in pending}
                for index in pending:  # 按章节顺序投递，保证视频按课程顺序播放
                    result = scans[index].result()
                    if isinstance(result, _Locked):
                        locked.append(index)
                    elif result:
                        submit(result)
                        self.progress.update_chapter(
                            label=self.chap.chapters[index].label,
                            name=self.chap.chapters[index].name,
                            index=index + 1,
                            total=len(self.chap),
                        )
            if not futures and not locked:
                self.ui.message("没有需要处理的任务", "green")
            wait(futures)

            # 闯关模式：逐章解锁。每次解锁后先完成该章任务，再尝试下一章。
            while locked:
                self._refresh_status()
                still_locked: list[int] = []
                opened = False
                for position, index in enumerate(locked):
                    if opened:
                        still_locked.extend(locked[position:])
                        break
                    if not self._needs_work(index):
                        continue
                    result = self._scan_safe(index)
                    if isinstance(result, _Locked):
                        still_locked.append(index)
                        continue
                    opened = True
                    if result:
                        batch_start = len(futures)
                        submit(result)
                        wait(futures[batch_start:])
                if not opened:
                    for index in still_locked:
                        self._fail(f"章节未开放，跳过 [{self._chapter_name(index)}]")
                    break
                locked = still_locked
        finally:
            video_pool.shutdown(wait=True)
            light_pool.shutdown(wait=True)

        self._refresh_status()
        unfinished = [c for c in self.chap.chapters if c.point_total > c.point_finished]
        if unfinished:
            logger.warning(f"课程仍有 {len(unfinished)} 个章节包含未完成任务，不标记为通过")
        return not self.failures and not unfinished


__all__ = ["CourseRunner", "CourseUI", "TaskUnit", "TASK_LABELS"]
