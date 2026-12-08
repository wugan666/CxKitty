import difflib
import os
import random
import re
import secrets
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from functools import lru_cache
from typing import Callable, List, Optional

from rich import errors
from rich.align import Align
from rich.console import Console, ConsoleOptions, Group, RenderableType, RenderResult
from rich.json import JSON
from rich.layout import Layout
from rich.panel import Panel
from rich.protocol import is_renderable
from rich.style import StyleType
from rich.styled import Styled
from rich.table import Column, Row, Table
from rich.text import Text

import config
from cxapi.base import QAQDtoBase
from cxapi.exception import APIError
from cxapi.schema import (
    QuestionModel,
    QuestionsExportSchema,
    QuestionsExportType,
    QuestionType,
)
from logger import Logger

from .searcher import MultiSearcherWrapper, SearcherResp
from .searcher.json import JsonFileSearcher
from .searcher.openai import OpenAISearcher
from .searcher.restapi import (
    CxSearcher,
    EnncySearcher,
    JsonApiSearcher,
    LemonSearcher,
    LyCk6Searcher,
    MukeSearcher,
    RestApiSearcher,
    TiKuHaiSearcher,
)
from .searcher.sqlite import SqliteSearcher

# 所有的搜索器类
SEARCHERS = {
    "JsonFileSearcher": JsonFileSearcher,
    "CxSearcher": CxSearcher,
    "EnncySearcher": EnncySearcher,
    "RestApiSearcher": RestApiSearcher,
    "SqliteSearcher": SqliteSearcher,
    "TiKuHaiSearcher": TiKuHaiSearcher,
    "LyCk6Searcher": LyCk6Searcher,
    "MukeSearcher": MukeSearcher,
    "JsonApiSearcher": JsonApiSearcher,
    "LemonSearcher": LemonSearcher,
    "OpenAISearcher": OpenAISearcher,
}


# 预搜索线程池（进程级共享）；每个搜索器仍受自身 max_concurrency 限流
PREFETCH_WORKERS = 6
_prefetch_pool: ThreadPoolExecutor | None = None
_prefetch_lock = threading.Lock()


def _prefetch_executor() -> ThreadPoolExecutor:
    global _prefetch_pool
    with _prefetch_lock:
        if _prefetch_pool is None:
            _prefetch_pool = ThreadPoolExecutor(PREFETCH_WORKERS, thread_name_prefix="prefetch")
        return _prefetch_pool


def _same_question(future: Future, question: QuestionModel) -> bool:
    """题单被重新拉取后题目可能变化，只在题干一致时复用预搜索结果。"""
    try:
        return future.result()[0] == question.value
    except Exception:
        return False


_PUNCT_RE = re.compile(r"[\s\u3000,，.。;；:：、!！?？'\"“”‘’()（）【】\[\]<>《》]+")
_JUDGE_FALSE_RE = re.compile(r"(不正确|不对|不是|错|否|false|wrong|×|✗|✘)", re.IGNORECASE)
_JUDGE_TRUE_RE = re.compile(r"(正确|对|是|true|right|√|✓|✔)", re.IGNORECASE)


def _normalize(text: str) -> str:
    return _PUNCT_RE.sub("", str(text)).lower()


def _option_items(options) -> list[tuple[str, str]]:
    if isinstance(options, dict):
        return [(str(k), str(v)) for k, v in options.items()]
    return []


def _match_single(options, answer: str) -> str | None:
    """单选题：支持直接给出选项字母、"A. 内容" 形式与内容模糊匹配（取最高相似度）。"""
    items = _option_items(options)
    if not items:
        return None
    stripped = answer.strip()
    keys = {k.upper(): k for k, _ in items}
    if stripped.upper() in keys:
        return keys[stripped.upper()]
    if prefix := re.match(r"^\s*([A-Za-z])\s*[.、．:：)）]\s*(.*)$", stripped, re.S):
        letter, rest = prefix.group(1).upper(), prefix.group(2)
        if letter in keys and (not rest or _normalize(rest) == _normalize(options[keys[letter]])):
            return keys[letter]
    target = _normalize(stripped)
    best_key, best_ratio = None, 0.0
    for key, value in items:
        ratio = difflib.SequenceMatcher(a=_normalize(value), b=target).ratio()
        if ratio > best_ratio:
            best_key, best_ratio = key, ratio
    return best_key if best_ratio >= 0.95 else None


