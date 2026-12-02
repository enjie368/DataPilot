'''澄清规则的契约测试：什么时候反问、反问文案、反问不进记忆。'''

from __future__ import annotations

from app.application.ask_question import AskQuestion
from app.application.clarify import ASK_CONTEXT, ASK_METRIC, ask_for, missing_slots
from app.application.memory import ConversationMemory
from app.domain.models import QueryResult, STATUS_CLARIFY, STATUS_OK, SqlCandidate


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


class CountingGenerator:
    '''记下被叫了几次，用来证明反问时根本没去生成 SQL。'''

    def __init__(self) -> None:
        '''从 0 开始计数。'''

        self.calls = 0

    def generate(self, question: str, history=None) -> SqlCandidate:
        '''计数并返回一条假 SQL。'''

        self.calls += 1
        return SqlCandidate(sql="SELECT 1")

    @property
    def version(self) -> str:
        '''假版本号，埋点分组用。'''

        return "v2"


class OkExecutor:
    '''直接返回一行结果。'''

    def run(self, sql: str, timeout_s: int = 30, max_rows: int = 1000) -> QueryResult:
        '''不看 SQL，返回固定一行。'''

        return QueryResult(columns=["x"], rows=[[1]], row_count=1)


def test_vague_question_returns_need_clarify():
    '''模糊问题要以 need_clarify 收口，不是硬编一条 SQL。'''

    generator = CountingGenerator()
    answer = AskQuestion(generator, OkExecutor()).execute("帮我看看数据", dept="all")

    assert answer.status == STATUS_CLARIFY
    assert answer.sql == ""
    assert answer.clarify["question"] == ASK_METRIC
    assert generator.calls == 0


def test_clear_question_still_answers():
    '''明确问题不能被反问挡住，照常出 SQL。'''

    generator = CountingGenerator()
    answer = AskQuestion(generator, OkExecutor()).execute("各渠道成交额", dept="all")

    assert answer.status == STATUS_OK
    assert generator.calls == 1


def test_clarify_is_not_remembered():
    '''反问没跑 SQL，记进会话会让下一轮以为查过。'''

    memory = ConversationMemory()
    AskQuestion(CountingGenerator(), OkExecutor(),
                memory=memory).execute("帮我看看数据", "s1", dept="all")

    assert memory.size("s1") == 0


def test_follow_up_with_memory_is_answered():
    '''第二轮再说"再按品类拆"，有历史就该直接查。'''

    generator = CountingGenerator()
    memory = ConversationMemory()
    memory.remember("s1", "各渠道成交额", "SELECT 1")
    answer = AskQuestion(generator, OkExecutor(),
                         memory=memory).execute("再按品类拆一下", "s1", dept="all")

    assert answer.status == STATUS_OK
    assert generator.calls == 1
