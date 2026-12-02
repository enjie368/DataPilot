'''SQL 生成用例的单测：全 Fake，不出网不花钱。'''

from __future__ import annotations

import pytest

from app.application import generate_sql
from app.application.generate_sql import GenerateSql, join_chunks, SchemaNotReady
from app.domain.models import LlmResponse, RetrievedChunk
from app.domain.ports import LlmClient, Retriever


class FakeLlm(LlmClient):
    '''记下调用参数、按预设内容回复的假模型。'''

    def __init__(self, content: str = "SELECT 1") -> None:
        '''预设这次要吐出来的内容。'''

        self.content = content
        self.calls: list[dict] = []

    def chat(self, messages: list[dict], tools: list[dict] | None = None,
             temperature: float = 0.0, max_tokens: int = 1024) -> LlmResponse:
        '''存下入参，按预设内容回一条。'''

        self.calls.append({"messages": messages, "temperature": temperature,
                           "max_tokens": max_tokens})
        return LlmResponse(content=self.content)


class FakeRetriever(Retriever):
    '''按预设片段返回的假检索器。'''

    def __init__(self, chunks: list[RetrievedChunk]) -> None:
        '''预设这次能召回哪些块。'''

        self.chunks = chunks
        self.calls: list[dict] = []

    def search(self, query: str, kb: str | None = None, top_k: int = 5,
               where: dict | None = None) -> list[RetrievedChunk]:
        '''记下检索参数，返回前 top_k 个预设块。'''

        self.calls.append({"query": query, "kb": kb, "top_k": top_k})
        return self.chunks[:top_k]


@pytest.fixture
def fake_prompt(monkeypatch):
    '''把模板加载换成假的，让用例不依赖 prompts/ 下的真实文件。'''

    seen: dict = {}

    def _load(name, version="v1", **variables):
        '''记录模板名、版本和变量，返回可断言的假提示词。'''

        seen["name"] = name
        seen["version"] = version
        seen["variables"] = variables
        return f"PROMPT<{variables.get('schema', '')}>"

    monkeypatch.setattr(generate_sql, "load_prompt", _load)
    return seen


def _chunk(text: str, index: int, score: float = 0.5) -> RetrievedChunk:
    '''造一段带 chunk_index 的召回结果。'''

    return RetrievedChunk(text=text, score=score, metadata={"chunk_index": index})


def test_returns_content_as_is(fake_prompt):
    '''模型直接给 SQL 时原样返回。'''

    assert GenerateSql(FakeLlm("SELECT 1"), FakeRetriever([_chunk("表", 1)])).execute("问题") == "SELECT 1"


def test_strips_sql_fence(fake_prompt):
    '''带 sql 语言标记的围栏要剥掉。'''

    assert GenerateSql(FakeLlm("```sql\nSELECT 1\n```"), FakeRetriever([_chunk("表", 1)])).execute("问题") == "SELECT 1"


def test_strips_bare_fence(fake_prompt):
    '''没有语言标记的围栏也要剥掉。'''

    assert GenerateSql(FakeLlm("```\nSELECT 1\n```"), FakeRetriever([_chunk("表", 1)])).execute("问题") == "SELECT 1"


def test_strips_leading_explanation(fake_prompt):
    '''围栏前多一句解释时，只留围栏里的内容。'''

    content = "这是查询语句：\n```sql\nSELECT 1\n```"
    assert GenerateSql(FakeLlm(content), FakeRetriever([_chunk("表", 1)])).execute("问题") == "SELECT 1"


def test_unclosed_fence_still_returns_sql(fake_prompt):
    '''模型漏写收尾围栏时也要能拿到 SQL。'''

    assert GenerateSql(FakeLlm("```sql\nSELECT 1"), FakeRetriever([_chunk("表", 1)])).execute("问题") == "SELECT 1"


def test_keeps_trailing_semicolon(fake_prompt):
    '''SQL 自己的分号不能被当垃圾剥掉。'''

    assert GenerateSql(FakeLlm("```sql\nSELECT 1;\n```"), FakeRetriever([_chunk("表", 1)])).execute("问题") == "SELECT 1;"


def test_question_goes_as_user_message(fake_prompt):
    '''问题必须作为 user 消息发出去，不能混进 system。'''

    llm = FakeLlm()
    GenerateSql(llm, FakeRetriever([_chunk("表", 1)])).execute("上个月GMV")
    assert llm.calls[0]["messages"][1] == {"role": "user", "content": "上个月GMV"}


def test_schema_goes_into_system_prompt(fake_prompt):
    '''召回到的片段必须出现在 system 提示词里。'''

    llm = FakeLlm()
    GenerateSql(llm, FakeRetriever([_chunk("dwd_order_item 订单明细", 1)])).execute("问题")
    assert "dwd_order_item 订单明细" in llm.calls[0]["messages"][0]["content"]


def test_temperature_is_zero(fake_prompt):
    '''评测要可复现，温度必须是 0。'''

    llm = FakeLlm()
    GenerateSql(llm, FakeRetriever([_chunk("表", 1)])).execute("问题")
    assert llm.calls[0]["temperature"] == 0.0


def test_max_tokens_forwarded(fake_prompt):
    '''传进去的 max_tokens 要原样带到模型调用。'''

    llm = FakeLlm()
    GenerateSql(llm, FakeRetriever([_chunk("表", 1)]), max_tokens=256).execute("问题")
    assert llm.calls[0]["max_tokens"] == 256


def test_retrieves_from_schema_kb(fake_prompt):
    '''只查 schema 库，不跨库。'''

    retriever = FakeRetriever([_chunk("表", 1)])
    GenerateSql(FakeLlm(), retriever).execute("问题")
    assert retriever.calls[0]["kb"] == "schema"


def test_chunks_joined_in_chunk_index_order(fake_prompt):
    '''召回顺序被打乱时，拼回去要按原文序号。'''

    chunks = [_chunk("第二段", 2, 0.9), _chunk("第一段", 1, 0.3)]
    prompt = GenerateSql(FakeLlm(), FakeRetriever(chunks)).execute("问题")
    assert join_chunks(chunks) == "第一段\n\n第二段"
    assert prompt


def test_empty_schema_raises(fake_prompt):
    '''schema 库为空时当场报错，不让模型瞎编表名。'''

    with pytest.raises(SchemaNotReady):
        GenerateSql(FakeLlm(), FakeRetriever([])).execute("问题")


def test_version_can_switch(fake_prompt):
    '''版本号要透传到模板加载，消融时靠它切 v1/v2。'''

    GenerateSql(FakeLlm(), FakeRetriever([_chunk("表", 1)]), version="v2").execute("问题")
    assert fake_prompt["version"] == "v2"


def test_real_v1_template_accepts_schema():
    '''不 mock 的集成点：真仓库 v1 模板能加载、变量被替换干净。'''

    llm = FakeLlm()
    GenerateSql(llm, FakeRetriever([_chunk("dwd_order_item 订单明细", 1)])).execute("问题")
    system = llm.calls[0]["messages"][0]["content"]
    assert "dwd_order_item 订单明细" in system
    assert "${schema}" not in system
