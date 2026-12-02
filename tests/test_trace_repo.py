'''埋点仓储的单测：全 Fake，不连库，只验字段对齐和"写失败不影响问数"。'''

from __future__ import annotations

import json
import logging

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from app.application.ask_question import AskQuestion
from app.domain.models import QueryResult, QueryTrace, SqlCandidate
from app.domain.ports import TraceRepository
from app.interface.api.ask_router import feedback as feedback_endpoint
from app.interface.api.auth import Identity
from app.interface.api.schemas import FeedbackRequest
from app.infrastructure.trace_repo import (INSERT, UPDATE_FEEDBACK,
                                           MySqlTraceRepository)
from config.settings import Settings
OK_RESULT = QueryResult(columns=["c"], rows=[[1]], row_count=1)


class FakeCursor:
    '''记下一条语句；配置了异常就抛出去，否则回受影响行数。'''

    def __init__(self, log: list, boom: Exception | None = None, rowcount: int = 1) -> None:
        '''带共享日志和可选异常，boom 不为空时 execute 抛它。'''

        self.log = log
        self.boom = boom
        self.rowcount = rowcount

    def __enter__(self) -> "FakeCursor":
        '''进入 with 返回自己。'''

        return self

    def __exit__(self, *exc_info) -> None:
        '''退出 with 不做任何事。'''

        return None

    def execute(self, sql: str, params: tuple | None = None) -> None:
        '''记下一条语句；配置了异常就抛出去。'''

        if self.boom is not None:
            raise self.boom
        self.log.append((sql, params))
        return self.rowcount

class FakeConn:
    '''假连接：给假游标，关连接只记一笔。'''

    def __init__(self, log: list, boom: Exception | None = None,rowcount: int = 1) -> None:
        '''共享日志与游标要抛的异常。'''

        self.log = log
        self.boom = boom
        self.rowcount = rowcount

    def cursor(self) -> FakeCursor:
        '''返回假游标。'''

        return FakeCursor(self.log, self.boom, self.rowcount)

    def close(self) -> None:
        '''关连接记一笔，用于确认 finally 真的执行了。'''

        self.log.append(("close", None))


class FakeConnect:
    '''可调用的假连接工厂：能选"建连接就炸"或"执行语句才炸"。'''

    def __init__(self, connect_boom: Exception | None = None,
                 cursor_boom: Exception | None = None,
                 rowcount: int = 1) -> None:
        '''两种异常分别对应连不上库和表不存在。'''

        self.connect_boom = connect_boom
        self.cursor_boom = cursor_boom
        self.rowcount = rowcount
        self.kwargs: dict = {}
        self.log: list = []

    def __call__(self, **kwargs) -> FakeConn:
        '''记下连接参数，按配置返回连接或抛异常。'''

        self.kwargs = kwargs
        if self.connect_boom is not None:
            raise self.connect_boom
        return FakeConn(self.log, self.cursor_boom, self.rowcount)



class FakeGenerate:
    '''假生成器：固定吐一条 SQL 并带 token 用量，version 供埋点读取。'''

    version = "v1"

    def __init__(self, sql: str = "SELECT 1") -> None:
        '''记下要吐的 SQL。'''

        self.sql = sql

    def generate(self, question: str,history=None) -> SqlCandidate:
        '''不看问题，直接给预设 SQL 和固定用量。'''

        return SqlCandidate(sql=self.sql,
                            usage={"prompt_tokens": 10, "completion_tokens": 2})


class FakeExecutor:
    '''假执行器：固定返回 OK_RESULT，或固定的失败结果。'''

    def __init__(self, result: QueryResult | None = None) -> None:
        '''不传就是成功结果。'''

        self.result = result or OK_RESULT

    def run(self, sql: str, timeout_s: int = 30, max_rows: int = 1000) -> QueryResult:
        '''记都不记，直接给结果。'''

        return self.result


