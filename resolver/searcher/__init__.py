import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Optional

from cxapi.schema import QuestionModel
from logger import Logger


@dataclass
class SearcherResp:
    """搜索器返回协议"""

    code: int  # 错误代码
    message: str  # 错误信息
    searcher: "SearcherBase"  # 搜索器对象
    question: str  # 源题干信息
    answer: Optional[str]  # 答案

    def __repr__(self) -> str:
        return f"SearchResp(code={self.code}, message={self.message}, searcher={self.searcher}, question={self.question}, answer={self.answer})"


class SearcherBase:
    """搜索器基类

    ``max_concurrency`` 表示同一搜索器实例允许同时处理的请求数。
    默认 1：大多数搜索器在实例上保存请求状态，且在线题库普遍限流。
    """

    max_concurrency: int = 1

    def invoke(self, question: QuestionModel) -> SearcherResp:
        """搜题器调用接口
        >>> SearchResp(
        >>>     code=0,  # 错误码为 0 表示成功, 否则为失败
        >>>     message=ok,  # 错误信息, 默认为 ok
        >>>     question=题目,
        >>>     answer=答案
        >>> )
        """
        raise NotImplementedError


class MultiSearcherWrapper:
    """搜索器封装

    多个搜索器并行调用；同一搜索器按其 ``max_concurrency`` 限流，保证线程安全。
    可被多个线程同时调用（课程内并行答题、试题预搜索）。
    """

    slot: list[SearcherBase]  # 搜索器槽位
    logger: Logger  # 日志记录器

    def __init__(self) -> None:
        self.logger = Logger("Searcher")
        self.slot = []
        self._gates: list[threading.BoundedSemaphore] = []
        self._pool: ThreadPoolExecutor | None = None
        self._pool_lock = threading.Lock()

    def add(self, searcher: SearcherBase) -> None:
        """添加搜索器
        Args:
            searcher: 欲添加的搜索器对象
        """
        if not isinstance(searcher, SearcherBase):
            raise TypeError
        self.slot.append(searcher)
        self._gates.append(threading.BoundedSemaphore(max(1, int(searcher.max_concurrency))))

    def _call(self, index: int, question: QuestionModel) -> SearcherResp:
        searcher = self.slot[index]
        with self._gates[index]:
            try:
                return searcher.invoke(question)
            except Exception as error:  # 单个搜索器异常不影响其他搜索器
                return SearcherResp(-500, f"{error.__class__.__name__}: {error}", searcher, question.value, None)

    def _executor(self) -> ThreadPoolExecutor:
        with self._pool_lock:
            if self._pool is None:
                workers = max(2, sum(max(1, int(s.max_concurrency)) for s in self.slot))
                self._pool = ThreadPoolExecutor(max_workers=min(32, workers), thread_name_prefix="searcher")
            return self._pool

    def invoke(self, question: QuestionModel) -> list[SearcherResp]:
        """调用搜索器
        Args:
            question: 题目数据模型
        Returns:
            list[SearchResp]: 搜索器响应列表 (与搜索器配置顺序一致)
        """
        if not self.slot:
            raise RuntimeError("至少需要加载一个搜索器")
        if len(self.slot) == 1:
            result = [self._call(0, question)]
        else:
            executor = self._executor()
            futures = [executor.submit(self._call, index, question) for index in range(len(self.slot))]
            result = [future.result() for future in futures]
        self.logger.info(f"搜索器调用成功 (共 {len(result)} 个结果)")
        self.logger.debug(f"搜索器 Req={question} Rsp={result}")
        return result


__all__ = ["SearcherResp", "SearcherBase", "MultiSearcherWrapper"]
