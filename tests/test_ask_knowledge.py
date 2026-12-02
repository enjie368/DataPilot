'''制度问答的契约测试：分流、命中作答、未命中不花钱、埋点字段。'''

from __future__ import annotations

import pytest
import time

from app.application.ask_knowledge import (EMPTY_REPLY_ANSWER, KB_DOCS, NO_HIT_ANSWER,
                                           AskKnowledge, route_channel)
from app.interface.api.ask_router import _agent_answer, _is_why
from app.application.react_agent import AgentResult
from app.domain.models import QueryResult

from app.domain.models import LlmResponse, RetrievedChunk, STATUS_OK


class FakeRetriever:
    '''按给定分数返回命中，记下被问到的库名与条数。'''

    def __init__(self, hits=None, error=None) -> None:
        '''默认无命中，可注入异常模拟检索层故障。'''

        self._hits = list(hits or [])
        self._error = error
        self.calls: list[tuple[str, str | None, int]] = []

    def search(self, query: str, kb: str | None = None, top_k: int = 5,
               where: dict | None = None) -> list[RetrievedChunk]:
        '''记下参数，按注入的异常或命中返回。'''

        self.calls.append((query, kb, top_k))
        if self._error is not None:
            raise self._error
        return self._hits[:top_k]


class FakeLlm:
    '''返回固定正文与用量，记下收到的提示词。'''

    def __init__(self, content: str = "普通员工住宿上限 450 元。", usage=None) -> None:
        '''正文与用量可注入，默认按千字输入的量级。'''

        self._content = content
        self._usage = ({"prompt_tokens": 1000, "completion_tokens": 50}
                       if usage is None else usage)
        self.prompts: list[str] = []

    def chat(self, messages: list[dict], tools=None, temperature: float = 0.0,
             max_tokens: int = 1024) -> LlmResponse:
        '''记下提示词，回一条固定的。'''

        self.prompts.append(messages[0]["content"])
        return LlmResponse(content=self._content, usage=self._usage)


class FakeTraceRepo:
    '''收下埋点，供断言字段。'''

    def __init__(self) -> None:
        '''空列表起步。'''

        self.traces = []

    def record(self, trace) -> None:
        '''存一份。'''

        self.traces.append(trace)

    def set_feedback(self, trace_id: str, feedback: int, user_id: str = "") -> bool:
        '''文档通道不改反馈，恒返回未命中。'''

        return False


def _hit(text: str = "一类城市普通员工住宿上限 450 元/晚。", score: float = 0.62,
         chunk_index: int = 0) -> RetrievedChunk:
    '''造一条命中，来源固定 docs.md 方便断言。'''

    return RetrievedChunk(text=text, score=score,
                          metadata={"source": "docs.md", "chunk_index": chunk_index})


def _use_case(hits=None, llm=None, repo=None, **kwargs) -> AskKnowledge:
    '''拼一个只依赖假实现的用例，默认带一条 0.62 的命中。'''

    return AskKnowledge(
        retriever=FakeRetriever(_hit() and (hits if hits is not None else [_hit()])),
        llm=llm or FakeLlm(),
        trace_repo=repo,
        **kwargs,
    )


def test_data_word_goes_to_sql():
    '''带数据词的句子哪怕在问制度，也必须走问数，不能答成政策。'''

    assert route_channel("2026年10月各渠道成交额") == "data"
    assert route_channel("华东订单排名") == "data"


def test_policy_question_goes_to_docs():
    '''没有数据词的句子走文档，"多少"不算数据词。'''

    assert route_channel("住宿标准是多少") == KB_DOCS
    assert route_channel("报销要在几天内提交") == KB_DOCS


def test_docs_datasource_forces_docs():
    '''显式指定文档源时，即使含数据词也走文档。'''

    assert route_channel("成交额排名", "ds_docs") == KB_DOCS


def test_route_is_case_insensitive():
    '''GMV 小写后仍要命中词表。'''

    assert route_channel("GMV 排名") == "data"