class FakeRepo(TraceRepository):
    '''假仓储：收到的埋点攒起来给用例断言。'''

    def __init__(self, hit: bool = True) -> None:
        '''从空列表开始攒，hit 控制反馈是否算命中。'''

        self.traces: list[QueryTrace] = []
        self.feedback_calls: list[tuple] = []
        self.hit = hit

    def record(self, trace: QueryTrace) -> None:
        '''收一条存一条。'''

        self.traces.append(trace)

    def set_feedback(self, trace_id: str, feedback: int, user_id: str = "") -> bool:
        '''记下反馈调用；默认算命中，未命中的用例自己设 hit=False。'''

        self.feedback_calls.append((trace_id, feedback, user_id))
        return self.hit


def _repo(factory: FakeConnect | None = None) -> MySqlTraceRepository:
    '''造一个不连真库的仓储，配置里塞个假密码避免读 .env 失败。'''

    return MySqlTraceRepository(Settings(db_password="x"), factory or FakeConnect())


def _trace(**kwargs) -> QueryTrace:
    '''造一条最小可用埋点，用例只覆盖自己要改的字段。'''

    base = {"trace_id": "tr_1", "question": "十月各渠道订单数", "sql": "SELECT 1"}
    base.update(kwargs)
    return QueryTrace(**base)


def test_placeholders_match_params():
    '''占位符数与参数数必须相等，不等的话真库要到执行阶段才报 1136。'''

    repo = _repo()
    assert INSERT.count("%s") == len(repo._params(_trace()))


def test_params_align_with_columns():
    '''按 INSERT 的列序逐位对一遍，防止以后改表忘了改代码。'''

    params = _repo()._params(_trace(
        validation_passed=True, retry_count=2, exec_ok=True, row_count=9,
        latency_ms=1200, prompt_tokens=1902, completion_tokens=58,
        cost_cny=0.0021, prompt_version="v1"))
    assert params[0] == "tr_1"
    assert params[6] == "SELECT 1"
    assert params[7] == 1
    assert params[8] == 2
    assert params[9] == 1
    assert params[10] == 9
    assert params[15] == "v1"


def test_empty_session_uses_trace_id():
    '''还没有会话概念，session_id 空着就用 trace_id 顶，避开 NOT NULL。'''

    assert _repo()._params(_trace())[1] == "tr_1"


def test_session_kept_when_given():
    '''真传了 session_id 就照用，不能被 trace_id 覆盖。'''

    assert _repo()._params(_trace(session_id="s_9"))[1] == "s_9"


def test_empty_recalled_tables_is_json_array():
    '''没召回表也写 []，报表里 JSON_LENGTH 才能统一处理。'''

    value = _repo()._params(_trace())[5]
    assert value == "[]"
    assert json.loads(value) == []


def test_recalled_tables_serialized():
    '''表名数组序列化成 JSON，中文不转义。'''

    value = _repo()._params(_trace(recalled_tables=("dwd_order_item", "dim_date")))[5]
    assert json.loads(value) == ["dwd_order_item", "dim_date"]


def test_connect_uses_write_account():
    '''埋点必须走写账号：只读账号 datapilot_ro 没有 INSERT 权限。'''

    factory = FakeConnect()
    _repo(factory).record(_trace())
    assert factory.kwargs["user"] == "root"
    assert factory.kwargs["autocommit"] is True


def test_record_writes_one_row_and_closes():
    '''record 发一条 INSERT 就走 finally 关连接。'''

    factory = FakeConnect()
    _repo(factory).record(_trace())
    assert factory.log[0][0] == INSERT
    assert factory.log[-1][0] == "close"


def test_record_swallows_connect_error(caplog):
    '''连不上库只记一条 warning，异常不许穿到问数主流程。'''

    caplog.set_level(logging.WARNING)
    _repo(FakeConnect(connect_boom=RuntimeError("连不上"))).record(_trace())
    assert "埋点写入失败" in caplog.text


def test_record_swallows_execute_error(caplog):
    '''INSERT 报错（表没建）同样吞掉，并关掉连接。'''

    caplog.set_level(logging.WARNING)
    factory = FakeConnect(cursor_boom=RuntimeError("表不存在"))
    _repo(factory).record(_trace())
    assert "埋点写入失败" in caplog.text
    assert factory.log[-1][0] == "close"


