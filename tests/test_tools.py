'''tools.py 的 schema 契约测试：钉住四个工具的对外形状，防止改 schema 改崩。'''

from __future__ import annotations

import json

import pytest

from app.application.tools import (
    ANALYZE_ATTRIBUTION_TOOL,
    MAKE_CHART_TOOL,
    RUN_SQL_TOOL,
    SEARCH_SCHEMA_TOOL,
    TOOLS,
    ToolArgumentError,
    get_tool,
    parse_arguments,
    tool_names,
)


def test_tools_has_exactly_four_items():
    '''防工具漏定义或误加第五个，循环侧只按四个写死分支。'''

    assert len(TOOLS) == 4
    assert tool_names() == ("search_schema", "run_sql", "make_chart", "analyze_attribution")


def test_every_tool_uses_function_shape():
    '''防写成 Anthropic 风格或直接写裸 schema，OpenAI 只认 type=function 包一层。'''

    for tool in TOOLS:
        assert tool["type"] == "function"
        assert set(tool["function"]) >= {"name", "description", "parameters"}


def test_every_description_is_long_enough():
    '''防描述写成一句话，模型分不清什么时候该调哪个工具。'''

    for tool in TOOLS:
        assert len(tool["function"]["description"]) >= 30


def test_parameters_are_object_with_properties():
    '''防 parameters 写成字符串或漏 properties，模型无法生成参数。'''

    for tool in TOOLS:
        params = tool["function"]["parameters"]
        assert params["type"] == "object"
        assert params["properties"]


def test_required_names_exist_in_properties():
    '''防 required 里写了 properties 没有的参数，模型照填也永远校验不过。'''

    for tool in TOOLS:
        params = tool["function"]["parameters"]
        for name in params["required"]:
            assert name in params["properties"]


def test_every_tool_requires_at_least_one_argument():
    '''防出现零参数工具，模型可以不问任何信息就乱调一次。'''

    for tool in TOOLS:
        assert tool["function"]["parameters"]["required"]


def test_search_schema_kb_enum_matches_real_kbs():
    '''防 kb 枚举值与真实知识库名不一致，选了库却检索不到东西。'''

    props = SEARCH_SCHEMA_TOOL["function"]["parameters"]["properties"]
    assert props["kb"]["enum"] == ["schema", "metrics", "fewshot", "docs"]


def test_run_sql_max_rows_is_bounded():
    '''防 max_rows 不设上限，一次查询把几万行塞进上下文。'''

    props = RUN_SQL_TOOL["function"]["parameters"]["properties"]
    assert props["max_rows"]["maximum"] == 1000
    assert props["max_rows"]["default"] <= 200


def test_make_chart_does_not_accept_rows():
    '''防把结果集当参数传回来，token 翻倍且行数极易错位。'''

    props = MAKE_CHART_TOOL["function"]["parameters"]["properties"]
    assert "rows" not in props
    assert set(props["chart_type"]["enum"]) == {"line", "bar", "pie", "scatter"}


def test_attribution_dims_is_bounded_array():
    '''防 dims 被填成字符串或不限个数，归因抽屉开成几十个维度。'''

    props = ANALYZE_ATTRIBUTION_TOOL["function"]["parameters"]["properties"]["dims"]
    assert props["type"] == "array"
    assert props["items"]["type"] == "string"
    assert props["maxItems"] == 3


def test_get_tool_returns_the_original_schema():
    '''防返回副本，调用方改动副本与 TOOLS 里的不一致。'''

    assert get_tool("run_sql") is RUN_SQL_TOOL


def test_get_tool_unknown_name_lists_available():
    '''防工具名拼错时只抛一个光秃秃的 KeyError，排查时不知道有哪些可选。'''

    with pytest.raises(KeyError) as excinfo:
        get_tool("run_sq1")

    message = str(excinfo.value)
    assert "run_sql" in message
    assert "search_schema" in message


def test_parse_arguments_reads_json_object():
    '''防把参数字符串原样透传，执行器收到的是 str 不是 dict。'''

    assert parse_arguments('{"sql": "SELECT 1"}') == {"sql": "SELECT 1"}


def test_parse_arguments_empty_means_no_arguments():
    '''防空串直接 json.loads 抛异常，零参数工具永远调不通。'''

    assert parse_arguments("") == {}
    assert parse_arguments("   ") == {}


def test_parse_arguments_bad_json_raises():
    '''防坏 JSON 抛原始 JSONDecodeError，上层分不清是模型问题还是参数问题。'''

    with pytest.raises(ToolArgumentError):
        parse_arguments("{sql: SELECT 1}")


def test_parse_arguments_rejects_non_object():
    '''防模型返回数组或数字，执行器拿到的不是字典。'''

    with pytest.raises(ToolArgumentError):
        parse_arguments("[1, 2, 3]")


def test_tools_are_json_serializable():
    '''防 enum 里混进 tuple 或非字符串，发给 API 时序列化就崩。'''

    assert json.dumps(TOOLS, ensure_ascii=False)
