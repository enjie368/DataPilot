'''提示词加载：把 prompts/ 下的 md 模板读出来，替换占位变量后返回。'''

from __future__ import annotations

from string import Template

from config.settings import BASE_DIR

PROMPTS_DIR = BASE_DIR / "prompts"


class PromptNotFound(FileNotFoundError):
    '''模板文件不存在，通常是提示词名字或版本号写错。'''


class PromptVariableMissing(KeyError):
    '''模板里的变量没有传值，拼出来的提示词会带着未替换的占位符。'''


def load_prompt(name: str, version: str = "v1", **variables: str) -> str:
    '''读 prompts/<name>/<version>.md，把 ${变量} 全部替换后返回。'''

    path = PROMPTS_DIR / name / f"{version}.md"
    if not path.is_file():
        raise PromptNotFound(f"找不到提示词模板: {path}")
    template = Template(path.read_text(encoding="utf-8"))
    missing = [key for key in template.get_identifiers() if key not in variables]
    if missing:
        raise PromptVariableMissing(f"模板 {name}/{version} 缺少变量: {missing}")
    return template.substitute(variables)
