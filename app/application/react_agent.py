'''手写 ReAct 循环：模型选工具 → 执行 → 把观察结果回填 → 再问一轮，直到它不再调工具。'''

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Any, Callable

from app.application.self_repair import SelfRepair
from app.application.sql_validator import validate as validate_sql
from app.application.tools import TOOLS, TOOLS_BY_NAME,ToolArgumentError, parse_arguments
from app.domain.models import QueryResult, SqlCandidate, ValidationReport
from app.domain.ports import LlmClient, Retriever, SqlExecutor

logger = logging.getLogger(__name__)

MAX_STEPS = 6
MAX_TOKENS = 1024
MAX_ROWS = 200
OBS_MAX_ROWS = 50
OBS_MAX_CHARS = 2000
SCHEMA_NOTE_CHARS = 1500
REPEAT_LIMIT = 2

FINAL_TURN_HINT = (
    "工具调用次数已用完，不能再调用任何工具，也不要输出任何调用标签。"
    "请只基于上面已经拿到的查询结果用中文回答：先给关键数字，再说明口径；"
    "如果现有结果不足以回答，就直说还缺什么，不要编造数字。"
)

_BLOCK_RE = re.compile(
    r"<[^<>]*?(?:DSML|tool_?calls?)[^<>]*>.*?<\s*/?\s*[^<>]*?(?:DSML|tool_?calls?)[^<>]*>",
    re.S)
_TAG_RE = re.compile(r"<\s*/?\s*[^<>]*?(?:DSML|calls|invoke|parameter)[^<>]*>", re.S)

AGENT_PROMPT = '''你是 DataPilot 的数据分析助手，通过调用工具回答用户的经营数据问题。

工具用法：
- search_schema：查表结构、指标口径、示例问答、用户上传的制度文档。不确定表名、字段名，
  或不确定某个指标怎么算的时候，必须先查，不要凭印象写。
- run_sql：执行一条只读 SELECT。内部已做五道校验和自动修复，报错是中文的，
  照着提示改一处再调一次即可，不需要自己检查语法。
- make_chart：把上一次 run_sql 的结果画成图，只在用户要图或结果适合对比时调用。
- analyze_attribution：解释某个指标为什么涨跌，用户问"为什么"时才用。

工作规则：
1. 一次只做一个动作，拿到结果再决定下一步。
2. 表名和口径以 search_schema 返回的内容为准，绝不编造表名。
3. 已经拿到能回答问题的数据就停下，不要再调工具。
4. 数字只讲查到的那部分，不许补、不许估算。

最后用中文回答：先给关键数字或结论，再用一句话说明口径（时间范围、统计对象）。
'''

Validator = Callable[[str], ValidationReport]


@dataclass(frozen=True)
class ToolOutcome:
    '''一次工具执行的结果：给模型看的文字，以及这次成没成。'''

    observation: str
    ok: bool = True


@dataclass(frozen=True)
class AgentStep:
    '''循环里的一步，记下模型选的工具、给的参数和看到的返回。'''

    index: int
    tool: str
    arguments: dict[str, Any]
    observation: str
    ok: bool = True


@dataclass(frozen=True)
class AgentResult:
    '''一次 Agent 问答的最终产物：结论、SQL、结果表、图表、走过的步数。'''

    answer: str
    sql: str = ""
    result: QueryResult = field(default_factory=QueryResult)
    chart: dict[str, Any] | None = None
    steps: tuple[AgentStep, ...] = ()
    stopped: str = "final"
    usage: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class _Executed:
    '''内部用：一次调用的执行明细，拼 AgentStep 和 tool 消息都靠它。'''

    call_id: str
    tool: str
    arguments: dict[str, Any]
    observation: str
    ok: bool = True


