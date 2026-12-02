'''自修复循环的单测：全 Fake，不连库不调模型，只验"错几次改几次"的边界。'''

from __future__ import annotations

from app.application.self_repair import MAX_ATTEMPTS, RepairResult, SelfRepair, _fingerprint
from app.domain.models import LlmResponse, QueryResult, SqlCandidate, ValidationReport
from app.domain.ports import SqlExecutor

OK_ROWS = QueryResult(columns=["c"], rows=[[1]], row_count=1)


class FakeLlm:
    '''按队列依次吐出预设回复的假模型，同时记下每次发出去的 messages。'''

    def __init__(self, contents: list[str],
                 usage: dict | None = None) -> None:
        '''预备好每次要回的内容和固定的 token 用量。'''

        self.contents = list(contents)
        self.usage = usage or {"prompt_tokens": 100, "completion_tokens": 10}
        self.calls: list[list[dict]] = []

    def chat(self, messages: list[dict], tools=None, temperature: float = 0.0,
             max_tokens: int = 1024) -> LlmResponse:
        '''记下 messages，按队列顺序吐一条回复，队列空了就回 SELECT 1。'''

        self.calls.append(messages)
        content = self.contents.pop(0) if self.contents else "SELECT 1"
        return LlmResponse(content=content, usage=dict(self.usage))


class FakeExecutor(SqlExecutor):
    '''按队列依次返回结果；元素是异常实例就抛出去。'''

    def __init__(self, outcomes: list) -> None:
        '''预备每次执行的结果或要抛的异常。'''

        self.outcomes = list(outcomes)
        self.sqls: list[str] = []

    def run(self, sql: str, timeout_s: int = 30, max_rows: int = 1000) -> QueryResult:
        '''记下 SQL，按队列吐结果，队列空了就当成功。'''

        self.sqls.append(sql)
        item = self.outcomes.pop(0) if self.outcomes else OK_ROWS
        if isinstance(item, Exception):
            raise item
        return item


class AlwaysOk:
    '''永远放行的假校验器，用来单独观察执行失败路径。'''

    def __call__(self, sql: str) -> ValidationReport:
        '''不管什么 SQL 都报通过。'''

        return ValidationReport(passed=True, checks=("sqlglot_parse", "readonly_only"))


class RejectBad:
    '''命中预设列表就拒的假校验器，模拟幻觉字段被白名单拦下。'''

    def __init__(self, bad: set[str]) -> None:
        '''记下要被拒的那几条 SQL。'''

        self.bad = bad

    def __call__(self, sql: str) -> ValidationReport:
        '''在 bad 里就拒并给出原因，否则放行。'''

        if sql in self.bad:
            return ValidationReport(passed=False, checks=("column_whitelist",),
                                    reason="查询用到不存在的字段：age")
        return ValidationReport(passed=True, checks=("sqlglot_parse", "readonly_only"))


def test_first_try_ok_skips_rewrite():
    '''第一条就出表时一次模型都不该调，attempts 必须是 0。'''

    llm = FakeLlm([])
    executor = FakeExecutor([OK_ROWS])
    out = SelfRepair(llm, executor, validator=AlwaysOk()).repair(
        "有多少单", SqlCandidate(sql="SELECT 1"))

    assert isinstance(out, RepairResult)
    assert out.ok
    assert out.attempts == 0
    assert llm.calls == []


def test_rewrite_fixes_db_error():
    '''表名写错报 1146，改写后跑通，围栏要被剥掉且 token 要累加。'''

    executor = FakeExecutor([
        QueryResult(error="SQL 执行失败（1146）：Table 'dw.order_item' doesn't exist"),
        QueryResult(columns=["c"], rows=[[7]], row_count=1),
    ])
    llm = FakeLlm(["```sql\nSELECT COUNT(*) FROM dwd_order_item\n```"])
    out = SelfRepair(llm, executor, validator=AlwaysOk()).repair(
        "有多少单", SqlCandidate(sql="SELECT COUNT(*) FROM order_item"))

    assert out.ok
    assert out.attempts == 1
    assert out.sql == "SELECT COUNT(*) FROM dwd_order_item"
    assert out.result.rows == [[7]]
    assert out.usage["prompt_tokens"] == 100


def test_rejected_sql_never_reaches_database():
    '''被校验器拒掉的 SQL 一条都不能发到库里，只能回炉重写。'''

    bad = "SELECT age FROM dim_user"
    good = "SELECT city FROM dim_user"
    executor = FakeExecutor([QueryResult(columns=["city"], rows=[["北京"]], row_count=1)])
    llm = FakeLlm([good])
    out = SelfRepair(llm, executor, validator=RejectBad({bad})).repair(
        "各城市用户数", SqlCandidate(sql=bad))

    assert out.ok
    assert out.attempts == 1
    assert executor.sqls == [good]