def test_ask_question_records_one_trace():
    '''一次成功问数落一行，字段与返回的回答必须对得上。'''

    repo = FakeRepo()
    answer = AskQuestion(FakeGenerate(), FakeExecutor(),
                         repo).execute("十月各渠道订单数", dept="all")
    assert len(repo.traces) == 1
    trace = repo.traces[0]
    assert trace.trace_id == answer.trace_id
    assert trace.question == "十月各渠道订单数"
    assert trace.exec_ok is True
    assert trace.row_count == 1
    assert trace.prompt_version == "v1"
    assert trace.prompt_tokens == 10
    assert trace.latency_ms == answer.metrics.latency_ms


def test_ask_question_records_rejected():
    '''执行失败也要落一行且 exec_ok=0，否则失败率统计不到。'''

    repo = FakeRepo()
    failed = QueryResult(error="SQL 执行失败（1064）：语法错")
    answer = AskQuestion(FakeGenerate(), FakeExecutor(failed),
                         repo).execute("各渠道成交额", dept="all")
    assert answer.status == "rejected"
    assert repo.traces[0].exec_ok is False
    assert repo.traces[0].question == "各渠道成交额"


def test_ask_question_skips_without_repo():
    '''不注入仓储就不写库，W2 的老用例零改动。'''

    answer = AskQuestion(FakeGenerate(), FakeExecutor()).execute("各渠道成交额", dept="all")
    assert answer.status == "ok"


def test_feedback_update_params_order():
    '''UPDATE 只碰 feedback 一列，参数顺序是 反馈值 → trace → 用户。'''

    factory = FakeConnect()
    _repo(factory).set_feedback("tr_1", -1, "1001")
    sql, params = factory.log[0]
    assert sql == UPDATE_FEEDBACK
    assert params == (-1, "tr_1", "1001")
    assert "SET feedback" in sql
    assert sql.count("%s") == 3


def test_feedback_returns_true_on_hit():
    '''命中一行返回 True。'''

    assert _repo(FakeConnect(rowcount=1)).set_feedback("tr_1", 1, "1001") is True


def test_feedback_returns_false_when_missing():
    '''没这条记录或不是本人的行，rowcount 为 0，返回 False。'''

    assert _repo(FakeConnect(rowcount=0)).set_feedback("tr_x", 1, "1001") is False


def test_feedback_swallows_error(caplog):
    '''连不上库也返回 False，不把异常抛给接口层。'''

    caplog.set_level(logging.WARNING)
    repo = _repo(FakeConnect(cursor_boom=RuntimeError("表不存在")))
    assert repo.set_feedback("tr_1", 1, "1001") is False
    assert "反馈写入失败" in caplog.text


def test_feedback_allows_unowned_row():
    '''历史行 user_id 为 NULL 时任何登录用户可反馈，有主的必须本人。'''

    factory = FakeConnect()
    _repo(factory).set_feedback("tr_1", 1, "1001")
    assert "user_id IS NULL OR user_id = %s" in factory.log[0][0]


def test_feedback_endpoint_ok():
    '''命中时返回 200 语义，并把身份里的工号带给仓储。'''

    repo = FakeRepo(hit=True)
    response = feedback_endpoint(FeedbackRequest(trace_id="tr_1", feedback=-1),
                                 Identity(employee_id="1001", dept="east"), repo)
    assert response.updated is True
    assert response.feedback == -1
    assert repo.feedback_calls == [("tr_1", -1, "1001")]


def test_feedback_endpoint_missing_404():
    '''改不到就 404，不区分"不存在"和"不是你的"，避免探测。'''

    repo = FakeRepo(hit=False)
    with pytest.raises(HTTPException) as exc:
        feedback_endpoint(FeedbackRequest(trace_id="tr_x", feedback=1),
                          Identity(employee_id="1001", dept="east"), repo)
    assert exc.value.status_code == 404


def test_feedback_endpoint_rejects_bad_value():
    '''只收 -1 / 0 / 1，其它值在 pydantic 层就 422。'''

    with pytest.raises(ValidationError):
        FeedbackRequest(trace_id="tr_1", feedback=5)


def test_insert_placeholders_still_match():
    '''改了文件不该动 INSERT，占位符与参数仍要相等。'''

    assert INSERT.count("%s") == len(_repo()._params(
        QueryTrace(trace_id="tr_1", question="q", sql="SELECT 1")))
