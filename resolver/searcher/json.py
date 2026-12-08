import difflib
import json
from pathlib import Path

from cxapi.schema import QuestionModel

from . import SearcherBase, SearcherResp


def filter_suffix(text: str) -> str:
    """过滤题目两端常见符号。"""
    return text.strip("()（）.。?？")


class JsonFileSearcher(SearcherBase):
    """JSON 数据库搜索器。"""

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

        for candidate, (source, answer) in self.db.items():
            if difflib.SequenceMatcher(a=candidate, b=normalized).ratio() >= 0.9:
                return SearcherResp(0, "ok", self, source, answer)
        return SearcherResp(-404, "题目未匹配", self, question.value, None)


__all__ = ["JsonFileSearcher"]
