'''ask 路由的分流契约：文档、归因、普通问数三条通道各走各的。'''

from __future__ import annotations

import pytest

from app.application.react_agent import AgentResult
from app.domain.models import (AskAnswer, QueryMetrics, QueryResult, STATUS_OK,
                               STATUS_REJECTED, ValidationReport)
from app.interface.api import ask_router
from app.interface.api.auth import Identity
from app.interface.api.schemas import AskRequest

EAST = Identity(employee_id="1001", dept="east")
SESSION = "1001:"


def _answer() -> AskAnswer:
    '''一个最小的成功回答，三条通道共用。'''

    return AskAnswer(trace_id="tr_x", status=STATUS_OK, sql="",
                     validation=ValidationReport(), result=QueryResult(),
                     metrics=QueryMetrics())


class StubAsk:
    '''替身问数用例，记下收到的四元入参。'''

    def __init__(self) -> None:
        '''从空记录开始。'''

        self.calls: list[tuple[str, str, str, str]] = []

    def execute(self, question: str, session_id: str = "", dept: str = "",
                user_id: str = "") -> AskAnswer:
        '''记下入参并返回固定回答。'''

        self.calls.append((question, session_id, dept, user_id))
        return _answer()


class StubKnowledge:
    '''替身文档用例，记下收到的问题。'''

    def __init__(self) -> None:
        '''从空记录开始。'''

        self.calls: list[str] = []

    def execute(self, question: str, user_id: str = "") -> AskAnswer:
        '''记下问题并返回固定回答。'''

        self.calls.append(question)
        return _answer()


class StubAgent:
    '''替身 Agent，记下问题与历史，返回一段结论加一条 SQL。'''

    def __init__(self) -> None:
        '''从空记录开始。'''

        self.calls: list[tuple[str, list[dict[str, str]]]] = []

    def run(self, question: str,
            history: list[dict[str, str]] | None = None) -> AgentResult:
        '''记下入参并返回一条成功结果。'''

        self.calls.append((question, history or []))
        return AgentResult(answer="抖音跌了", sql="SELECT 1",
                           result=QueryResult(columns=["a"], rows=[[1]], row_count=1))


@pytest.fixture(autouse=True)
def _fresh_memory():
    '''每例清掉默认会话，避免上一例的归因历史串进下一例。'''

    ask_router.get_memory().forget(SESSION)


def _call(payload: AskRequest, use_case, kb_use_case,
          identity: Identity = EAST):
    '''直接调路由函数，绕过依赖注入；限流参数给 None。'''

    return ask_router.ask(payload, identity, None, use_case, kb_use_case)


def test_plain_question_goes_to_use_case(monkeypatch):
    '''普通问数走用例层，不建 Agent，会话键带工号。'''

    def _boom(regions):
        raise AssertionError("普通问数不该建 Agent")

    monkeypatch.setattr(ask_router, "get_react_agent", _boom)
    use_case, kb = StubAsk(), StubKnowledge()
    _call(AskRequest(question="各渠道成交额"), use_case, kb)

    assert len(use_case.calls) == 1
    assert use_case.calls[0][1] == SESSION
    assert use_case.calls[0][2] == "east"
    assert use_case.calls[0][3] == "1001"
    assert kb.calls == []


def test_docs_datasource_wins_over_why():
    '''ds_docs 优先：问句带「为什么」也走文档，不进 Agent。'''

    use_case, kb = StubAsk(), StubKnowledge()
    _call(AskRequest(question="为什么报销要走审批",
                     datasource_id=ask_router.DS_DOCS), use_case, kb)

    assert kb.calls == ["为什么报销要走审批"]
    assert use_case.calls == []


def test_why_question_goes_to_agent(monkeypatch):
    '''问原因走 ReAct，成功后按 agent 通道写记忆。'''

    stub = StubAgent()
    monkeypatch.setattr(ask_router, "get_react_agent", lambda regions: stub)
    monkeypatch.setattr(ask_router, "get_trace_repo", lambda: None)
    use_case, kb = StubAsk(), StubKnowledge()
    _call(AskRequest(question="为什么抖音GMV跌了"), use_case, kb)

    assert len(stub.calls) == 1
    assert use_case.calls == []
    assert ask_router.get_memory().last_channel(SESSION) == "agent"


def test_follow_up_continues_on_agent_channel(monkeypatch):
    '''上一轮是归因时，不带「为什么」的短追问也留在 Agent 通道。'''

    stub = StubAgent()
    monkeypatch.setattr(ask_router, "get_react_agent", lambda regions: stub)
    monkeypatch.setattr(ask_router, "get_trace_repo", lambda: None)
    ask_router.get_memory().remember(SESSION, "为什么抖音GMV跌了", "SELECT 1",
                                     channel="agent")
    use_case, kb = StubAsk(), StubKnowledge()
    _call(AskRequest(question="那上个月呢"), use_case, kb)

    assert use_case.calls == []
    assert stub.calls[0][1]


def test_cross_region_why_is_denied_without_agent(monkeypatch):
    '''归因问题点名了范围外区域，连 Agent 都不启动。'''

    def _boom(regions):
        raise AssertionError("越权问题不该建 Agent")

    monkeypatch.setattr(ask_router, "get_react_agent", _boom)
    use_case, kb = StubAsk(), StubKnowledge()
    answer = _call(AskRequest(question="为什么华北GMV跌了"), use_case, kb)

    assert answer.status == STATUS_REJECTED
    assert answer.sql == ""
