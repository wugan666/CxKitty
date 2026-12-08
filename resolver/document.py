import time

import requests
from typing import Callable

from rich.console import Console, ConsoleOptions, RenderResult
from rich.json import JSON
from rich.layout import Layout
from rich.panel import Panel

from cxapi.exception import APIError
from cxapi.task_point import PointDocumentDto
from logger import Logger


class DocumentResolver:
    """文档阅读解决器"""

    logger: Logger
    document_dto: PointDocumentDto

    tui_ctx: Layout

    def __init__(
        self,
        document_dto: PointDocumentDto,
        progress_callback: Callable[..., None] | None = None,
    ):
        """constructor
        Args:
            document_dto: 实例化的文档接口对象
            progress_callback: 可选的结构化进度回调
        """
        self.logger = Logger("DocumentResolver")
        self.tui_ctx = Layout(name="Resolver")  # 当前类所属 TUI 的 ctx
        self.document_dto = document_dto
        self.progress_callback = progress_callback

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
                task_type="document",
                title=self.document_dto.title,
                current=current,
                total=1,
                percent=float(current * 100),
                unit="份",
                message=message,
                counter="documents" if counter_increment else None,
                counter_increment=counter_increment,
            )
        except Exception:
            return

    def __rich_console__(self, console: Console, options: ConsoleOptions) -> RenderResult:
        yield self.tui_ctx

    def execute(self) -> bool:
        """执行自动接管逻辑"""
        self.logger.info(f"开始完成文档阅读 {self.document_dto}")
        self._notify_progress(0, "文档任务已开始")
        msg_console = Layout(name="Message", size=9)  # 信息显示窗口

        self.tui_ctx.split_column(
            Panel(
                f"模拟浏览：{self.document_dto.title}",
                title="正在模拟浏览",
            ),
            msg_console,
        )

        try:
            report_result = self.document_dto.report()
        except (APIError, requests.RequestException, ValueError) as e:
            succeeded = False
            self._notify_progress(0, f"文档上报失败：{e}")
            msg_console.update(
                Panel(
                    e.__str__(),
                    title="上报失败",
                    border_style="red",
                )
            )
        else:
            succeeded = True
            self._notify_progress(1, "文档任务已完成", counter_increment=1)
            msg_console.update(
                Panel(
                    JSON.from_data(
                        report_result,
                        ensure_ascii=False,
                    ),
                    title="上报成功",
                    border_style="green",
                )
            )
        return succeeded


__all__ = ["DocumentResolver"]