class ToolBox:
    '''四个工具的执行端：真正去检索、校验、执行、拼图表。'''

    def __init__(self, llm: LlmClient, retriever: Retriever, executor: SqlExecutor,
                 validator: Validator | None = None,
                 attribution: Callable[[dict[str, Any]], str] | None = None,
                 max_attempts: int = 3) -> None:
        '''注入检索、执行与校验能力；归因不给就明确告诉模型这条路暂时不通。'''

        self._retriever = retriever
        self._executor = executor
        self._validator = validator or validate_sql
        self._attribution = attribution
        self._repair = SelfRepair(llm, executor, validator=self._validator,
                                  max_attempts=max_attempts)
        self._notes: list[str] = []
        self._last_sql = ""
        self._last_result: QueryResult | None = None
        self._last_chart: dict[str, Any] | None = None
        self.usage: dict[str, Any] = {}

    def run(self, name: str, arguments: dict[str, Any], question: str = "") -> ToolOutcome:
        '''按名字分派到具体工具，任何异常都收成观察文本，不许把循环炸掉。'''

        try:
            if name == "search_schema":
                return self._search_schema(arguments)
            if name == "run_sql":
                return self._run_sql(arguments, question)
            if name == "make_chart":
                return self._make_chart(arguments)
            if name == "analyze_attribution":
                return self._analyze_attribution(arguments)
            return ToolOutcome(f"未知工具：{name}，可用：search_schema / run_sql / make_chart / analyze_attribution", False)
        except ToolArgumentError as exc:
            return ToolOutcome(f"参数不合法：{exc}", False)
        except Exception as exc:
            logger.exception("tool failed name=%s", name)
            return ToolOutcome(f"工具内部出错：{type(exc).__name__}: {exc}", False)

    def _search_schema(self, arguments: dict[str, Any]) -> ToolOutcome:
        '''按问题检索知识库，把命中的段落连同相似度一起交给模型。'''

        query = str(arguments.get("query") or "").strip()
        if not query:
            return ToolOutcome("query 不能为空", False)
        kb = str(arguments.get("kb") or "") or None
        top_k = _clamp_int(arguments.get("top_k"), 5, 1, 10)
        chunks = self._retriever.search(query, kb=kb, top_k=top_k)
        if not chunks:
            return ToolOutcome(f"没有检索到内容（kb={kb or '全部'}），换个说法再查一次", False)
        self._notes.append("\n".join(chunk.text for chunk in chunks))
        lines = [f"命中 {len(chunks)} 段（kb={kb or '全部'}）："]
        for order, chunk in enumerate(chunks, 1):
            lines.append(f"【{order}】score={chunk.score:.3f}\n{chunk.text.strip()}")
        return ToolOutcome("\n".join(lines))

    def _run_sql(self, arguments: dict[str, Any], question: str) -> ToolOutcome:
        '''校验 + 执行 + 自动修复，成功后把结果表留给 make_chart 取数。'''

        sql = str(arguments.get("sql") or "").strip()
        if not sql:
            return ToolOutcome("sql 不能为空", False)
        max_rows = _clamp_int(arguments.get("max_rows"), MAX_ROWS, 1, 1000)
        repaired = self._repair.repair(question, SqlCandidate(sql=sql),
                                       schema=self._schema_notes())
        _add_usage(self.usage, repaired.usage)
        self._last_sql = repaired.sql
        if not repaired.ok:
            return ToolOutcome(f"执行失败：{repaired.result.error}\n请按提示改一处再调用一次 run_sql。", False)
        self._last_result = repaired.result
        prefix = f"原 SQL 报错，已自动改写 {repaired.attempts} 次后跑通。\n" if repaired.attempts else ""
        return ToolOutcome(prefix + _format_table(_truncate(repaired.result, max_rows)))

    def _make_chart(self, arguments: dict[str, Any]) -> ToolOutcome:
        '''拿上一次查询结果拼 ECharts option，列名不对就明确说错在哪。'''

        if self._last_result is None or not self._last_result.ok:
            return ToolOutcome("还没有成功执行过 run_sql，先把数据查出来再画图", False)
        result = self._last_result
        chart_type = str(arguments.get("chart_type") or "bar")
        x_name = str(arguments.get("x") or "")
        y_name = str(arguments.get("y") or "")
        for column in (x_name, y_name):
            if column not in result.columns:
                return ToolOutcome(f"列 {column} 不在上次结果里，可选：{', '.join(result.columns)}", False)
        x_index = result.columns.index(x_name)
        y_index = result.columns.index(y_name)
        try:
            values = [float(row[y_index]) for row in result.rows]
        except (TypeError, ValueError):
            return ToolOutcome(f"列 {y_name} 不是数值列，不能当纵轴", False)
        labels = [str(row[x_index]) for row in result.rows]
        title = str(arguments.get("title") or f"{y_name} 按 {x_name}")
        if chart_type == "pie":
            series_data: Any = [{"name": label, "value": value} for label, value in zip(labels, values)]
        else:
            series_data = values
        option: dict[str, Any] = {
            "title": {"text": title},
            "tooltip": {"trigger": "item" if chart_type == "pie" else "axis"},
            "legend": {"data": [y_name]},
            "series": [{"name": y_name, "type": chart_type, "data": series_data}],
        }
        if chart_type != "pie":
            option["xAxis"] = {"type": "category", "data": labels}
            option["yAxis"] = {"type": "value"}
        self._last_chart = option
        return ToolOutcome(f"已生成 {chart_type} 图（{len(values)} 个数据点），前端直接用这份 option 渲染。")

    def _analyze_attribution(self, arguments: dict[str, Any]) -> ToolOutcome:
        '''归因由 W5 的独立子 Agent 承担，没接就以一句话回绝，不让模型空转。'''

        if self._attribution is None:
            return ToolOutcome("归因能力还没接入，请改用 run_sql 按维度拆分对比后自己给结论", False)
        text = str(self._attribution(arguments))
        sql = getattr(self._attribution, "last_sql", "")
        if sql:
            self._last_sql = sql
        return ToolOutcome(str(self._attribution(arguments)))

    def _schema_notes(self) -> str:
        '''把检索到的结构口径拼成一段，供自修复改写时参考，超长就截断。'''

        text = "\n".join(self._notes).strip()
        return text[:SCHEMA_NOTE_CHARS]

    @property
    def last_sql(self) -> str:
        '''最后一次真正执行的 SQL（可能是自修复后那一版）。'''

        return self._last_sql

    @property
    def last_result(self) -> QueryResult:
        '''最后一次成功查询的结果表，没查过就是空表。'''

        return self._last_result or QueryResult()

    @property
    def last_chart(self) -> dict[str, Any] | None:
        '''最后一次生成的 ECharts option。'''

        return self._last_chart


