'''react_agent 的循环契约测试：钉住步数、观察回填、重复刹车、图表形状与收尾。'''

from __future__ import annotations

import json

import pytest

from app.application.react_agent import (FINAL_TURN_HINT, MAX_ROWS, ReactAgent,
                                         ToolBox, _clamp_int, _format_table, _truncate,
                                         strip_tool_calls)
from app.domain.models import LlmResponse, QueryResult, RetrievedChunk

SQL = ("SELECT channel, SUM(gmv) AS gmv FROM dwd_order_item "
       "WHERE order_status = 'paid' GROUP BY channel")
FIXED_SQL = ("SELECT f.channel, SUM(f.gmv) AS gmv FROM dwd_order_item f "
             "WHERE f.order_status = 'paid' GROUP BY f.channel")


class FakeRetriever:
    '''返回固定几段结构说明，顺便记下被问过什么。'''

    def __init__(self, chunks: int = 2) -> None:
        '''chunks 控制命中段数，0 用来测空检索。'''

        self.calls: list[tuple[str, str | None, int]] = []
        self._chunks = chunks

    def search(self, query: str, kb: str | None = None, top_k: int = 5,
               where: dict | None = None) -> list[RetrievedChunk]:
        '''记下参数并返回带分数的假段落。'''

        self.calls.append((query, kb, top_k))
        return [RetrievedChunk(text=f"dwd_order_item 的 gmv 说明 {i}", score=0.9 - i * 0.1,
                              metadata={"kb": kb or "schema"})
                for i in range(self._chunks)]


class FakeExecutor:
    '''可配置前几次失败的假执行器，用来触发自修复。'''

    def __init__(self, fail_times: int = 0) -> None:
        '''fail_times 表示开头几次调用返回报错。'''

        self.calls: list[str] = []
        self._fail = fail_times

    def run(self, sql: str, timeout_s: int = 30, max_rows: int = 1000) -> QueryResult:
        '''前 fail_times 次返回错误，之后返回三行渠道数据。'''

        self.calls.append(sql)
        if len(self.calls) <= self._fail:
            return QueryResult(error="SQL 执行失败（1054）Unknown column 'f.yyyy_mm'")
        return QueryResult(columns=["channel", "gmv"],
                           rows=[["抖音", 120.5], ["天猫", 300.25], ["京东", 88.0]],
                           row_count=3, elapsed_ms=12)


class ScriptedLlm:
    '''按脚本依次返回响应，脚本用完就返回一段兜底文本。'''

    def __init__(self, script: list[LlmResponse],
                 on_no_tools: LlmResponse | None = None) -> None:
        '''on_no_tools 是"不带 tools 的调用"的固定回复，用来模拟自修复。'''

        self._script = list(script)
        self._on_no_tools = on_no_tools
        self.calls: list[dict] = []

    def chat(self, messages: list[dict], tools: list[dict] | None = None,
             temperature: float = 0.0, max_tokens: int = 1024) -> LlmResponse:
        '''记录调用形态，按脚本返回。'''

        self.calls.append({"tools": bool(tools), "messages": list(messages)})
        if tools is None and self._on_no_tools is not None:
            return self._on_no_tools
        if self._script:
            return self._script.pop(0)
        return LlmResponse(content="兜底文本", usage={"prompt_tokens": 1, "completion_tokens": 1})


def call(name: str, arguments: dict, call_id: str = "c1") -> dict:
    '''拼一条 tool_call，参数按协议序列化成字符串。'''

    return {"id": call_id, "type": "function",
            "function": {"name": name, "arguments": json.dumps(arguments, ensure_ascii=False)}}


def usage(prompt: int = 100, completion: int = 20) -> dict:
    '''拼一份 token 用量。'''

    return {"prompt_tokens": prompt, "completion_tokens": completion}


def build(script: list[LlmResponse], retriever: FakeRetriever | None = None,
          executor: FakeExecutor | None = None, max_steps: int = 6,
          on_no_tools: LlmResponse | None = None) -> tuple[ReactAgent, ScriptedLlm, FakeRetriever]:
    '''按默认依赖装一台 Agent，返回 Agent、模型和检索器方便断言。'''

    llm = ScriptedLlm(script, on_no_tools=on_no_tools)
    retriever = retriever or FakeRetriever()
    executor = executor or FakeExecutor()
    return ReactAgent(llm, ToolBox(llm, retriever, executor), max_steps=max_steps), llm, retriever


