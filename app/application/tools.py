'''Agent 四工具的 JSON Schema：给 function calling 用的「工具菜单」。'''

from __future__ import annotations

import json
from typing import Any

KB_CHOICES = ("schema", "metrics", "fewshot", "docs")
CHART_TYPES = ("line", "bar", "pie", "scatter")
DIM_CHOICES = ("channel", "category", "sub_category", "region", "province",
               "is_weekend", "yyyy_mm")


class ToolArgumentError(ValueError):
    '''模型给的 arguments 不是合法 JSON，或解析出来不是对象。'''


SEARCH_SCHEMA_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "search_schema",
        "description": (
            "检索业务知识库，返回最相关的原文段落。schema 库是表结构与字段注释，"
            "metrics 库是指标口径，fewshot 库是「问题 ↔ SQL」示例，docs 库是用户上传的制度文档。"
            "不确定有哪些表、不确定某个业务词该怎么算、或者要查制度条款时调用。"
            "拿不准该查哪个库就把 kb 留空，会跨库检索。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "要查的内容，用业务口语描述，不要写成 SQL",
                },
                "kb": {
                    "type": "string",
                    "enum": list(KB_CHOICES),
                    "description": "限定只查某一个库；留空表示四个库一起检索",
                },
                "top_k": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 10,
                    "default": 5,
                    "description": "返回几段，默认 5",
                },
            },
            "required": ["query"],
        },
    },
}


RUN_SQL_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "run_sql",
        "description": (
            "执行一条只读 SELECT 并返回结果表。内部已经做了五道校验（语法、只读、表名白名单、"
            "字段白名单、扫描代价）和一次自动修复，出错会翻译成中文原因，你不需要自己检查语法。"
            "不能用来写数据或改表结构。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "sql": {
                    "type": "string",
                    "description": "单条 SELECT 语句，不带分号、不带 Markdown 代码块标记",
                },
                "max_rows": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 1000,
                    "default": 200,
                    "description": "最多返回多少行，超出部分截断；默认 200",
                },
            },
            "required": ["sql"],
        },
    },
}


MAKE_CHART_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "make_chart",
        "description": (
            "把最近一次 run_sql 的结果渲染成图表，返回 ECharts 的 option。"
            "数据直接从上次查询结果里取，不需要把数据再传进来。"
            "只在用户明确要图、或结果本身是多行可对比的数据时调用；只有一个数字的结果不要出图。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "chart_type": {
                    "type": "string",
                    "enum": list(CHART_TYPES),
                    "description": "时间趋势用 line，分类对比用 bar，占比用 pie",
                },
                "x": {
                    "type": "string",
                    "description": "横轴用哪一列，必须是上次结果里的列名",
                },
                "y": {
                    "type": "string",
                    "description": "纵轴用哪一列，必须是上次结果里的数值列名",
                },
                "title": {
                    "type": "string",
                    "description": "图表标题，中文一句话，可以留空",
                },
            },
            "required": ["chart_type", "x", "y"],
        },
    },
}


ANALYZE_ATTRIBUTION_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "analyze_attribution",
        "description": (
            "某个指标出现明显涨跌、用户问「为什么」时调用，启动归因子 Agent 逐层下钻，"
            "返回各维度对这次变化的贡献度排序和主要归因项。它只解释原因，不改主查询的结果。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "metric": {
                    "type": "string",
                    "description": "要归因的指标，用口径字典里的名字，如 gmv、order_cnt、aov",
                },
                "period": {
                    "type": "string",
                    "description": "观察期，格式 2026-10",
                },
                "baseline": {
                    "type": "string",
                    "description": "对比期，格式 2026-10；留空按上月对比",
                },
                "dims": {
                    "type": "array",
                    "items": {"type": "string", "enum": list(DIM_CHOICES)},
                    "minItems": 1,
                    "maxItems": 3,
                    "description": "要拆的维度列名，最多 3 个，按优先级排；不传由归因 Agent 自己选",
                },
            },
            "required": ["metric", "period"],
        },
    },
}


TOOLS: list[dict[str, Any]] = [
    SEARCH_SCHEMA_TOOL,
    RUN_SQL_TOOL,
    MAKE_CHART_TOOL,
    ANALYZE_ATTRIBUTION_TOOL,
]

TOOLS_BY_NAME: dict[str, dict[str, Any]] = {
    tool["function"]["name"]: tool for tool in TOOLS
}


def tool_names() -> tuple[str, ...]:
    '''四个工具的名字，顺序与 TOOLS 一致，日志和测试都靠它对齐。'''

    return tuple(TOOLS_BY_NAME)


def get_tool(name: str) -> dict[str, Any]:
    '''按名字取一个工具的 schema，取不到就把可用的名字列出来。'''

    tool = TOOLS_BY_NAME.get(name)
    if tool is None:
        raise KeyError(f"未知工具: {name}，可用: {', '.join(TOOLS_BY_NAME)}")
    return tool


def parse_arguments(raw: str) -> dict[str, Any]:
    '''把模型返回的 arguments 字符串解析成参数字典，空串当没有参数。'''

    if not raw or not raw.strip():
        return {}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ToolArgumentError(f"工具参数不是合法 JSON: {raw[:80]}") from exc
    if not isinstance(data, dict):
        raise ToolArgumentError(f"工具参数必须是 JSON 对象，收到 {type(data).__name__}")
    return data