def _match_judgement(answer: str) -> bool | None:
    text = answer.strip()
    if not text:
        return None
    # 先判否定，避免“不正确”“不对”命中“正确”“对”
    if _JUDGE_FALSE_RE.search(text):
        return False
    if _JUDGE_TRUE_RE.search(text):
        return True
    return None


def _match_multiple(options, answer: str) -> str | None:
    items = _option_items(options)
    if not items:
        return None
    stripped = answer.strip()
    keys = {k.upper(): k for k, _ in items}
    # 纯字母答案，如 "ABD" / "A,B,D"
    letters = re.sub(r"[\s,，、;；#]", "", stripped).upper()
    if letters and len(letters) <= len(keys) and all(char in keys for char in letters):
        return "".join(sorted({keys[char] for char in letters}))
    parts = [part for part in re.split(r"[#;；\n]|(?:\|\|)", stripped) if part.strip()]
    normalized_options = [(key, _normalize(value)) for key, value in items]
    selected = set()
    for part in parts:
        target = _normalize(part)
        for key, value in normalized_options:
            if value and value == target:
                selected.add(key)
    # 多选题选项必须排序，否则提交错误
    return "".join(sorted(selected)) if selected else None


def _match_blanks(options, answer: str) -> list[str] | None:
    blanks = [part.strip() for part in answer.split("#") if part.strip()]
    if not blanks:
        return None
    expected = len(options) if isinstance(options, (list, dict)) and options else 0
    if expected and len(blanks) != expected:
        if expected == 1:
            return [answer.strip()]
        return None
    return blanks


@lru_cache(maxsize=1)
def load_searcher() -> MultiSearcherWrapper:
    """加载搜索器实例 缓存最终加载结果
    Returns:
        MultiSearcherWrapper: 多搜索器封装
    """
    searcher = MultiSearcherWrapper()
    # 检查题库后端配置
    if not config.SEARCHERS:
        raise AttributeError("请先配置题库后端再运行，如不需要使用答题功能请修改config.yml进行关闭。")
    # 按需实例化并添加搜索器
    for searcher_conf in config.SEARCHERS:
        searcher_options = searcher_conf.copy()
        typename = searcher_options.pop("type")
        typename = typename[0].upper() + typename[1:]
        if typename not in SEARCHERS:
            raise AttributeError(f'Searcher "{typename}" not found')
        # 动态加载搜索器类
        searcher.add(SEARCHERS[typename](**searcher_options))

    return searcher


class MyTable(Table):
    def push_row(
        self,
        *renderables: Optional["RenderableType"],
        style: Optional[StyleType] = None,
    ) -> None:
        """向表格顶部插入行"""

        def add_cell(column: Column, renderable: "RenderableType") -> None:
            column._cells.insert(0, renderable)

        cell_renderables: List[Optional["RenderableType"]] = list(renderables)

        columns = self.columns
        if len(cell_renderables) < len(columns):
            cell_renderables = [
                *cell_renderables,
                *[None] * (len(columns) - len(cell_renderables)),
            ]
        for index, renderable in enumerate(cell_renderables):
            if index == len(columns):
                column = Column(_index=index)
                for _ in self.rows:
                    add_cell(column, Text(""))
                self.columns.append(column)
            else:
                column = columns[index]
            if renderable is None:
                add_cell(column, "")
            elif is_renderable(renderable):
                add_cell(column, renderable)
            else:
                raise errors.NotRenderableError(
                    f"unable to render {type(renderable).__name__}; a string or other renderable object is required"
                )
        self.rows.insert(0, Row(style=style))