def test_stops_after_max_attempts():
    '''一直报错时只准改 max_attempts 次，不能再多烧一轮模型。'''

    errors = [
        "SQL 执行失败（1064）：You have an error in your SQL syntax",
        "SQL 执行失败（1146）：Table 'x' doesn't exist",
        "SQL 执行失败（1054）：Unknown column 'y' in 'field list'",
        "SQL 执行失败（1235）：This version doesn't yet support",
    ]
    executor = FakeExecutor([QueryResult(error=e) for e in errors])
    llm = FakeLlm(["SELECT 1 FROM dwd_order_item", "SELECT 2 FROM dwd_order_item",
                   "SELECT 3 FROM dwd_order_item", "SELECT 4 FROM dwd_order_item"])
    out = SelfRepair(llm, executor, validator=AlwaysOk()).repair(
        "q", SqlCandidate(sql="SELECT 0 FROM a"))

    assert not out.ok
    assert out.attempts == MAX_ATTEMPTS == 3
    assert len(llm.calls) == 3


def test_stops_when_same_error_repeats():
    '''同一个错误换了字段名再犯一次，说明模型在瞎猜，立刻停。'''

    executor = FakeExecutor([
        QueryResult(error="SQL 执行失败（1054）：Unknown column 'age' in 'field list'"),
        QueryResult(error="SQL 执行失败（1054）：Unknown column 'salary' in 'field list'"),
    ])
    llm = FakeLlm(["SELECT salary FROM dim_user", "SELECT phone FROM dim_user"])
    out = SelfRepair(llm, executor, validator=AlwaysOk()).repair(
        "q", SqlCandidate(sql="SELECT age FROM dim_user"))

    assert not out.ok
    assert out.attempts == 1
    assert len(llm.calls) == 1


def test_stops_when_model_repeats_sql():
    '''模型原样返回上一版 SQL 时不再执行第二遍，省一次数据库往返。'''

    executor = FakeExecutor([QueryResult(error="boom")])
    llm = FakeLlm(["SELECT 1"])
    out = SelfRepair(llm, executor, validator=AlwaysOk()).repair(
        "q", SqlCandidate(sql="SELECT 1"))

    assert not out.ok
    assert out.attempts == 1
    assert executor.sqls == ["SELECT 1"]


def test_guard_value_error_turns_into_result():
    '''执行器抛 ValueError 时要转成失败结果参与重试，不能一路冒到路由层变 500。'''

    executor = FakeExecutor([ValueError("只允许 SELECT / WITH 查询"), OK_ROWS])
    llm = FakeLlm(["SELECT 1"])
    out = SelfRepair(llm, executor, validator=AlwaysOk()).repair(
        "q", SqlCandidate(sql="DELETE FROM t"))

    assert out.ok
    assert out.attempts == 1


def test_usage_accumulates_across_rounds():
    '''首轮自带的 token 加上后两轮的，一起交给上层记成本。'''

    executor = FakeExecutor([
        QueryResult(error="SQL 执行失败（1146）：Table 'a' doesn't exist"),
        QueryResult(error="SQL 执行失败（1054）：Unknown column 'b' in 'field list'"),
        OK_ROWS,
    ])
    llm = FakeLlm(["SELECT 2", "SELECT 3"], usage={"prompt_tokens": 50, "completion_tokens": 5})
    out = SelfRepair(llm, executor, validator=AlwaysOk()).repair(
        "q", SqlCandidate(sql="SELECT 1", usage={"prompt_tokens": 10, "completion_tokens": 1}))

    assert out.ok
    assert out.attempts == 2
    assert out.usage == {"prompt_tokens": 110, "completion_tokens": 11}


def test_fingerprint_ignores_concrete_values():
    '''指纹要抹掉字段名和数字：同一类错才判得成同一个，不同码才分得开。'''

    a = _fingerprint("SQL 执行失败（1054）：Unknown column 'age' in 'field list'")
    b = _fingerprint("SQL 执行失败（1055）：Unknown column '  salary ' in 'field list'")
    c = _fingerprint("SQL 执行失败（1146）：Table 'x' doesn't exist")

    assert a == b
    assert a != c


def test_prompt_carries_sql_error_and_schema():
    '''修复模板必须带上上一版 SQL、报错原文、表结构和原问题，缺一个模型就改不准。'''

    executor = FakeExecutor([
        QueryResult(error="SQL 执行失败（1054）：Unknown column 'age' in 'field list'"),
        OK_ROWS,
    ])
    llm = FakeLlm(["SELECT city FROM dim_user"])
    SelfRepair(llm, executor, validator=AlwaysOk()).repair(
        "各城市用户数", SqlCandidate(sql="SELECT age FROM dim_user"),
        schema="dim_user(user_key, city)")

    system = llm.calls[0][0]["content"]
    user = llm.calls[0][1]["content"]

    assert "SELECT age FROM dim_user" in system
    assert "Unknown column 'age'" in system
    assert "dim_user(user_key, city)" in system
    assert "${" not in system
    assert user == "各城市用户数"


def test_validator_failure_does_not_break_flow():
    '''校验器自己挂了不能把整条链路带崩，当它没意见继续执行。'''

    def boom(_: str) -> ValidationReport:
        '''模拟校验器内部异常。'''

        raise RuntimeError("校验器挂了")

    executor = FakeExecutor([OK_ROWS])
    out = SelfRepair(FakeLlm([]), executor, validator=boom).repair(
        "q", SqlCandidate(sql="SELECT 1"))

    assert out.ok
