'''ConversationMemory 的契约与接线测试：窗口裁剪、空 SQL 不记、会话隔离、history 怎么进 prompt。'''

from __future__ import annotations

from app.application.ask_question import AskQuestion
from app.application.generate_sql import GenerateSql
from app.application.memory import (DEFAULT_SESSION, MEMORY_HINT, ConversationMemory,
                                    Turn)
from app.domain.models import LlmResponse, QueryResult, RetrievedChunk, SqlCandidate

SQL1 = "SELECT channel, SUM(gmv) FROM dwd_order_item GROUP BY channel"
SQL2 = "SELECT channel, category, SUM(gmv) FROM dwd_order_item GROUP BY channel, category"
SQL3 = "SELECT yyyy_mm, SUM(gmv) FROM dwd_order_item GROUP BY yyyy_mm"


def test_empty_session_reads_nothing():
    '''从没聊过的会话不该凭空造出记忆。'''

    memory = ConversationMemory()

    assert memory.history("s1") == ()
    assert memory.messages("s1") == []
    assert memory.last_sql("s1") == ""
    assert memory.size("s1") == 0


def test_remember_then_read_back():
    '''记一轮就能原样取回，问题与 SQL 不能串位。'''

    memory = ConversationMemory()
    memory.remember("s1", "各渠道成交额", SQL1)

    assert memory.history("s1") == (Turn(question="各渠道成交额", sql=SQL1),)
    assert memory.last_sql("s1") == SQL1


def test_window_drops_oldest():
    '''窗口满了要丢最老那轮，留最近的，否则 prompt 会无限变长。'''

    memory = ConversationMemory(max_turns=2)
    memory.remember("s1", "各渠道成交额", SQL1)
    memory.remember("s1", "按品类拆", SQL2)
    memory.remember("s1", "按月看", SQL3)

    questions = [turn.question for turn in memory.history("s1")]
    assert questions == ["按品类拆", "按月看"]
    assert memory.size("s1") == 2


def test_failed_turn_not_remembered():
    '''没跑出 SQL 的那轮不记，免得下一轮照着空串或错 SQL 改。'''

    memory = ConversationMemory()
    memory.remember("s1", "各渠道成交额", "")

    assert memory.size("s1") == 0
    assert memory.last_sql("s1") == ""


def test_messages_are_paired_in_order():
    '''历史要摊成 user/assistant 交替，顺序错了模型会以为 SQL 是自己上一句话。'''

    memory = ConversationMemory()
    memory.remember("s1", "各渠道成交额", SQL1)
    memory.remember("s1", "按品类拆", SQL2)

    assert memory.messages("s1") == [
        {"role": "user", "content": "各渠道成交额"},
        {"role": "assistant", "content": SQL1},
        {"role": "user", "content": "按品类拆"},
        {"role": "assistant", "content": SQL2},
    ]


def test_sessions_are_isolated():
    '''两个会话各记各的，绝不能串味。'''

    memory = ConversationMemory()
    memory.remember("s1", "各渠道成交额", SQL1)
    memory.remember("s2", "按月看", SQL3)

    assert memory.last_sql("s1") == SQL1
    assert memory.last_sql("s2") == SQL3
    assert memory.size("s1") == 1
    assert memory.size("s2") == 1


def test_forget_clears_one_session_only():
    '''清空只影响指定会话，别的会话还在。'''

    memory = ConversationMemory()
    memory.remember("s1", "各渠道成交额", SQL1)
    memory.remember("s2", "按月看", SQL3)
    memory.forget("s1")

    assert memory.history("s1") == ()
    assert memory.size("s2") == 1


def test_blank_session_falls_into_default():
    '''空会话名和显式 default 是同一个桶，不能各存一份。'''

    memory = ConversationMemory()
    memory.remember("", "各渠道成交额", SQL1)

    assert memory.last_sql(DEFAULT_SESSION) == SQL1
    assert memory.size(DEFAULT_SESSION) == 1


def test_max_turns_zero_falls_back_to_one():
    '''窗口给 0 会让 deque 把刚存的一轮立刻挤掉，必须兜到 1。'''

    memory = ConversationMemory(max_turns=0)
    memory.remember("s1", "各渠道成交额", SQL1)

    assert memory.size("s1") == 1


def test_hint_mentions_incremental_edit():
    '''提示语必须说清"在上一轮 SQL 上改"，否则带了历史模型也照样从头写。'''

    assert "上一轮 SQL" in MEMORY_HINT
    assert MEMORY_HINT.startswith("\n")


HISTORY = [
    {"role": "user", "content": "各渠道成交额"},
    {"role": "assistant", "content": SQL1},
]


