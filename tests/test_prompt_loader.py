'''load_prompt 的行为测试：用临时目录造假模板，不依赖真 prompts 内容。'''

from __future__ import annotations

from pathlib import Path

import pytest

from app.application import prompt_loader
from app.application.prompt_loader import (
    PromptNotFound,
    PromptVariableMissing,
    load_prompt,
)


@pytest.fixture
def prompts_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    '''把加载器的根目录临时指到 tmp_path，测试不碰仓库里的真模板。'''

    monkeypatch.setattr(prompt_loader, "PROMPTS_DIR", tmp_path)
    return tmp_path


def _write(prompts_dir: Path, name: str, version: str, content: str) -> Path:
    '''在临时目录里写一个模板文件，返回它的路径。'''

    target = prompts_dir / name / f"{version}.md"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return target


def test_loads_template_and_returns_text(prompts_dir):
    '''防目录拼接写错，导致读不到文件。'''

    _write(prompts_dir, "nl2sql", "v1", "表结构如下\n${schema}\n")

    assert "表结构如下" in load_prompt("nl2sql", "v1", schema="DWD")


def test_replaces_single_variable(prompts_dir):
    '''防占位符原样留在提示词里，模型看到的是 ${schema}。'''

    _write(prompts_dir, "nl2sql", "v1", "结构：${schema}")

    assert load_prompt("nl2sql", "v1", schema="dim_user") == "结构：dim_user"


def test_replaces_multiple_variables(prompts_dir):
    '''防只替换第一个变量，后面的漏掉。'''

    _write(prompts_dir, "nl2sql", "v2", "${a} 和 ${b} 和 ${a}")

    assert load_prompt("nl2sql", "v2", a="一", b="二") == "一 和 二 和 一"


def test_sql_braces_survive(prompts_dir):
    '''防模板里的 SQL 花括号被当成占位符吃掉，这正是弃用 str.format 的原因。'''

    _write(prompts_dir, "nl2sql", "v1",
           "示例：\n${schema}\nSELECT {a} FROM t WHERE x = '{b}'")

    out = load_prompt("nl2sql", "v1", schema="S")

    assert "{a}" in out
    assert "{b}" in out


def test_double_dollar_is_literal(prompts_dir):
    '''防模板里想输出字面 $ 时被当成占位符，也顺便确认它不算缺失变量。'''

    _write(prompts_dir, "nl2sql", "v1", "变量写法：$${schema}")

    assert load_prompt("nl2sql", "v1") == "变量写法：${schema}"


def test_missing_variable_raises(prompts_dir):
    '''防少传变量后静默拼出带占位符的提示词。'''

    _write(prompts_dir, "nl2sql", "v1", "结构：${schema}")

    with pytest.raises(PromptVariableMissing, match="schema"):
        load_prompt("nl2sql", "v1")


def test_missing_variable_lists_all_names(prompts_dir):
    '''防只报第一个缺失变量，改一个跑一次才发现还有别的。'''

    _write(prompts_dir, "nl2sql", "v2", "${schema} ${metric_defs}")

    with pytest.raises(PromptVariableMissing) as exc:
        load_prompt("nl2sql", "v2")

    assert "schema" in str(exc.value)
    assert "metric_defs" in str(exc.value)


def test_unknown_version_raises(prompts_dir):
    '''防版本号写错时静默回落到别的版本。'''

    _write(prompts_dir, "nl2sql", "v1", "x")

    with pytest.raises(PromptNotFound, match="v9"):
        load_prompt("nl2sql", "v9")


def test_unknown_name_raises(prompts_dir):
    '''防提示词名字写错时拿到空字符串而不是报错。'''

    with pytest.raises(PromptNotFound, match="nope"):
        load_prompt("nope", "v1")


def test_extra_variables_are_ignored(prompts_dir):
    '''防多传变量就报错，调用方换模板版本时不用改代码。'''

    _write(prompts_dir, "nl2sql", "v1", "${schema}")

    assert load_prompt("nl2sql", "v1", schema="S", unused="x") == "S"


def test_real_v1_template_loads():
    '''防仓库里那份 prompts/nl2sql/v1.md 缺占位符或写坏。'''

    out = load_prompt("nl2sql", "v1", schema="| order_no | VARCHAR(32) |")

    assert "order_no" in out
    assert "${" not in out