def test_three_tool_steps_then_answer():
    '''防循环写成只跑一轮：查口径 → 执行 → 出图 → 纯文本收尾必须四轮跑完。'''

    agent, _, _ = build([
        LlmResponse("先查口径", [call("search_schema", {"query": "渠道成交额口径", "kb": "metrics"})], usage()),
        LlmResponse("写 SQL", [call("run_sql", {"sql": SQL}, "c2")], usage()),
        LlmResponse("出图", [call("make_chart", {"chart_type": "bar", "x": "channel", "y": "gmv"}, "c3")], usage()),
        LlmResponse("各渠道成交额如上。", [], usage(80, 30)),
    ])
    result = agent.run("2026年10月各渠道成交额是多少")

    assert [step.tool for step in result.steps] == ["search_schema", "run_sql", "make_chart"]
    assert all(step.ok for step in result.steps)
    assert result.stopped == "final"
    assert result.answer == "各渠道成交额如上。"
    assert result.sql == SQL
    assert result.result.row_count == 3


def test_observation_is_written_back_as_tool_message():
    '''防只把工具结果记在自己变量里、没有回填给模型，模型等于没看到数据。'''

    agent, llm, _ = build([
        LlmResponse("", [call("search_schema", {"query": "口径"})], usage()),
        LlmResponse("好", [], usage()),
    ])
    agent.run("口径是什么")

    second = llm.calls[1]["messages"]
    assert [message["role"] for message in second] == ["system", "user", "assistant", "tool"]
    assert second[2]["tool_calls"][0]["function"]["name"] == "search_schema"
    assert second[3]["tool_call_id"] == "c1"
    assert "命中 2 段" in second[3]["content"]


def test_assistant_tool_call_keeps_protocol_fields_only():
    '''防把 SDK 原始对象整个塞回去，多出的字段会让接口报参数错误。'''

    agent, llm, _ = build([
        LlmResponse("", [{"id": "x1", "type": "function", "index": 0,
                          "function": {"name": "search_schema", "arguments": '{"query": "q"}',
                                       "extra": "noise"}}], usage()),
        LlmResponse("好", [], usage()),
    ])
    agent.run("问")

    echoed = llm.calls[1]["messages"][2]["tool_calls"][0]
    assert set(echoed) == {"id", "type", "function"}
    assert set(echoed["function"]) == {"name", "arguments"}


def test_run_sql_truncates_rows_by_argument():
    '''防模型说的 max_rows 被无视，一次把几万行塞进上下文。'''

    class ManyRows(FakeExecutor):
        '''返回 80 行同样的数据。'''

        def run(self, sql: str, timeout_s: int = 30, max_rows: int = 1000) -> QueryResult:
            '''固定 80 行。'''

            return QueryResult(columns=["channel", "gmv"],
                               rows=[["抖音", 1.0]] * 80, row_count=80, elapsed_ms=5)

    agent, _, _ = build([
        LlmResponse("", [call("run_sql", {"sql": SQL, "max_rows": 10})], usage()),
        LlmResponse("好", [], usage()),
    ], executor=ManyRows())
    result = agent.run("明细")

    observation = result.steps[0].observation
    assert "共 80 行（已截断）" in observation
    assert observation.count("抖音 | 1.0") == 10


def test_run_sql_repairs_broken_sql():
    '''防工具层绕开自修复直接报错：幻觉字段应被改对后仍算成功。'''

    agent, _, _ = build([
        LlmResponse("", [call("run_sql", {"sql": SQL})], usage()),
        LlmResponse("跑通了。", [], usage()),
    ], executor=FakeExecutor(fail_times=1),
        on_no_tools=LlmResponse(content=FIXED_SQL, usage=usage(50, 10)))
    result = agent.run("各渠道成交额")

    assert result.steps[0].ok is True
    assert "已自动改写 1 次" in result.steps[0].observation
    assert result.sql == FIXED_SQL
    assert result.usage == {"prompt_tokens": 250, "completion_tokens": 50}


