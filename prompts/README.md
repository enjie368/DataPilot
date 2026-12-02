# prompts/ 目录

> 这里是四份提示词模板。改之前请先读第五、六节——这个目录里改动一行，可能让某条评测题从通过变成失败，而且失败原因不会出现在报错里，只会出现在分数上。

## 一、四个模板在哪儿被调用

| 文件 | 调用方 | 变量 | 何时生效 |
|---|---|---|---|
| `nl2sql/v1.md` | `GenerateSql`（`version="v1"`） | `${schema}` `${metrics}` | 改完立即生效 |
| `nl2sql/v2.md` | `GenerateSql`（`version="v2"`，**生产在用**） | `${schema}` `${metrics}` | 改完立即生效 |
| `repair/v1.md` | `SelfRepair` | `${sql}` `${error}` `${schema}` | 改完立即生效 |
| `rag_answer/v1.md` | `AskKnowledge`（制度问答通道） | `${context}` `${question}` | 改完立即生效 |

`nl2sql` 有两个版本是为了做 A/B：`GenerateSql(llm, retriever, version="v1"|"v2")`，`eval/run_eval.py --version` 直接切。一条代码路径，两个提示词，评测分数可以直接横向比。

## 二、加载机制：三条必须先知道

**1. 只认 `${...}`，不认 `$var`。**&#8203;

`prompt_loader` 用的是 `string.Template`。`${schema}` 会替换，`$schema` 也会替换，但 `$schema_xxx` 会被当成变量名 `schema_xxx`。**正文里要写字面美元符号必须写 `$$`**，单个 `$` 会被当成变量开头，替换时抛 `KeyError`。

**2. 缺变量报错，多传变量不报错。**&#8203;

```python
template.substitute(variables)   # 严格模式
missing = [k for k in template.get_identifiers() if k not in variables]
if missing:
    raise PromptVariableMissing(...)
