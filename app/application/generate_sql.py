'''SQL 生成用例：召回 schema → 填模板 → 调模型 → 剥掉代码块围栏。'''

from __future__ import annotations

from app.application.memory import MEMORY_HINT
from app.application.prompt_loader import load_prompt
from app.domain.models import RetrievedChunk, SqlCandidate
from app.domain.ports import LlmClient, Retriever
from config.settings import BASE_DIR

PROMPT_NAME = "nl2sql"
METRICS_PATH = BASE_DIR / "knowledge" / "metrics.md"

class SchemaNotReady(Exception):
    '''schema 知识库为空或没灌过，属于环境没准备好，不是用户的问题。'''


def strip_code_fence(text: str) -> str:
    '''去掉模型爱加的代码块围栏和前后多余文字，只留 SQL 本身。'''

    body = text.strip()
    if "```" in body:
        after = body[body.index("```") + 3:]
        if "\n" in after:
            after = after.split("\n", 1)[1]
        end = after.rfind("```")
        if end != -1:
            after = after[:end]
        body = after
    return body.strip()


def join_chunks(chunks: list[RetrievedChunk]) -> str:
    '''把召回片段按原文顺序拼回去，相似度只用来筛选不定顺序。'''

    ordered = sorted(chunks, key=lambda item: item.metadata.get("chunk_index", 0))
    return "\n\n".join(item.text for item in ordered)


class GenerateSql:
    '''中文问题 → 一条 SELECT。'''

    def __init__(self, llm: LlmClient, retriever: Retriever, version: str = "v1",
                 schema_top_k: int = 8, max_tokens: int = 512) -> None:
        '''注入模型与检索端口，版本号和 top_k 留作消融开关。'''

        self._llm = llm
        self._retriever = retriever
        self._version = version
        self._schema_top_k = schema_top_k
        self._max_tokens = max_tokens

    @property
    def version(self) -> str:
        '''当前用的提示词版本，埋点和消融对比都靠它分组。'''

        return self._version

    def execute(self, question: str) -> str:
        '''一次问答生成一条 SQL，失败抛异常而不是返回空字符串。'''

        return self.generate(question).sql

    def generate(self, question: str,
                 history: list[dict[str, str]] | None = None) -> SqlCandidate:
        '''同 execute，但把这一次的 token 用量一并带出来给上层记账。'''

        schema = self._schema_context(question)
        prompt = load_prompt(PROMPT_NAME, self._version, schema=schema,
                             metrics=self._metrics_context())
        resp = self._llm.chat(self._messages(prompt, question, history),
                              temperature=0.0, max_tokens=self._max_tokens)
        return SqlCandidate(sql=strip_code_fence(resp.content), usage=resp.usage)

    def _messages(self, prompt: str, question: str,
                  history: list[dict[str, str]] | None) -> list[dict[str, str]]:
        '''有历史才追加增量改写提示，历史消息夹在本次提问前面。'''

        system = prompt + MEMORY_HINT if history else prompt
        messages: list[dict[str, str]] = [{"role": "system", "content": system}]
        messages.extend(history or [])
        messages.append({"role": "user", "content": question})
        return messages

    def _schema_context(self, question: str) -> str:
        '''按问题召回表结构卡片，空库直接报错，不让模型在没有表时瞎编。'''

        chunks = self._retriever.search(question, kb="schema", top_k=self._schema_top_k)
        if not chunks:
            raise SchemaNotReady("schema 知识库为空，先跑 python scripts/ingest.py --kb schema" )
        return join_chunks(chunks)

    def _metrics_context(self) -> str:
        '''读口径字典全文当提示词变量，文件不在就退化成空串。'''

        if not METRICS_PATH.is_file():
            return ""
        return METRICS_PATH.read_text(encoding="utf-8")