def test_repair_prompt_carries_retrieved_schema():
    '''防检索到的结构说明白查了，自修复改写时看不到，只能瞎猜字段。'''

    agent, llm, _ = build([
        LlmResponse("", [call("search_schema", {"query": "订单表字段"}, "c1")], usage()),
        LlmResponse("", [call("run_sql", {"sql": SQL}, "c2")], usage()),
        LlmResponse("好了。", [], usage()),
    ], executor=FakeExecutor(fail_times=1),
        on_no_tools=LlmResponse(content=FIXED_SQL, usage=usage(50, 10)))
    agent.run("各渠道成交额")

    repair_call = [item for item in llm.calls if item["tools"] is False][0]
    assert "dwd_order_item 的 gmv 说明 0" in repair_call["messages"][0]["content"]


def test_run_sql_failure_keeps_error_text():
    '''防执行失败被包装成"成功但没有数据"，模型无从修改。'''

    agent, _, _ = build([
        LlmResponse("", [call("run_sql", {"sql": SQL})], usage()),
        LlmResponse("好吧。", [], usage()),
    ], executor=FakeExecutor(fail_times=99),
        on_no_tools=LlmResponse(content=FIXED_SQL, usage=usage()))
    result = agent.run("各渠道成交额")

    assert result.steps[0].ok is False
    assert "执行失败" in result.steps[0].observation
    assert "1054" in result.steps[0].observation
    assert result.sql == FIXED_SQL


def test_make_chart_builds_bar_option():
    '''防图表 option 少 xAxis/yAxis，前端 ECharts 直接白屏。'''

    agent, _, _ = build([
        LlmResponse("", [call("run_sql", {"sql": SQL}, "c1")], usage()),
        LlmResponse("", [call("make_chart", {"chart_type": "bar", "x": "channel",
                                            "y": "gmv", "title": "各渠道 GMV"}, "c2")], usage()),
        LlmResponse("好了。", [], usage()),
    ])
    result = agent.run("画柱状图")

    assert result.chart["title"]["text"] == "各渠道 GMV"
    assert result.chart["xAxis"]["data"] == ["抖音", "天猫", "京东"]
    assert result.chart["series"][0] == {"name": "gmv", "type": "bar",
                                         "data": [120.5, 300.25, 88.0]}


def test_make_chart_pie_uses_name_value_pairs():
    '''防饼图照搬柱状图结构，ECharts 饼图只认 name/value 对象数组。'''

    agent, _, _ = build([
        LlmResponse("", [call("run_sql", {"sql": SQL}, "c1")], usage()),
        LlmResponse("", [call("make_chart", {"chart_type": "pie", "x": "channel", "y": "gmv"}, "c2")], usage()),
        LlmResponse("好了。", [], usage()),
    ])
    result = agent.run("画饼图")

    assert result.chart["series"][0]["data"][0] == {"name": "抖音", "value": 120.5}
    assert "xAxis" not in result.chart


def test_make_chart_unknown_column_lists_choices():
    '''防列名写错时只说"失败"，模型只能瞎试，白烧一轮。'''

    agent, _, _ = build([
        LlmResponse("", [call("run_sql", {"sql": SQL}, "c1")], usage()),
        LlmResponse("", [call("make_chart", {"chart_type": "bar", "x": "channel", "y": "amount"}, "c2")], usage()),
        LlmResponse("好了。", [], usage()),
    ])
    result = agent.run("画图")

    assert result.steps[1].ok is False
    assert "amount" in result.steps[1].observation
    assert "channel, gmv" in result.steps[1].observation
    assert result.chart is None


def test_make_chart_requires_a_previous_result():
    '''防没查数据就画图，拿到一张空图还当成成功。'''

    agent, _, _ = build([
        LlmResponse("", [call("make_chart", {"chart_type": "bar", "x": "a", "y": "b"})], usage()),
        LlmResponse("先不画了。", [], usage()),
    ])
    result = agent.run("直接画")

    assert result.steps[0].ok is False
    assert "还没有成功执行过" in result.steps[0].observation