def test_hit_answers_with_model():
    '''命中就调一次模型，答案取模型正文。'''

    llm = FakeLlm()
    answer = _use_case(llm=llm).execute("住宿标准是多少")

    assert answer.status == STATUS_OK
    assert answer.answer == "普通员工住宿上限 450 元。"
    assert len(llm.prompts) == 1


def test_hit_keeps_sql_empty():
    '''文档通道不产 SQL，结果表必须为空，前端靠 answer 判断。'''

    answer = _use_case().execute("住宿标准是多少")

    assert answer.sql == ""
    assert answer.result.rows == []
    assert answer.result.row_count == 0


def test_citations_carry_source_and_score():
    '''引用要带来源、段号、分数，前端才能标出处。'''

    answer = _use_case().execute("住宿标准是多少")
    first = answer.citations[0]

    assert len(answer.citations) == 1
    assert first["source"] == "docs.md"
    assert first["chunk_index"] == 0
    assert first["score"] == 0.62


def test_citation_text_is_truncated():
    '''引用原文截到 200 字，避免响应体被整段撑大。'''

    answer = _use_case(hits=[_hit(text="甲" * 300)]).execute("住宿标准是多少")

    assert len(answer.citations[0]["text"]) == 200


def test_context_numbers_align_with_citations():
    '''提示词里的编号必须和引用顺序一一对应。'''

    hits = [_hit(text="第一条", chunk_index=0), _hit(text="第二条", chunk_index=1)]
    llm = FakeLlm()
    _use_case(hits=hits, llm=llm).execute("住宿标准是多少")

    assert "[1] 第一条" in llm.prompts[0]
    assert "[2] 第二条" in llm.prompts[0]


def test_search_is_scoped_to_docs():
    '''只扫 docs 一个库，条数取构造参数 top_k。'''

    retriever = FakeRetriever([_hit()])
    AskKnowledge(retriever=retriever, llm=FakeLlm()).execute("住宿标准是多少")

    assert retriever.calls == [("住宿标准是多少", KB_DOCS, 4)]


def test_low_score_skips_model():
    '''分数不达标就当没命中，一次模型调用都不该发生。'''

    llm = FakeLlm()
    answer = _use_case(hits=[_hit(score=0.2)], llm=llm).execute("住宿标准是多少")

    assert answer.answer == NO_HIT_ANSWER
    assert answer.citations == ()
    assert llm.prompts == []


def test_score_on_threshold_counts_as_hit():
    '''阈值是大于等于，刚好 0.35 要算命中。'''

    llm = FakeLlm()
    _use_case(hits=[_hit(score=0.35)], llm=llm).execute("住宿标准是多少")

    assert len(llm.prompts) == 1


def test_blank_question_skips_search():
    '''空白问题连检索都不用发。'''

    retriever = FakeRetriever([_hit()])
    answer = AskKnowledge(retriever=retriever, llm=FakeLlm()).execute("   ")

    assert retriever.calls == []
    assert answer.answer == NO_HIT_ANSWER


def test_search_error_is_treated_as_no_hit():
    '''检索层挂了降级成没查到，不能把整个接口炸成 500。'''

    llm = FakeLlm()
    use_case = AskKnowledge(retriever=FakeRetriever(error=RuntimeError("chroma down")),
                            llm=llm)
    answer = use_case.execute("住宿标准是多少")

    assert answer.answer == NO_HIT_ANSWER
    assert llm.prompts == []


def test_empty_model_reply_falls_back():
    '''模型回空串时要说有资料但没整理出来，不能说没有相关内容。'''

    answer = _use_case(llm=FakeLlm(content="")).execute("住宿标准是多少")

    assert answer.answer == EMPTY_REPLY_ANSWER
    assert answer.answer != NO_HIT_ANSWER


def test_cost_follows_token_price():
    '''成本按 2 元/百万输入、8 元/百万输出算。'''

    answer = _use_case().execute("住宿标准是多少")

    assert answer.metrics.prompt_tokens == 1000
    assert answer.metrics.completion_tokens == 50
    assert answer.metrics.cost_cny == pytest.approx(0.0024)


