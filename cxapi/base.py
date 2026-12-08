import json
import re
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from bs4 import BeautifulSoup

from logger import Logger

from .exception import APIError, ChapterNotOpened
from .schema import QuestionModel, QuestionsExportSchema
from .session import SessionWrapper

# SSR 页面-章节任务卡片。旧的 mooc1-api 地址已不再稳定返回任务数据。
PAGE_MOBILE_CHAPTER_CARD = "https://mooc1.chaoxing.com/mooc-ans/knowledge/cards"

_ATTACHMENT_ASSIGNMENT_RE = re.compile(r"(?<![\w$])(?:window\.)?(?:AttachmentSetting|mArg)\s*=")


def _extract_attachment_setting(html_text: str) -> dict:
    """从章节卡片页面中提取任务配置。

    学习通的新页面使用 ``mArg = {...}``，旧页面使用
    ``window.AttachmentSetting = {...}``。这里使用 JSON 解码器确定对象边界，
    避免正则被多行内容或字符串中的分号截断。
    """
    decoder = json.JSONDecoder()
    assignment_found = False
    last_error: json.JSONDecodeError | None = None

    for match in _ATTACHMENT_ASSIGNMENT_RE.finditer(html_text):
        assignment_found = True
        value_text = html_text[match.end() :].lstrip()
        try:
            value, _ = decoder.raw_decode(value_text)
        except json.JSONDecodeError as error:
            last_error = error
            continue

        # 新版页面通常先声明 var mArg = ""，稍后才赋值为真实对象。
        if isinstance(value, dict):
            return value

    if last_error is not None:
        raise ValueError(f"任务卡片 JSON 无法解析：{last_error.msg}") from last_error
    if assignment_found:
        raise ValueError("任务卡片赋值中没有 JSON 对象")
    raise ValueError("页面中没有任务卡片赋值")


def _response_summary(resp, html: BeautifulSoup) -> str:
    """生成不包含 Cookie 和完整响应正文的诊断摘要。"""
    parsed_url = urlsplit(resp.url or PAGE_MOBILE_CHAPTER_CARD)
    safe_url = f"{parsed_url.scheme}://{parsed_url.netloc}{parsed_url.path}"
    content_type = resp.headers.get("Content-Type", "unknown").split(";", 1)[0]
    markers = sorted(set(re.findall(r"\b(?:AttachmentSetting|mArg)\b", resp.text)))
    title = html.title.get_text(" ", strip=True) if html.title else ""
    visible_text = " ".join(html.get_text(" ", strip=True).split())[:120]
    page_hint = title or visible_text or "无可见文本"
    marker_hint = ",".join(markers) if markers else "无"
    return (
        f"status={resp.status_code}, url={safe_url}, content-type={content_type}, "
        f"markers={marker_hint}, page={page_hint}"
    )


class QAQDtoBase:
    """答题接口基类
    用于定义 问题-回答-查询 类的各种 trait
    """

    current_index: int  # 当前题目索引 用于迭代
    title: str  # 标题

    def __init__(self) -> None:
        self.current_index = 0

    def __iter__(self):
        if not getattr(self, "questions", None):
            self.fetch_all()  # 尚未缓存时才拉取题单
        self.current_index = 0
        return self

    def __next__(self) -> tuple[int, QuestionModel]:
        """迭代返回
        Returns:
            int, QuestionModel: 题目索引 题目模型
        """
        raise NotImplementedError

    def fetch(self, index: int) -> QuestionModel:
        """拉取一道题
        Args:
            index: 题目索引 从 0 开始计数
        Returns:
            QuestionModel: 题目模型
        """
        raise NotImplementedError

    def fetch_all(self) -> list[QuestionModel]:
        """拉取全部题单
        Returns:
            list[QuestionModel]: 题目模型列表 (按题号顺序排列)
        """
        raise NotImplementedError

    def submit(self, *, index: int = 0, question: QuestionModel, **kwargs) -> dict:
        """提交试题
        Args:
            index: 题目索引
            question: 题目数据模型
        """
        raise NotImplementedError

    def final_submit(self) -> dict:
        """直接交卷"""
        raise NotImplementedError

    def fallback_save(self) -> dict:
        """临时保存试题"""
        raise NotImplementedError

    def export(
        self,
        format_or_path: Literal["schema", "dict", "json"] | Path = "schema",
    ) -> QuestionsExportSchema | str | dict | None:
        """导出当前试题
        Args:
            format_or_path: 导出格式或路径
        """
        raise NotImplementedError


class TaskPointBase:
    """任务点基类"""

    logger: Logger
    session: SessionWrapper
    card_index: int  # 卡片索引位置
    course_id: int
    class_id: int
    knowledge_id: int
    cpi: int

    attachment: dict

    def __init__(
        self,
        session: SessionWrapper,
        card_index: int,
        course_id: int,
        class_id: int,
        knowledge_id: int,
        cpi: int,
    ) -> None:
        self.session = session
        self.card_index = card_index
        self.course_id = course_id
        self.class_id = class_id
        self.knowledge_id = knowledge_id
        self.cpi = cpi

    def fetch_attachment(self) -> None:
        """拉取任务卡片 Attachment 数据"""
        resp = self.session.get(
            PAGE_MOBILE_CHAPTER_CARD,
            params={
                "clazzid": self.class_id,
                "courseid": self.course_id,
                "knowledgeid": self.knowledge_id,
                "num": self.card_index,
                "isPhone": 1,
                "control": "true",
                "cpi": self.cpi,
                "ut": "s",
                "v": "2025-0424-1038-4",
                "mooc2": 1,
                "isMicroCourse": "false",
                "editorPreview": 0,
            },
        )
        resp.raise_for_status()
        if "passport2.chaoxing.com" in (resp.url or ""):
            raise APIError("Attachment 拉取失败：登录会话已失效，请重新登录账号")
        try:
            self.attachment = _extract_attachment_setting(resp.text)
        except ValueError as error:
            # 仅在解析失败时构建 DOM，正常响应不再重复解析整页 HTML。
            html = BeautifulSoup(resp.text, "lxml")
            if tip := html.select_one("p.blankTips"):
                tip_text = tip.get_text(" ", strip=True)
                if "章节未开放" in tip_text:
                    self.logger.error("章节未开放")
                    raise ChapterNotOpened(tip_text) from error
                raise APIError(tip_text) from error

            message = f"Attachment 解析失败：{error}；{_response_summary(resp, html)}"
            self.logger.error(message)
            raise APIError(message) from error

        attachments = self.attachment.get("attachments", [])
        attachment_types = sorted(
            {str(item.get("type", "unknown")) for item in attachments if isinstance(item, dict)}
        )
        self.logger.debug(f"Attachment摘要: count={len(attachments)} types={attachment_types}")
        self.logger.info("Attachment拉取成功")

    def parse_attachment(self) -> bool:
        """解析任务点卡片 Attachment
        Returns:
            bool: 是否需要完成
        """
        raise NotImplementedError


__all__ = ["QAQDtoBase", "TaskPointBase"]
