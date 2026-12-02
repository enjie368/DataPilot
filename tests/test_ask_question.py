'''问数用例的单测：全 Fake，不连库不调模型。'''

from app.application.ask_question import AskQuestion, friendly_error
from app.application.clarify import ASK_CONTEXT, ASK_METRIC, ask_for, missing_slots
from app.application.memory import ConversationMemory
from app.domain.models import (QueryResult, QueryTrace, SqlCandidate, STATUS_CLARIFY,
                               STATUS_OK, STATUS_REJECTED)
from app.domain.ports import SqlExecutor



class FakeGenerator:
    '''按预设返回一条候选 SQL 的假生成器。'''

    version = "v2"

    def __init__(self, candidate: SqlCandidate) -> None:
        '''预设这一次要给出的 SQL 与 token 用量。'''

        self.candidate = candidate
        self.questions: list[str] = []
        self.histories: list = []

    def generate(self, question: str,history=None) -> SqlCandidate:
        '''记下问题，原样返回预设候选。'''

        self.questions.append(question)
        self.histories.append(history)
        return self.candidate


class FakeExecutor(SqlExecutor):
    '''按预设返回结果表、或抛 ValueError 的假执行器。'''

    def __init__(self, result: QueryResult | None = None,
                 error: Exception | None = None) -> None:
        '''预设这一次执行是出表、报错还是被拦。'''

        self.result = result or QueryResult()
        self.error = error
        self.sqls: list[str] = []

    def run(self, sql: str, timeout_s: int = 30, max_rows: int = 1000) -> QueryResult:
        '''记下 SQL，按预设返回结果或抛出异常。'''

        self.sqls.append(sql)
        if self.error is not None:
            raise self.error
        return self.result


def test_ok_returns_rows_and_usage():
    '''正常问数要把 SQL、结果表和 token 用量一起带出来。'''

    candidate = SqlCandidate(sql="SELECT 1", usage={"prompt_tokens": 12,
                                                    "completion_tokens": 3})
    result = QueryResult(columns=["订单数"], rows=[[3]], row_count=1, elapsed_ms=5)
    answer = AskQuestion(FakeGenerator(candidate),
                         FakeExecutor(result)).execute("有多少单", dept="all")

    assert answer.status == STATUS_OK
    assert answer.sql == "SELECT 1"
    assert answer.result.row_count == 1
    assert answer.result.rows == [[3]]
    assert answer.metrics.prompt_tokens == 12
    assert answer.metrics.completion_tokens == 3
    assert answer.validation.passed is True


def test_guard_reject_clears_checks():
    '''被 _guard 拦下时标 rejected，且不能留下任何通过项。'''

    answer = AskQuestion(FakeGenerator(SqlCandidate(sql="DELETE FROM t")),
                         FakeExecutor(error=ValueError("只允许 SELECT / WITH 查询"))
                         ).execute("把订单都删了", dept="all")

    assert answer.status == STATUS_REJECTED
    assert answer.validation.passed is False
    assert answer.validation.checks == ()
    assert answer.validation.reason == "只允许 SELECT / WITH 查询"
    assert answer.result.error == ""


def test_db_error_is_masked(caplog):
    '''数据库报错只回错误码，库名表名只留在服务端日志里。'''

    raw = "SQL 执行失败（1146）：Table 'datapilot_dw.zzz' doesn't exist"
    answer = AskQuestion(FakeGenerator(SqlCandidate(sql="SELECT 1")),
                         FakeExecutor(QueryResult(error=raw, elapsed_ms=8))
                         ).execute("有多少单", dept="all")

    assert answer.status == STATUS_REJECTED
    assert answer.validation.reason == "查询执行失败（1146）"
    assert answer.result.error == "查询执行失败（1146）"
    assert answer.result.elapsed_ms == 8
    assert "datapilot_dw" not in answer.validation.reason
    assert "datapilot_dw" not in answer.result.error
    assert "datapilot_dw.zzz" in caplog.text


def test_friendly_error_keeps_timeout_text():
    '''不认识的前缀原样放行，超时提示不能被改写成错误码。'''

    assert friendly_error("查询超过 30s，已被中断") == "查询超过 30s，已被中断"
    assert friendly_error("SQL 执行失败") == "SQL 执行失败"
    assert friendly_error("SQL 执行失败（1146") == "查询执行失败"


class FakeRepo:
    '''只收集埋点行，不落库。'''

    def __init__(self) -> None:
        '''从空列表开始。'''

        self.traces: list[QueryTrace] = []

    def record(self, trace: QueryTrace) -> None:
        '''收下这一行。'''

        self.traces.append(trace)


def test_blank_question_asks_for_metric():
    '''什么都没说就必然缺指标。'''

    assert missing_slots("") == ("metric",)


def test_vague_question_asks_for_metric():
    '''看不出要算什么指标的句子必须反问。'''

    assert missing_slots("帮我看看数据") == ("metric",)
    assert missing_slots("最近怎么样") == ("metric",)


def test_clear_question_passes():
    '''说清指标的一律放行，不能因为缺时间就反问。'''

    for question in ("各渠道成交额", "买家数最多的五个省", "2026年10月订单数", "退款率是多少"):
        assert missing_slots(question) == ()


def test_count_phrase_counts_as_metric():
    '''"有多少单"是明确的口语化指标，不能当成没说。'''

    assert missing_slots("有多少单") == ()


def test_follow_up_without_history_asks_context():
    '''第一句就说"再拆一下"，没有可承接的东西，必须问清。'''

    assert missing_slots("再按品类拆一下") == ("context",)