def test_no_hit_costs_nothing():
    '''没调模型就不能记 token 和成本。'''

    answer = _use_case(hits=[_hit(score=0.1)]).execute("住宿标准是多少")

    assert answer.metrics.prompt_tokens == 0
    assert answer.metrics.completion_tokens == 0
    assert answer.metrics.cost_cny == 0.0


def test_trace_records_docs_intent():
    '''埋点走 docs intent，row_count 记引用条数，版本带 rag 前缀。'''

    repo = FakeTraceRepo()
    _use_case(repo=repo).execute("住宿标准是多少", user_id="1001")
    trace = repo.traces[0]

    assert trace.intent == "docs"
    assert trace.user_id == "1001"
    assert trace.row_count == 1
    assert trace.prompt_version == "rag/v1"
    assert trace.sql == ""
    assert trace.exec_ok is True


def test_trace_written_even_when_no_hit():
    '''没命中也要落一行，否则统计不出"问了多少次答不上"。'''

    repo = FakeTraceRepo()
    _use_case(hits=[_hit(score=0.1)], repo=repo).execute("住宿标准是多少")

    assert repo.traces[0].row_count == 0
    assert repo.traces[0].exec_ok is True


def test_trace_is_optional():
    '''没接埋点仓储也要能跑，离线评测就靠这个。'''

    answer = _use_case(repo=None).execute("住宿标准是多少")

    assert answer.status == STATUS_OK


def test_why_words_route_to_react():
    '''问涨跌原因的句子要进 ReAct，否则归因永远没机会被调用。'''

    assert _is_why("华东手机品类为什么跌这么多")
    assert _is_why("10月成交额下降的原因")


def test_policy_question_is_not_why():
    '''带制度词的句子先被排除，免得"为什么报销要审批"被送去查库。'''

    assert not _is_why("为什么报销要提前三天申请")
    assert not _is_why("住宿超标的原因怎么处理")


def test_plain_question_is_not_why():
    '''没问原因的句子不触发 ReAct。'''

    assert not _is_why("2026年10月各渠道成交额")
    assert not _is_why("")


def test_agent_answer_maps_fields():
    '''AgentResult 的结论、SQL、结果表要原样搬到 AskAnswer。'''

    result = AgentResult(answer="主因是华东手机，-569457",
                         sql="SELECT 1",
                         result=QueryResult(columns=["a"], rows=[[1]], row_count=1),
                         usage={"prompt_tokens": 1000, "completion_tokens": 100})
    answer = _agent_answer(result, "为什么跌", "1001", time.perf_counter())

    assert answer.status == STATUS_OK
    assert answer.answer == "主因是华东手机，-569457"
    assert answer.sql == "SELECT 1"
    assert answer.result.row_count == 1
    assert answer.trace_id.startswith("tr_")


def test_agent_answer_counts_cost():
    '''成本按问数同一套价目表算，30 条记录才能横向比。'''

    result = AgentResult(answer="ok", usage={"prompt_tokens": 1000,
                                             "completion_tokens": 100})
    answer = _agent_answer(result, "为什么跌", "1001", time.perf_counter())

    assert answer.metrics.prompt_tokens == 1000
    assert answer.metrics.cost_cny == pytest.approx(0.0028)


def test_agent_answer_keeps_chart():
    '''make_chart 生成的 option 要透传到响应，前端直接用。'''

    option = {"series": [{"type": "bar"}]}
    result = AgentResult(answer="ok", chart=option)
    answer = _agent_answer(result, "为什么跌", "1001", time.perf_counter())

    assert answer.chart == option


def test_agent_answer_marks_exec_error():
    '''取数失败时 exec_ok 为假，统计成功率时不会被算成成功。'''

    result = AgentResult(answer="没数据", result=QueryResult(error="SQL 执行失败"))
    answer = _agent_answer(result, "为什么跌", "1001", time.perf_counter())

    assert answer.result.error == "SQL 执行失败"