def test_attribution_without_impl_is_refused():
    '''防归因工具没接就静默返回空串，模型以为拿到了归因结论。'''

    agent, _, _ = build([
        LlmResponse("", [call("analyze_attribution", {"metric": "gmv", "period": "2026-10"})], usage()),
        LlmResponse("那我拆维度。", [], usage()),
    ])
    result = agent.run("为什么跌")

    assert result.steps[0].ok is False
    assert "还没接入" in result.steps[0].observation


def test_unknown_tool_is_refused_with_choices():
    '''防模型编一个不存在的工具名，循环里找不到分支直接抛异常。'''

    agent, _, _ = build([
        LlmResponse("", [call("drop_table", {})], usage()),
        LlmResponse("不删了。", [], usage()),
    ])
    result = agent.run("删表")

    assert result.steps[0].ok is False
    assert "未知工具" in result.steps[0].observation
    assert "run_sql" in result.steps[0].observation


def test_bad_json_arguments_is_refused():
    '''防 arguments 不是合法 JSON 时抛到循环外，整次问答崩掉。'''

    agent, _, _ = build([
        LlmResponse("", [{"id": "c1", "type": "function",
                          "function": {"name": "run_sql", "arguments": "{sql: SELECT 1}"}}], usage()),
        LlmResponse("算了。", [], usage()),
    ])
    result = agent.run("随便")

    assert result.steps[0].ok is False
    assert "参数不合法" in result.steps[0].observation


def test_non_object_arguments_is_refused():
    '''防模型给一个数组当参数，工具里 .get 直接 AttributeError。'''

    agent, _, _ = build([
        LlmResponse("", [{"id": "c1", "type": "function",
                          "function": {"name": "run_sql", "arguments": "[1, 2]"}}], usage()),
        LlmResponse("算了。", [], usage()),
    ])
    result = agent.run("随便")

    assert result.steps[0].ok is False
    assert "必须是 JSON 对象" in result.steps[0].observation


def test_identical_call_is_stopped_after_two_tries():
    '''防模型在原地重复同一次调用烧光步数，第三次只回提醒不真跑。'''

    same = call("search_schema", {"query": "口径", "kb": "metrics"})
    agent, _, retriever = build([
        LlmResponse("", [same], usage()),
        LlmResponse("", [call("search_schema", {"query": "口径", "kb": "metrics"}, "c2")], usage()),
        LlmResponse("", [call("search_schema", {"query": "口径", "kb": "metrics"}, "c3")], usage()),
        LlmResponse("直接答。", [], usage()),
    ])
    result = agent.run("口径是什么")

    assert result.steps[2].ok is False
    assert "不会带来新结果" in result.steps[2].observation
    assert len(retriever.calls) == 2


def test_max_steps_forces_answer_without_tools():
    '''防步数用尽直接抛异常或返回空答案，必须摘掉工具再要一次结论。'''

    script = [LlmResponse("", [call("search_schema", {"query": f"q{i}"}, f"c{i}")], usage())
              for i in range(3)]
    agent, llm, _ = build(script, max_steps=3)
    result = agent.run("查不完的问题")

    assert len(result.steps) == 3
    assert result.stopped == "max_steps"
    assert result.answer == "兜底文本"
    assert llm.calls[-1]["tools"] is False


def test_answer_without_any_tool_call():
    '''防简单问题被强行走一遍工具，白烧 token 又变慢。'''

    agent, _, _ = build([LlmResponse("我是 DataPilot。", [], usage())])
    result = agent.run("你是谁")

    assert result.steps == ()
    assert result.stopped == "final"
    assert result.sql == ""
    assert result.result.ok is True


def test_empty_retrieval_is_reported_to_model():
    '''防检索为空时返回空观察，模型以为查到了东西接着编表名。'''

    agent, _, _ = build([
        LlmResponse("", [call("search_schema", {"query": "不存在的词", "kb": "docs"})], usage()),
        LlmResponse("查不到。", [], usage()),
    ], retriever=FakeRetriever(chunks=0))
    result = agent.run("问")

    assert result.steps[0].ok is False
    assert "没有检索到内容" in result.steps[0].observation
    assert "docs" in result.steps[0].observation