class SearchRespShowComp:
    """搜索结果展示组件
    用于 TUI 显示
    """

    question: QuestionModel  # 题目
    results: list[SearcherResp]  # 搜索返回

    def __init__(self, question: QuestionModel, results: list[SearcherResp]) -> None:
        self.question = question
        self.results = results

    def __rich_console__(self, console: Console, options: ConsoleOptions) -> RenderResult:
        """rich 渲染接口"""
        yield Group(Text("q: ", end=""), Text(self.question.value, style="cyan"))
        for result in self.results:
            yield Group(
                Text("a: ", end=""),
                Styled(
                    Group(
                        Text(f"{result.searcher.__class__.__name__}", end=" "),
                        Text(
                            "Ok" if result.code == 0 else f"Err {result.code}:{result.message}",
                            end="",
                        ),
                        Text(" -> " if result.code == 0 else "", end=""),
                    ),
                    style="green" if result.code == 0 else "red",
                ),
                Text(result.answer, style="cyan", overflow="ellipsis") if result.code == 0 else "",
            )


class QuestionResolver:
    """题目解决器
    用于 拉取-搜索-填充-提交 工作流的自动接管
    """

    searcher: MultiSearcherWrapper  # 搜索器
    logger: Logger  # 日志记录器
    exam_dto: QAQDtoBase  # 实例化的答题接口对象
    enable_fallback_save: bool  # 是否失败时保存
    enable_fallback_fuzzer: bool  # 是否答案匹配失败时随机填充
    persubmit_delay: float  # 每次提交的延迟
    auto_final_submit: bool  # 是否自动交卷
    cb_confirm_submit: Callable[[int, int, list, QAQDtoBase], bool]  # 交卷确认回调函数

    tui_ctx: Layout

    mistakes: list[tuple[QuestionModel, str]]  # 答错题列表
    completed_cnt: int  # 已答题计数
    incompleted_cnt: int  # 未答题计数
    submit_failed_cnt: int  # 提交失败计数
    finish_flag: bool  # 答题完毕标志

    def __init__(
        self,
        exam_dto: QAQDtoBase,
        fallback_save: bool = True,
        fallback_fuzzer: bool = False,
        persubmit_delay: float = 1.0,
        auto_final_submit: bool = True,
        cb_confirm_submit: Callable[[int, int, list, QAQDtoBase], bool] = None,
        progress_callback: Callable[..., None] | None = None,
    ) -> None:
        """constructor
        Args:
            exam_dto: 答题接口对象
            fallback_save: 是否失败时保存
            fallback_fuzzer: 是否答案匹配失败时随机填充
            persubmit_delay: 每次提交的延迟
            auto_final_submit: 是否自动交卷
            cb_confirm_submit： 交卷确认回调函数(completed_cnt, incompleted_cnt, mistakes, exam_dto)
            progress_callback: 可选的结构化进度回调
        """
        self.logger = Logger("QuestionResolver")
        self.exam_dto = exam_dto
        self.enable_fallback_save = fallback_save
        self.enable_fallback_fuzzer = fallback_fuzzer
        self.persubmit_delay = persubmit_delay
        self.auto_final_submit = auto_final_submit
        self.cb_confirm_submit = cb_confirm_submit
        self.progress_callback = progress_callback
        self.searcher = load_searcher()  # 从配置文件加载搜索器

        self.tui_ctx = Layout(name="Resolver")  # 当前类所属 TUI 的 ctx
        self.mistakes = []
        self.completed_cnt = 0
        self.incompleted_cnt = 0
        self.submit_failed_cnt = 0
        self.finish_flag = False

    def _notify_progress(
        self,
        current: int,
        total: int,
        message: str,
        *,
        counter_increment: int = 0,
    ) -> None:
        if self.progress_callback is None:
            return
        try:
            percent = round(current * 100.0 / total, 2) if total > 0 else 0.0
            self.progress_callback(
                task_type="question",
                title=self.exam_dto.title,
                current=current,
                total=total,
                percent=percent,
                unit="题",
                message=message,
                counter="questions" if counter_increment else None,
                counter_increment=counter_increment,
            )
        except Exception:
            return

    def __rich_console__(self, console: Console, options: ConsoleOptions) -> RenderResult:
        yield self.tui_ctx

    def _prefetch_searches(self) -> dict[int, Future]:
        """对已缓存的题目并发调用搜索器。考试逐题拉取，不预取。"""
        questions = list(getattr(self.exam_dto, "questions", None) or [])
        if len(questions) < 2:
            return {}
        executor = _prefetch_executor()
        return {
            index: executor.submit(lambda q=question: (q.value, self.searcher.invoke(q)))
            for index, question in enumerate(questions)
        }

    def fill(self, question: QuestionModel, search_results: list[SearcherResp]) -> bool:
        "查询并填充对应选项"
        self.logger.debug(f"开始填充题目 {question}")
        # 遍历多个搜索器返回以适配结果
        for result in search_results:
            if result.code != 0 or result.answer is None:
                continue
            if isinstance(result.answer, list):
                search_answer = "#".join(str(item).strip() for item in result.answer)
            else:
                search_answer = str(result.answer).strip()
            match question.type:
                case QuestionType.单选题:
                    if key := _match_single(question.options, search_answer):
                        question.answer = key
                        self.logger.debug(f"单选题命中 {key}={question.options[key]}")
                        return True
                case QuestionType.判断题:
                    judgement = _match_judgement(search_answer)
                    if judgement is not None:
                        question.answer = judgement
                        self.logger.debug(f"判断题命中 {judgement}")
                        return True
                case QuestionType.多选题:
                    if keys := _match_multiple(question.options, search_answer):
                        question.answer = keys
                        self.logger.debug(f"多选题最终选项 {question.answer}")
                        return True
                case QuestionType.填空题:
                    if blanks := _match_blanks(question.options, search_answer):
                        question.answer = blanks
                        self.logger.debug(f"填空题内容 {question.answer}")
                        return True
                case _:
                    self.logger.warning(f"未实现的题目类型 {question.type.name}/{question.type.value}")
                    return False

        # 如匹配失败, 则 fallback 到 fuzzer 填充
        if self.enable_fallback_fuzzer is True:
            match question.type:
                case QuestionType.单选题 | QuestionType.多选题:
                    question.answer = random.choice(list(question.options.keys()))
                    self.logger.warning(f"选择题 fuzzer 填充 {question}")
                    return True
                case QuestionType.判断题:
                    question.answer = bool(random.randint(0, 1))
                    self.logger.warning(f"判断题 fuzzer 填充 {question}")
                    return True
                case QuestionType.填空题:
                    question.answer = [
                        secrets.token_urlsafe() for _ in range(len(question.options))
                    ]
                    self.logger.warning(f"填空题 fuzzer 填充 {question}")
                    return True
                case _:
                    self.logger.warning(f"不支持 fuzzer 填充 {question}")
                    return False

        self.logger.warning(f"填充失败")
        return False

    def logging_mistake(self) -> None:
        """记录错题到日志"""
        incomplete_msg = []

        incomplete_msg.append(f"\n-----*共 {self.incompleted_cnt} 题未完成*-----")
        for index, (q, a) in enumerate(self.mistakes, 1):
            incomplete_msg.append(f"{index}.\tq({q.type.name}/{q.type.value}): {q.value}")
            if q.type in (QuestionType.单选题, QuestionType.多选题):
                incomplete_msg.append("\to: " + " ".join(f"{a}={o}" for a, o in q.options.items()))
            incomplete_msg.append(f"\ta: {a}")
        incomplete_msg.append("------------")

        self.logger.warning("\n".join(incomplete_msg))

    def save_mistake(self) -> None:
        """保存错题到文件"""
        schema = QuestionsExportSchema(
            id=0,
            title=self.exam_dto.title,
            type=QuestionsExportType.Mistakes,
            questions=[q for q, a in self.mistakes],
        )
        run_id = re.sub(r"[^A-Za-z0-9_-]", "_", os.environ.get("CXKITTY_RUN_ID", str(os.getpid())))
        export_path = config.EXPORT_PATH / f"mistakes_{int(time.time())}_{run_id}.json"
        with export_path.open("w", encoding="utf8") as fp:
            fp.write(schema.to_json(ensure_ascii=False, separators=(",", ":")))

    def reg_confirm_submit_cb(self, cb: Callable[[int, int, list, QAQDtoBase], bool]):
        """注册提交确认函数"""
        self.cb_confirm_submit = cb
        return cb

    def execute(self) -> bool:
        """执行自动接管逻辑"""
        self.logger.info(f"开始完成试题 {self.exam_dto}")
        known_total = len(getattr(self.exam_dto, "questions", []) or [])
        processed_questions = 0
        self._notify_progress(0, known_total, "答题任务已开始")
        msg_console = Layout(name="Message", size=9)  # 信息显示窗口

        # 答题可视化信息表格
        tb = MyTable(
            "题号 / id",
            "类型",
            "题目",
            "答案",
            expand=True,
            border_style="yellow",
        )
        self.tui_ctx.split_column(tb, msg_console)

        def refresh_title():
            "构建表格标题"
            title = []
            if self.finish_flag is True:
                if self.incompleted_cnt == 0:
                    title.append("[bold green]答题完毕[/]")
                else:
                    title.append(f"[bold red]有 {self.incompleted_cnt} 道错题[/]")
            else:
                title.append("[yellow]答题中[/]")
            title.append(self.exam_dto.title)
            title.append(f"[green]{self.completed_cnt}[/]/[red]{self.incompleted_cnt}")

            tb.title = "  ".join(title)

        refresh_title()
        # 题目已预先缓存（章节测验）时，并发预搜索全部题目，答题循环直接取结果
        prefetched = self._prefetch_searches()
        # 迭代答题接口, 遍历所有题目
        for index, question in self.exam_dto:
            processed_questions = index + 1
            question_started = time.monotonic()
            # 调用搜索器
            future = prefetched.get(index)
            if future is not None and _same_question(future, question):
                results = future.result()[1]
            else:
                results = self.searcher.invoke(question)

            # 显示搜索器返回
            msg_console.update(
                Panel(
                    SearchRespShowComp(question, results),
                    title="搜索器返回",
                )
            )

            # 填充选项
            status = self.fill(question, results)
            submit_error = None
            # 未匹配答案时不提交，避免用空答案覆盖已有作答。
            if status:
                # 提交间隔从拿到题目时开始计算，搜题耗时计入间隔
                remaining = self.persubmit_delay - (time.monotonic() - question_started)
                if remaining > 0:
                    time.sleep(remaining)
                try:
                    result = self.exam_dto.submit(index=index, question=question)
                except Exception as error:
                    submit_error = error
                    self.submit_failed_cnt += 1
                    self.logger.warning(
                        f"题目提交失败 -> {error.__class__.__name__} {error} " f"[{self.exam_dto}]"
                    )
                    msg_console.update(
                        Panel(
                            f"{error.__class__.__name__} {error}",
                            title="提交失败！",
                            border_style="red",
                        )
                    )
                else:
                    self.logger.info(f"提交成功 [{self.exam_dto}]")
                    msg_console.update(
                        Panel(
                            JSON.from_data(result, ensure_ascii=False),
                            title="题目提交成功 QwQ！",
                            border_style="green",
                        )
                    )

            # 只有答案已匹配且提交明确成功时，才计入完成。
            if status and submit_error is None:
                self.completed_cnt += 1
                answer_display = f"[green]{question.answer}"
            else:
                self.incompleted_cnt += 1
                failure_reasons = []
                if not status:
                    failure_reasons.append("/".join(str(item.answer) for item in results))
                if submit_error is not None:
                    failure_reasons.append(
                        f"提交失败: {submit_error.__class__.__name__} {submit_error}"
                    )
                self.mistakes.append((question, "; ".join(filter(None, failure_reasons))))
                answer_display = "[red]提交失败" if submit_error else "[red]未匹配"

            tb.push_row(
                f"[green]{index + 1}[/] ({question.id})",
                question.type.name,
                question.value,
                answer_display,
            )
            refresh_title()
            self._notify_progress(
                processed_questions,
                known_total,
                f"已处理第 {processed_questions} 题",
                counter_increment=1,
            )

        # 答题完毕处理
        self.finish_flag = True

        # 没有错误
        if self.incompleted_cnt == 0 and self.submit_failed_cnt == 0:
            refresh_title()
            tb.border_style = "green"

            # 不自动交卷, 即退出工作流
            if not self.auto_final_submit:
                self._notify_progress(
                    processed_questions,
                    known_total or processed_questions,
                    "答题任务已完成",
                )
                return True

            # 交卷确认不通过, 即退出工作流
            if self.cb_confirm_submit is not None:
                if not self.cb_confirm_submit(
                    self.completed_cnt,
                    self.incompleted_cnt,
                    self.mistakes,
                    self.exam_dto,
                ):
                    self._notify_progress(
                        processed_questions,
                        known_total or processed_questions,
                        "答题完成，已取消交卷",
                    )
                    return False

            # 提交试题
            try:
                result = self.exam_dto.final_submit()
            except APIError as e:
                self._notify_progress(
                    processed_questions,
                    known_total or processed_questions,
                    f"试题交卷失败：{e}",
                )
                self.logger.warning(
                    f"试题交卷失败 -> {e.__class__.__name__} {e.__str__()} [{self.exam_dto}]"
                )
                msg_console.update(
                    Panel(
                        f"{e.__class__.__name__} {e.__str__()}",
                        title="交卷失败！",
                        border_style="red",
                    )
                )
                return False
            else:
                self._notify_progress(
                    processed_questions,
                    known_total or processed_questions,
                    "答题与交卷已完成",
                )
                self.logger.info(f"交卷成功 [{self.exam_dto}]")
                msg_console.update(
                    Panel(
                        JSON.from_data(result, ensure_ascii=False),
                        title="交卷成功 QAQ！",
                        border_style="green",
                    )
                )
                return True

        # 存在错误
        else:
            refresh_title()
            tb.border_style = "red"
            msg_console.update(
                Panel(
                    Align.center(
                        f"[red]{self.incompleted_cnt} 道试题未完成, 请查看日志了解详情"
                        + (", 即将临时保存！" if self.enable_fallback_save else "！"),
                        vertical="middle",
                    ),
                    title="试题未完成",
                    highlight=False,
                    style="red",
                )
            )
            self.logger.warning(f"试题未完成 [{self.exam_dto}]")
            self.logging_mistake()
            self.save_mistake()

            # 临时保存未完成的试卷
            if self.enable_fallback_save is True:
                try:
                    result = self.exam_dto.fallback_save()
                except APIError as e:
                    self.logger.warning(
                        f"试题保存失败 -> {e.__class__.__name__} {e.__str__()} [{self.exam_dto}]"
                    )
                    msg_console.update(
                        Panel(
                            f"{e.__class__.__name__} {e.__str__()}",
                            title="保存失败！",
                            border_style="red",
                        )
                    )
                else:
                    self.logger.info(f"试题保存成功 [{self.exam_dto}]")
                    msg_console.update(
                        Panel(
                            JSON.from_data(result, ensure_ascii=False),
                            title="保存成功 TAT！",
                            border_style="green",
                        )
                    )

        self._notify_progress(
            processed_questions,
            known_total or processed_questions,
            f"答题任务结束，未完成 {self.incompleted_cnt} 题",
        )
        return False


__all__ = ["QuestionResolver"]