class FakeLlm:
    '''记下入参、按预设内容回复的假模型。'''

    def __init__(self, content: str = SQL1) -> None:
        '''预设这一轮吐什么。'''

        self.content = content
        self.calls: list[list[dict]] = []

    def chat(self, messages: list[dict], tools=None, temperature: float = 0.0,
             max_tokens: int = 1024) -> LlmResponse:
        '''存下 messages 并返回预设内容。'''

        self.calls.append(list(messages))
        return LlmResponse(content=self.content)


class FakeRetriever:
    '''永远召回一段，够 GenerateSql 不报 SchemaNotReady。'''

    def search(self, query: str, kb: str | None = None, top_k: int = 5,
               where: dict | None = None) -> list[RetrievedChunk]:
        '''返回一段假结构说明。'''

        return [RetrievedChunk(text="dwd_order_item 说明", score=0.9, metadata={})]


class FakeGenerator:
    '''假生成器，记下每次收到的 question 与 history。'''

    def __init__(self, sql: str = SQL1) -> None:
        '''预设要返回的 SQL。'''

        self.sql = sql
        self.calls: list[dict] = []

    def generate(self, question: str, history=None) -> SqlCandidate:
        '''记下 question 与 history，原样返回预设 SQL。'''

        self.calls.append({"question": question, "history": history})
        return SqlCandidate(sql=self.sql)

    @property
    def version(self) -> str:
        '''假版本号，埋点分组用。'''

        return "v2"


class FakeExecutor:
    '''按预设返回成功或失败的假执行器。'''

    def __init__(self, ok: bool = True) -> None:
        '''ok=False 时返回带 error 的结果。'''

        self.ok = ok
        self.sqls: list[str] = []

    def run(self, sql: str, timeout_s: int = 30, max_rows: int = 1000) -> QueryResult:
        '''记下 SQL 并返回预设结果。'''

        self.sqls.append(sql)
        if not self.ok:
            return QueryResult(error="SQL 执行失败（1054）")
        return QueryResult(columns=["channel", "gmv"], rows=[["抖音", 1]], row_count=1)


def test_no_history_keeps_two_messages():
    '''没有历史时消息只能是 system + user，评测链路一个字都不能变。'''

    llm = FakeLlm()
    GenerateSql(llm, FakeRetriever(), version="v2").generate("各渠道成交额")

    messages = llm.calls[0]
    assert len(messages) == 2
    assert messages[0]["role"] == "system"
    assert MEMORY_HINT not in messages[0]["content"]
    assert messages[-1] == {"role": "user", "content": "各渠道成交额"}


def test_history_goes_between_system_and_question():
    '''有历史时顺序必须是 system → 历史 → 本次提问，提示追加在 system 末尾。'''

    llm = FakeLlm()
    GenerateSql(llm, FakeRetriever(), version="v2").generate("再按品类拆", history=HISTORY)

    messages = llm.calls[0]
    assert len(messages) == 4
    assert messages[0]["role"] == "system"
    assert messages[0]["content"].endswith(MEMORY_HINT)
    assert messages[1:3] == HISTORY
    assert messages[3] == {"role": "user", "content": "再按品类拆"}


def test_success_is_remembered():
    '''跑通的一轮要记进会话，不然下一轮还是没上下文。'''

    memory = ConversationMemory()
    AskQuestion(FakeGenerator(), FakeExecutor(),
                memory=memory).execute("各渠道成交额", "s1", dept="all")

    assert memory.size("s1") == 1
    assert memory.last_sql("s1") == SQL1


def test_second_turn_receives_history():
    '''第二轮必须把第一轮的消息交给生成器，这是追问能改写的前提。'''

    memory = ConversationMemory()
    generator = FakeGenerator()
    use_case = AskQuestion(generator, FakeExecutor(), memory=memory)

    use_case.execute("各渠道成交额", "s1", dept="all")
    use_case.execute("再按品类拆", "s1", dept="all")

    assert generator.calls[0]["history"] == []
    assert generator.calls[1]["history"] == HISTORY


def test_rejected_turn_is_not_remembered():
    '''执行失败的 SQL 也是非空的，绝不能记进去。'''

    memory = ConversationMemory()
    use_case = AskQuestion(FakeGenerator(), FakeExecutor(ok=False), memory=memory)

    use_case.execute("各渠道成交额", "s1", dept="all")

    assert memory.size("s1") == 0


def test_sessions_do_not_leak_history():
    '''不同会话的追问不能串。'''

    memory = ConversationMemory()
    generator = FakeGenerator()
    use_case = AskQuestion(generator, FakeExecutor(), memory=memory)

    use_case.execute("各渠道成交额", "s1", dept="all")
    use_case.execute("按月看成交额", "s2", dept="all")

    assert generator.calls[1]["history"] == []


def test_no_memory_still_works():
    '''不注入 memory 时用例照常跑，离线评测用的就是这条路径。'''

    generator = FakeGenerator()
    answer = AskQuestion(generator, FakeExecutor()).execute("各渠道成交额", dept="all")

    assert answer.status == "ok"
    assert generator.calls[0]["history"] == []
