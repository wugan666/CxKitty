import math
import time

import requests
from typing import Callable

from rich.align import Align
from rich.console import Console, ConsoleOptions, RenderResult
from rich.json import JSON
from rich.layout import Layout
from rich.panel import Panel
from rich.progress import Progress

from cxapi.exception import APIError
from cxapi.task_point import PointVideoDto
from logger import Logger

MAX_REPORT_FAILURES = 5
MAX_FINAL_REPORTS = 3
MAX_REPORT_BACKOFF = 30.0


class MediaPlayResolver:
    """媒体播放解决器
    用于 媒体播放心跳上报 的自动接管
    """

    logger: Logger  # 日志记录器
    media_dto: PointVideoDto  # 实例化的媒体接口对象
    speed: float  # 播放倍速
    report_rate: int  # 播放汇报率
    duration: int  # 媒体长度

    tui_ctx: Layout

    def __init__(
        self,
        media_dto: PointVideoDto,
        speed: float = 1.0,
        report_rate: int = 58,
        progress_callback: Callable[..., None] | None = None,
    ) -> None:
        """constructor
        Args:
            media_dto: 实例化的媒体接口对象
            speed: 播放倍速
            report_rate: 播放汇报率
            progress_callback: 可选的结构化进度回调
        """
        if speed <= 0:
            raise ValueError("视频播放倍速必须大于 0")
        if report_rate <= 0:
            raise ValueError("视频上报间隔必须大于 0")
        self.logger = Logger("MediaPlayResolver")
        self.media_dto = media_dto
        self.speed = float(speed)
        self.report_rate = report_rate
        self.duration = self.media_dto.duration
        self.progress_callback = progress_callback
        if self.duration <= 0:
            raise ValueError("视频时长必须大于 0")

        self.tui_ctx = Layout(name="Resolver")  # 当前类所属 TUI 的 ctx

    def _notify_progress(
        self,
        current: int,
        message: str,
        *,
        counter_increment: int = 0,
    ) -> None:
        if self.progress_callback is None:
            return
        try:
            self.progress_callback(
                task_type="video",
                title=self.media_dto.title,
                current=current,
                total=self.duration,
                percent=round(current * 100.0 / self.duration, 2),
                unit="秒",
                message=message,
                counter="videos" if counter_increment else None,
                counter_increment=counter_increment,
            )
        except Exception:
            return

    def __rich_console__(self, console: Console, options: ConsoleOptions) -> RenderResult:
        yield self.tui_ctx

    def execute(self) -> bool:
        """执行自动接管逻辑

        播放进度按真实流逝时间 (monotonic) × 倍速推进，网络耗时不会造成进度漂移；
        每 ``report_rate`` 秒 (播放时间) 上报一次，失败时指数退避后立即重试。
        """
        start_time = min(float(self.duration), float(getattr(self.media_dto, "start_time", 0)))
        playing_time = start_time
        last_report = start_time
        consecutive_failures = 0
        final_reports = 0
        retry_at = 0.0
        # 安全上限：正常播放所需时间的 2 倍 + 10 分钟
        deadline = time.monotonic() + (self.duration - start_time) / self.speed * 2 + 600
        progress = Progress()
        info = Layout()
        self.tui_ctx.split_column(
            info,
            Panel(
                progress,
                title=f"模拟播放视频[green]《{self.media_dto.title}》[/]",
                border_style="yellow",
            ),
        )
        bar = progress.add_task("playing...", total=self.duration)
        self._notify_progress(int(playing_time), "视频任务已开始")

        def _update_bar():
            "更新进度条"
            display_time = min(self.duration, int(playing_time))
            report_wait = max(0, math.ceil((self.report_rate - (playing_time - last_report)) / self.speed))
            progress.update(
                bar,
                completed=min(playing_time, self.duration),
                description=(
                    f"playing... [blue]{display_time // 60:02d}:{display_time % 60:02d}[/blue] "
                    f"[yellow]{report_wait}s后汇报[/yellow](X{self.speed:g})"
                ),
            )

        self.logger.info(
            f"开始播放 倍速=x{self.speed} 汇报率={self.report_rate}s 起点={int(start_time)}s [{self.media_dto}]"
        )
        anchor_clock = time.monotonic()
        anchor_play = playing_time
        force_report = True  # 开始时先上报一次
        while time.monotonic() < deadline:
            now = time.monotonic()
            playing_time = min(float(self.duration), anchor_play + (now - anchor_clock) * self.speed)
            due = force_report or playing_time - last_report >= self.report_rate or playing_time >= self.duration
            if due and now >= retry_at:
                force_report = False
                report_time = min(self.duration, int(playing_time))
                try:
                    report_result = self.media_dto.play_report(report_time)
                except (APIError, requests.RequestException, ValueError) as error:
                    consecutive_failures += 1
                    self._notify_progress(report_time, f"视频进度上报失败：{error}")
                    info.update(Panel(str(error), title="上报失败", border_style="red"))
                    if consecutive_failures >= MAX_REPORT_FAILURES:
                        raise APIError(f"视频连续上报失败 {consecutive_failures} 次，停止任务") from error
                    delay = min(2 ** consecutive_failures, MAX_REPORT_BACKOFF)
                    self.logger.warning(
                        f"视频上报失败，{delay:g}s 后重试 "
                        f"({consecutive_failures}/{MAX_REPORT_FAILURES}): {error}"
                    )
                    retry_at = time.monotonic() + delay
                else:
                    consecutive_failures = 0
                    last_report = float(report_time)
                    self._notify_progress(report_time, "视频进度已上报")
                    info.update(
                        Panel(
                            JSON.from_data(report_result, ensure_ascii=False),
                            title="上报成功",
                            border_style="green",
                        )
                    )
                    if report_result.get("isPassed") is True:
                        playing_time = float(self.duration)
                        self._notify_progress(self.duration, "视频任务已完成", counter_increment=1)
                        self.logger.info("播放完毕")
                        _update_bar()
                        info.update(
                            Panel(
                                Align.center("播放完毕", vertical="middle"),
                                title="播放完毕",
                                border_style="green",
                            )
                        )
                        return True
                    if playing_time >= self.duration:
                        final_reports += 1
                        if final_reports >= MAX_FINAL_REPORTS:
                            self.logger.warning(f"视频已到结束进度，但平台连续 {final_reports} 次未确认完成")
                            self._notify_progress(self.duration, "视频已播放结束，但平台未确认完成")
                            return False
                        retry_at = time.monotonic() + min(5.0, float(self.report_rate))

            _update_bar()
            self._notify_progress(int(playing_time), "视频播放中")
            # 对齐到下一个整秒播放刻度，避免累计误差
            time.sleep(max(0.05, 1.0 - ((time.monotonic() - anchor_clock) % 1.0)))

        self._notify_progress(int(playing_time), "视频播放达到安全上限")
        raise APIError("视频播放循环达到安全上限，停止任务")


__all__ = ["MediaPlayResolver"]