def test_clamp_int_bounds_and_default():
    '''防模型给"很多"或 9999 这类值，把行数上限撑破。'''

    assert _clamp_int("50", MAX_ROWS, 1, 1000) == 50
    assert _clamp_int(9999, MAX_ROWS, 1, 1000) == 1000
    assert _clamp_int(0, MAX_ROWS, 1, 1000) == 1
    assert _clamp_int("很多", MAX_ROWS, 1, 1000) == MAX_ROWS
    assert _clamp_int(None, MAX_ROWS, 1, 1000) == MAX_ROWS


def test_format_table_caps_rows_and_chars():
    '''防超宽结果把观察文本撑爆上下文，标题行必须保留。'''

    result = QueryResult(columns=["a", "b"], rows=[["x" * 50, "y"] for _ in range(60)],
                         row_count=60, truncated=True)
    text = _format_table(result)

    assert text.startswith("共 60 行（已截断）")
    assert text.count("\n") <= 52


def test_truncate_keeps_row_count_and_marks_flag():
    '''防按 max_rows 裁剪时把真实总行数改掉，模型误判数据规模。'''

    result = QueryResult(columns=["a"], rows=[[1], [2], [3]], row_count=3)
    cut = _truncate(result, 2)

    assert cut.rows == [[1], [2]]
    assert cut.row_count == 3
    assert cut.truncated is True
    assert result.rows == [[1], [2], [3]]
    assert _truncate(result, 5) is result


DIRTY = '''已查到部分数据。

<｜｜DSML｜｜ calls>
<｜｜DSML｜｜ invoke name="run_sql">
<｜｜DSML｜｜ parameter name="sql" string="true">SELECT 1</｜｜DSML｜｜ parameter>
</｜｜DSML｜｜ invoke>
</｜｜DSML｜｜ calls>'''

BROKEN = '''结论在这。
<｜｜DSML｜｜tool_calls>
<｜｜DSML｜｜invoke name="run_sql">
<｜｜DSML｜｜parameter name="sql">SELECT 2</｜｜DSML｜｜parameter>
<｜｜DSML｜｜invoke>
<｜｜DSML｜｜tool_calls>'''


def test_final_turn_appends_hint():
    '''步数耗尽那次必须带软提示，否则模型会继续吐调用标签。'''

    agent, llm, _ = build([LlmResponse("查", [call("search_schema", {"query": "口径"})])],
                          max_steps=1, on_no_tools=LlmResponse("还没拿到数据。", []))
    result = agent.run("各渠道成交额")

    assert result.stopped == "max_steps"
    assert llm.calls[-1]["tools"] is False
    assert llm.calls[-1]["messages"][-1] == {"role": "user", "content": FINAL_TURN_HINT}


def test_no_hint_when_finishes_early():
    '''一轮就答完不该多发提示，白烧 token。'''

    agent, llm, _ = build([LlmResponse("抖音最高。", [])])
    agent.run("各渠道成交额")

    assert all(m.get("content") != FINAL_TURN_HINT for m in llm.calls[-1]["messages"])


def test_strip_removes_dsml_block():
    '''整块删掉，连标签里夹的 SQL 一起删，不能只删标签留下正文。'''

    assert strip_tool_calls(DIRTY) == "已查到部分数据。"


def test_strip_keeps_plain_text():
    '''没标签的正文一个字符都不动。'''

    assert strip_tool_calls("抖音 128400，天猫 96200。") == "抖音 128400，天猫 96200。"


def test_strip_handles_broken_closing_tag():
    '''缺斜杠的坏闭合标签也要认，模型常把 </invoke> 写成 <invoke>。'''

    assert strip_tool_calls(BROKEN) == "结论在这。"


def test_answer_never_leaks_tags():
    '''收尾吐脏文本，answer 里也不许出现标签。'''

    agent, _, _ = build([LlmResponse("", [call("search_schema", {"query": "口径"})])],
                        max_steps=1, on_no_tools=LlmResponse(DIRTY, []))
    assert agent.run("各渠道成交额").answer == "已查到部分数据。"