def test_follow_up_with_history_passes():
    '''有历史时"再拆一下"交给记忆做增量改写，不要反问。'''

    assert missing_slots("再按品类拆一下", has_history=True) == ()


def test_ask_for_picks_context_first():
    '''两种槽位都缺时先问上下文，否则补了指标还是不知道在说什么。'''

    assert ask_for(("context", "metric"))["question"] == ASK_CONTEXT
    assert ask_for(("metric",))["question"] == ASK_METRIC
    assert ask_for(("metric",))["slots"] == ["metric"]


def test_vague_question_returns_need_clarify():
    '''模糊问题要以 need_clarify 收口，不是硬编一条 SQL。'''

    generator = FakeGenerator(SqlCandidate(sql="SELECT 1"))
    answer = AskQuestion(generator, FakeExecutor()).execute("帮我看看数据", dept="all")

    assert answer.status == STATUS_CLARIFY
    assert answer.sql == ""
    assert answer.clarify["question"] == ASK_METRIC
    assert generator.questions == []


def test_clear_question_still_answers():
    '''明确问题不能被反问挡住，照常出 SQL。'''

    generator = FakeGenerator(SqlCandidate(sql="SELECT 1"))
    answer = AskQuestion(generator, FakeExecutor()).execute("各渠道成交额", dept="all")

    assert answer.status == STATUS_OK
    assert generator.questions == ["各渠道成交额"]


def test_clarify_is_not_remembered():
    '''反问没跑 SQL，记进会话会让下一轮以为查过。'''

    memory = ConversationMemory()
    AskQuestion(FakeGenerator(SqlCandidate(sql="SELECT 1")), FakeExecutor(),
                memory=memory).execute("帮我看看数据", "s1", dept="all")

    assert memory.size("s1") == 0


def test_follow_up_with_memory_is_answered():
    '''第二轮再说"再按品类拆"，有历史就该直接查。'''

    generator = FakeGenerator(SqlCandidate(sql="SELECT 1"))
    memory = ConversationMemory()
    memory.remember("s1", "各渠道成交额", "SELECT 1")
    answer = AskQuestion(generator, FakeExecutor(),
                         memory=memory).execute("再按品类拆一下", "s1", dept="all")

    assert answer.status == STATUS_OK
    assert generator.questions == ["再按品类拆一下"]


def test_clarify_writes_trace_intent():
    '''反问也要落埋点，靠 intent 把它和正式查询分开统计。'''

    repo = FakeRepo()
    AskQuestion(FakeGenerator(SqlCandidate(sql="SELECT 1")), FakeExecutor(),
                repo).execute("帮我看看数据", dept="all")

    assert repo.traces[0].intent == "clarify"
    assert repo.traces[0].sql == ""


def test_clarify_does_not_reach_executor():
    '''反问时执行器一次都不能被调到，否则等于白跑一条 SQL。'''

    executor = FakeExecutor()
    AskQuestion(FakeGenerator(SqlCandidate(sql="SELECT 1")),
                executor).execute("最近怎么样", dept="all")

    assert executor.sqls == []


def _cost_answer(usage: dict, result: QueryResult | None = None, **kwargs):
    '''按给定 token 用量跑一次，用来单独验成本折算。'''

    candidate = SqlCandidate(sql="SELECT 1", usage=usage)
    return AskQuestion(FakeGenerator(candidate), FakeExecutor(result or QueryResult()),
                       **kwargs).execute("各渠道成交额", dept="all")


def test_cost_follows_price_table():
    '''输入 1903 / 输出 58 按 2 元与 8 元每百万折算。'''

    answer = _cost_answer({"prompt_tokens": 1903, "completion_tokens": 58})
    assert answer.metrics.cost_cny == 0.00427


def test_cost_zero_when_no_usage():
    '''模型没给 usage 时成本为 0，不能凭空算出一个数。'''

    assert _cost_answer({}).metrics.cost_cny == 0.0


def test_cost_rounded_to_six():
    '''落库是 DECIMAL(10,6)，先在代码里舍到六位。'''

    answer = _cost_answer({"prompt_tokens": 1, "completion_tokens": 1},
                          price_in=1.0, price_out=1.0)
    assert answer.metrics.cost_cny == 0.000002


def test_cost_on_rejected_also_counted():
    '''执行失败也花了 token，成本照样要记。'''

    failed = QueryResult(error="SQL 执行失败（1064）：语法错")
    answer = _cost_answer({"prompt_tokens": 1000, "completion_tokens": 100}, failed)
    assert answer.status == STATUS_REJECTED
    assert answer.metrics.cost_cny == 0.0028


def test_price_overridable():
    '''价目表可按构造参数覆盖，换模型不用改代码。'''

    answer = _cost_answer({"prompt_tokens": 500, "completion_tokens": 500},
                          price_in=1.0, price_out=1.0)
    assert answer.metrics.cost_cny == 0.001


def test_user_id_recorded():
    '''身份里的工号要落进埋点，反馈才能校验归属。'''

    repo = FakeRepo()
    candidate = SqlCandidate(sql="SELECT 1")
    AskQuestion(FakeGenerator(candidate), FakeExecutor(), repo).execute(
        "各渠道成交额", dept="all", user_id="1001")
    assert repo.traces[0].user_id == "1001"


def test_user_id_default_empty():
    '''CLI 与离线评测不传工号时是空串，落库为 NULL。'''

    repo = FakeRepo()
    candidate = SqlCandidate(sql="SELECT 1")
    AskQuestion(FakeGenerator(candidate), FakeExecutor(), repo).execute(
        "各渠道成交额", dept="all")
    assert repo.traces[0].user_id == ""