class ReactAgent:
    '''把「选工具—执行—回填」这条循环写出来，不依赖任何 Agent 框架。'''

    def __init__(self, llm: LlmClient, toolbox: ToolBox,
                 max_steps: int = MAX_STEPS, max_tokens: int = MAX_TOKENS,
                 prompt: str = AGENT_PROMPT) -> None:
        '''注入模型与工具箱；最大步数是防模型绕圈的唯一硬刹车。'''

        self._llm = llm
        self._toolbox = toolbox
        self._max_steps = max_steps
        self._max_tokens = max_tokens
        self._prompt = prompt

    def run(self, question: str,
            history: list[dict[str, str]] | None = None) -> AgentResult:
        '''问题进，结论出；模型不再调工具就收尾，步数用尽就强制要一段结论。'''

        messages: list[dict[str, Any]] = [
            {"role": "system", "content": self._prompt},
            {"role": "user", "content": question},
        ]
        messages.extend(history or [])
        steps: list[AgentStep] = []
        usage: dict[str, Any] = {}
        seen: dict[str, int] = {}

        for index in range(1, self._max_steps + 1):
            response = self._llm.chat(messages, tools=TOOLS,
                                      temperature=0.0, max_tokens=self._max_tokens)
            _add_usage(usage, response.usage)
            if not response.tool_calls:
                return self._finish(response.content, steps, usage, "final")
            messages.append(_assistant_message(response.content, response.tool_calls))
            for call in response.tool_calls:
                executed = self._execute(call, question, seen)
                steps.append(AgentStep(index=len(steps) + 1, tool=executed.tool,
                                       arguments=executed.arguments,
                                       observation=executed.observation, ok=executed.ok))
                messages.append({
                    "role": "tool",
                    "tool_call_id": executed.call_id,
                    "content": executed.observation,
                })
            logger.info("agent step=%d calls=%d", index, len(response.tool_calls))
        messages.append({"role": "user", "content": FINAL_TURN_HINT})
        final = self._llm.chat(messages, tools=None, temperature=0.0,
                               max_tokens=self._max_tokens)
        _add_usage(usage, final.usage)
        return self._finish(final.content, steps, usage, "max_steps")

    def _execute(self, call: dict[str, Any], question: str,
                 seen: dict[str, int]) -> _Executed:
        '''解析一次 tool_call 并执行，重复的同一调用不再真跑，只提醒模型换路。'''

        function = call.get("function") or {}
        name = str(function.get("name") or "")
        raw = str(function.get("arguments") or "")
        call_id = str(call.get("id") or f"call_{len(seen) + 1}")
        try:
            arguments = parse_arguments(raw)
        except ToolArgumentError as exc:
            return _Executed(call_id, name, {}, f"参数不合法：{exc}", False)
        signature = f"{name}:{sorted(arguments.items(), key=lambda item: str(item[0]))}"
        seen[signature] = seen.get(signature, 0) + 1
        if seen[signature] > REPEAT_LIMIT:
            return _Executed(call_id, name, arguments,
                             "和之前完全一样的调用不会带来新结果，换个参数或直接回答用户。", False)
        outcome = self._toolbox.run(name, arguments, question=question)
        return _Executed(call_id, name, arguments, outcome.observation, outcome.ok)

    def _finish(self, content: str, steps: list[AgentStep], usage: dict[str, Any],
                stopped: str) -> AgentResult:
        '''收口成一个结果对象，SQL/结果表/图表都取工具箱里的最后一次。'''

        _add_usage(usage, self._toolbox.usage)
        return AgentResult(
            answer=strip_tool_calls(content),
            sql=self._toolbox.last_sql,
            result=self._toolbox.last_result,
            chart=self._toolbox.last_chart,
            steps=tuple(steps),
            stopped=stopped,
            usage=usage,
        )


