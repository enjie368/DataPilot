'''制度问答：检索原文、按原文作答，检索不到就明说没有。'''

from __future__ import annotations

import time
from typing import Any
from uuid import uuid4

from app.application.prompt_loader import load_prompt
from app.domain.models import (AskAnswer, QueryMetrics, QueryResult, QueryTrace,
                               RetrievedChunk, STATUS_OK, ValidationReport)
from app.domain.ports import LlmClient, Retriever, TraceRepository

KB_DOCS = "docs"
CITE_CHARS = 200

NO_HIT_ANSWER = "资料里没有和这个问题相关的内容。可以换个说法，或者确认这份制度是否已经录入。"
EMPTY_REPLY_ANSWER = "资料里有相关内容，但没能整理成答案，请查看下方引用原文。"

DATA_WORDS = (
    "成交额", "销售额", "gmv", "订单", "单量", "销量", "件数", "客单价", "单价",
    "退款", "退货", "买家", "转化", "毛利", "利润", "收入", "优惠", "折扣",
    "占比", "同比", "环比", "排名", "趋势", "渠道", "品类", "区域", "字段", "口径",
)


def route_channel(question: str, datasource_id: str = "ds_ecom") -> str:
    '''判断这一问走问数还是走制度：指定文档源直接走制度，否则数据词优先。'''

    if datasource_id == "ds_docs":
        return KB_DOCS
    text = (question or "").strip().lower()
    return "data" if any(word in text for word in DATA_WORDS) else KB_DOCS


class AskKnowledge:
    '''一次制度问答：命中就按原文答，不命中连模型都不调。'''

    def __init__(self, retriever: Retriever, llm: LlmClient,
                 trace_repo: TraceRepository | None = None,
                 top_k: int = 4, min_score: float = 0.35, version: str = "v1",
                 price_in: float = 2.0, price_out: float = 8.0) -> None:
        '''注入检索与模型两个端口，阈值条数可调所以测试能卡边界。'''

        self._retriever = retriever
        self._llm = llm
        self._trace_repo = trace_repo
        self._top_k = top_k
        self._min_score = min_score
        self._version = version
        self._price_in = price_in
        self._price_out = price_out

    def execute(self, question: str, user_id: str = "") -> AskAnswer:
        '''问题进，答案与引用出；命中与不命中都写一行埋点。'''

        started = time.perf_counter()
        text = (question or "").strip()
        hits = self._search(text) if text else []
        answer = self._answer(text, hits, started) if hits else self._no_hit(started)
        self._record(question, answer, user_id)
        return answer

    def _search(self, question: str) -> list[RetrievedChunk]:
        '''只扫 docs 库，低于阈值的直接扔掉；检索炸了就当没命中。'''

        try:
            hits = self._retriever.search(question, kb=KB_DOCS, top_k=self._top_k)
        except Exception:
            return []
        return [hit for hit in hits if hit.score >= self._min_score]

    def _answer(self, question: str, hits: list[RetrievedChunk],
                started: float) -> AskAnswer:
        '''把命中的原文编号拼进 prompt，让模型只说资料里有的东西。'''

        prompt = load_prompt("rag_answer", self._version,
                             context=self._context(hits), question=question)
        reply = self._llm.chat([{"role": "user", "content": prompt}])
        return AskAnswer(
            trace_id=self._trace_id(),
            status=STATUS_OK,
            sql="",
            validation=ValidationReport(),
            result=QueryResult(),
            metrics=self._metrics(reply.usage, started),
            answer=(reply.content or "").strip() or EMPTY_REPLY_ANSWER,
            citations=self._citations(hits),
        )

    def _no_hit(self, started: float) -> AskAnswer:
        '''一段都没命中就别花钱了，直接告诉用户查不到。'''

        return AskAnswer(
            trace_id=self._trace_id(),
            status=STATUS_OK,
            sql="",
            validation=ValidationReport(),
            result=QueryResult(),
            metrics=self._metrics({}, started),
            answer=NO_HIT_ANSWER,
            citations=(),
        )

    def _context(self, hits: list[RetrievedChunk]) -> str:
        '''把命中的几段原文编号拼起来，编号与 citations 顺序一一对应。'''

        return "\n\n".join(
            f"[{index}] {hit.text.strip()}"
            for index, hit in enumerate(hits, start=1)
        )

    def _citations(self, hits: list[RetrievedChunk]) -> tuple[dict[str, Any], ...]:
        '''引用只留来源、段号、分数和截断后的原文，避免响应过大。'''

        return tuple({
            "source": hit.metadata.get("source", ""),
            "chunk_index": hit.metadata.get("chunk_index", -1),
            "score": round(hit.score, 4),
            "text": hit.text.strip()[:CITE_CHARS],
        } for hit in hits)

    def _trace_id(self) -> str:
        '''和问数用同一种 id 格式，打赞踩时前端不用区分通道。'''

        return f"tr_{uuid4().hex[:12]}"

    def _metrics(self, usage: dict[str, Any], started: float) -> QueryMetrics:
        '''耗时按整条用例算，token 从模型回复的 usage 里取，没调模型就是 0。'''

        prompt_tokens = int(usage.get("prompt_tokens") or 0)
        completion_tokens = int(usage.get("completion_tokens") or 0)
        cost = (prompt_tokens * self._price_in
                + completion_tokens * self._price_out) / 1_000_000
        return QueryMetrics(
            latency_ms=int((time.perf_counter() - started) * 1000),
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            cost_cny=round(cost, 6),
        )

    def _record(self, question: str, answer: AskAnswer, user_id: str) -> None:
        '''文档通道单独打 intent，统计时能和问数分开算。'''

        if self._trace_repo is None:
            return
        self._trace_repo.record(QueryTrace(
            trace_id=answer.trace_id,
            question=question,
            user_id=user_id,
            intent="docs",
            sql="",
            validation_passed=True,
            exec_ok=True,
            row_count=len(answer.citations),
            latency_ms=answer.metrics.latency_ms,
            prompt_tokens=answer.metrics.prompt_tokens,
            completion_tokens=answer.metrics.completion_tokens,
            cost_cny=answer.metrics.cost_cny,
            prompt_version=f"rag/{self._version}",
        ))
