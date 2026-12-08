import difflib
import json
from pathlib import Path

from cxapi.schema import QuestionModel

from . import SearcherBase, SearcherResp


def filter_suffix(text: str) -> str:
    """过滤题目两端常见符号。"""
    return text.strip("()（）.。?？")


class JsonFileSearcher(SearcherBase):
    """JSON 数据库搜索器（只读，线程安全）。"""

    max_concurrency = 8

    def __init__(self, file_path: Path | str) -> None:
        try:
            with open(file_path, "r", encoding="utf8") as fp:
                database = json.load(fp)
        except (OSError, json.JSONDecodeError) as error:
            raise RuntimeError("JSON 题库文件无效, 请检查配置") from error
        if not isinstance(database, dict):
            raise RuntimeError("JSON 题库根节点必须是对象")
        self.db = {
            filter_suffix(str(question)): (str(question), answer)
            for question, answer in database.items()
        }

    def invoke(self, question: QuestionModel) -> SearcherResp:
        normalized = filter_suffix(question.value)
        if matched := self.db.get(normalized):
            source, answer = matched
            return SearcherResp(0, "ok", self, source, answer)

        # 模糊匹配取最高相似度，先用廉价的长度与 quick_ratio 预筛
        best: tuple[float, str, object] | None = None
        length = len(normalized)
        matcher = difflib.SequenceMatcher(b=normalized, autojunk=False)
        for candidate, (source, answer) in self.db.items():
            if length and abs(len(candidate) - length) > length * 0.2 + 2:
                continue
            matcher.set_seq1(candidate)
            if matcher.real_quick_ratio() < 0.9 or matcher.quick_ratio() < 0.9:
                continue
            ratio = matcher.ratio()
            if ratio >= 0.9 and (best is None or ratio > best[0]):
                best = (ratio, source, answer)
        if best is not None:
            return SearcherResp(0, "ok", self, best[1], best[2])
        return SearcherResp(-404, "题目未匹配", self, question.value, None)


__all__ = ["JsonFileSearcher"]