def _assistant_message(content: str, tool_calls: list[dict[str, Any]]) -> dict[str, Any]:
    '''把模型这一轮的回复拼回对话，tool_calls 只留协议要求的三层字段。'''

    calls = []
    for call in tool_calls:
        function = call.get("function") or {}
        calls.append({
            "id": str(call.get("id") or ""),
            "type": "function",
            "function": {
                "name": str(function.get("name") or ""),
                "arguments": str(function.get("arguments") or "{}"),
            },
        })
    return {"role": "assistant", "content": content or "", "tool_calls": calls}


def _format_table(result: QueryResult) -> str:
    '''把结果表压成用竖线分隔的文本，行数和字符数都设上限，防止撑爆上下文。'''

    header = f"共 {result.row_count} 行" + ("（已截断）" if result.truncated else "")
    lines = [" | ".join(result.columns)]
    for row in result.rows[:OBS_MAX_ROWS]:
        lines.append(" | ".join("" if value is None else str(value) for value in row))
    text = "\n".join(lines)
    if len(text) > OBS_MAX_CHARS:
        text = text[:OBS_MAX_CHARS] + "\n…（内容过长已截断）"
    return f"{header}\n{text}"


def _truncate(result: QueryResult, max_rows: int) -> QueryResult:
    '''按本次调用要求的行数再裁一次，不改原对象。'''

    if len(result.rows) <= max_rows:
        return result
    return QueryResult(columns=result.columns, rows=result.rows[:max_rows],
                       row_count=result.row_count, truncated=True,
                       elapsed_ms=result.elapsed_ms)


def _clamp_int(value: Any, default: int, low: int, high: int) -> int:
    '''把模型给的数字夹到合法区间，给的不是数字就用默认值。'''

    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, number))


def _add_usage(total: dict[str, Any], extra: dict[str, Any] | None) -> None:
    '''把这一轮的 token 用量累加进总计，字段缺失按 0 算。'''

    for key in ("prompt_tokens", "completion_tokens"):
        total[key] = int(total.get(key) or 0) + int((extra or {}).get(key) or 0)

def strip_tool_calls(content: str) -> str:
    '''先整块吞掉调用段落（免得里头 SQL 剩在正文），再扫掉残渣标签，最后压空行。'''

    text = _BLOCK_RE.sub(" ", content or "")
    text = _TAG_RE.sub(" ", text)
    lines = [line.strip() for line in text.splitlines()]
    return "\n".join(line for line in lines if line).strip()
