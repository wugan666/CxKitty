from openai import OpenAI

from cxapi.schema import QuestionModel
from logger import Logger

from . import SearcherBase, SearcherResp


class OpenAISearcher(SearcherBase):
    """OpenAI 兼容接口答题器。"""

    def __init__(self, **config) -> None:
        self.config = config
        # OpenAI 客户端线程安全，可同时发出多道题的请求
        self.max_concurrency = max(1, int(config.pop("concurrency", 4)))
        client_options = {
            "api_key": config["api_key"],
            "timeout": config.get("timeout", 30.0),
            "max_retries": config.get("max_retries", 1),
        }
        if config.get("base_url"):
            client_options["base_url"] = config["base_url"]
        self.client = OpenAI(**client_options)
        self.logger = Logger("OpenAISearcher")

    @staticmethod
    def _format_options(question: QuestionModel) -> str:
        if isinstance(question.options, dict):
            values = [f"{key}. {value}" for key, value in question.options.items()]
        elif isinstance(question.options, list):
            values = [str(value) for value in question.options]
        else:
            return ""
        return "选项：\n" + ";".join(values)

    def invoke(self, question: QuestionModel) -> SearcherResp:
        options = self._format_options(question)
        prompt = self.config["prompt"].format(
            type=question.type.name,
            value=question.value,
            options=options,
        )
        self.logger.info(f"生成 AI 提问：{prompt}")
        try:
            completion = self.client.chat.completions.create(
                model=self.config["model"],
                temperature=0.5,
                messages=[
                    {"role": "system", "content": self.config["system_prompt"]},
                    {
                        "role": "user",
                        "content": "单选题：示例题\n选项：\nA. 正确;B. 错误",
                    },
                    {"role": "assistant", "content": "A. 正确"},
                    {"role": "user", "content": prompt},
                ],
            )
            response = completion.choices[0].message.content or ""
        except Exception as error:
            return SearcherResp(-500, str(error), self, question.value, None)

        if isinstance(question.options, dict):
            if question.type.value == 0:
                normalized = response.strip()
                for key, value in question.options.items():
                    if normalized.startswith(f"{key}.") or value in normalized:
                        response = value
                        break
            elif question.type.value == 1:
                response = "#".join(
                    value for value in question.options.values() if value in response
                )

        self.logger.info(f"AI 返回结果：{response}")
        return SearcherResp(0, "ok", self, question.value, response)


__all__ = ["OpenAISearcher"]
