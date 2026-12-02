'''SQL 校验：用 sqlglot 把语句解析成语法树，先挡住非查询和夹带的写操作，
再把语句里出现的表和列跟白名单对一遍，拦住模型编出来的幻觉表名与幻觉字段，
最后看执行计划的估算扫描量，拦住笛卡尔积这类代价爆炸的查询。'''

from __future__ import annotations

from typing import Any, Callable

import sqlglot
from sqlglot import exp
from sqlglot.errors import ParseError, TokenError

from app.domain.models import ValidationReport

DIALECT = "mysql"
PARSE_CHECK = "sqlglot_parse"
READONLY_CHECK = "readonly_only"
TABLE_CHECK = "table_whitelist"
COLUMN_CHECK = "column_whitelist"
COST_CHECK = "cost_limit"

DEFAULT_MAX_SCAN_ROWS = 1_000_000

QUERY_ROOTS = (exp.Select, exp.Union, exp.Intersect, exp.Except, exp.Subquery)

WRITE_NODES = (
    exp.Insert,
    exp.Update,
    exp.Delete,
    exp.Merge,
    exp.Create,
    exp.Drop,
    exp.Alter,
    exp.TruncateTable,
    exp.Command,
    exp.Show,
    exp.Set,
    exp.Use,
    exp.Grant,
    exp.Revoke,
)


class SqlRejected(Exception):
    '''某道检查没过：check 记卡在哪一道，reason 是可以直接给用户看的原因。'''

    def __init__(self, check: str, reason: str) -> None:
        '''带上检查名和原因，方便上层拼 ValidationReport 和日志。'''

        super().__init__(reason)
        self.check = check
        self.reason = reason


def validate(sql: str, allowed_tables: set[str] | None = None,
             allowed_columns: set[str] | None = None,
             explain: Callable[[str], list[dict[str, Any]]] | None = None,
             max_scan_rows: int = DEFAULT_MAX_SCAN_ROWS) -> ValidationReport:
    '''跑完全部检查；任何一道拒了就返回 passed=False，不抛异常给调用方。

    每道检查各有一个可选开关，不传就跳过，所以老调用方（只传 sql）行为不变：
      allowed_tables / allowed_columns  传 None 不做白名单检查
      explain  传 None 不做代价检查；传进来的是"给一条 SQL 返回 EXPLAIN 各步"的函数，
               由调用方从执行器接进来，校验器自己不连库。
    '''

    checks: list[str] = []
    try:
        tree = check_parse(sql)
        checks.append(PARSE_CHECK)
        check_readonly(tree)
        checks.append(READONLY_CHECK)
        if allowed_tables is not None:
            check_table_whitelist(tree, allowed_tables)
            checks.append(TABLE_CHECK)
        if allowed_columns is not None:
            check_column_whitelist(tree, allowed_columns)
            checks.append(COLUMN_CHECK)
        if explain is not None:
            plan = _safe_explain(explain, sql)
            if plan:
                check_cost(plan, max_scan_rows)
                checks.append(COST_CHECK)
    except SqlRejected as rejected:
        checks.append(rejected.check)
        return ValidationReport(passed=False, checks=tuple(checks), reason=rejected.reason)
    return ValidationReport(passed=True, checks=tuple(checks))


def check_parse(sql: str) -> exp.Expression:
    '''解析成语法树：空语句、解析不出、多条语句都在这一步拒掉。'''

    body = (sql or "").strip()
    if not body:
        raise SqlRejected(PARSE_CHECK, "SQL 为空")
    try:
        trees = sqlglot.parse(body, read=DIALECT)
    except (ParseError, TokenError):
        raise SqlRejected(PARSE_CHECK, "SQL 语法无法解析")
    parsed = [tree for tree in trees if tree is not None]
    if not parsed:
        raise SqlRejected(PARSE_CHECK, "SQL 里没有可执行的查询")
    if len(parsed) > 1:
        raise SqlRejected(PARSE_CHECK, "只允许一条 SQL 语句")
    return parsed[0]


def check_readonly(tree: exp.Expression) -> None:
    '''只读判定：根必须是查询，整棵树不许有写节点、不许 INTO、不许加锁。'''

    if not isinstance(tree, QUERY_ROOTS):
        raise SqlRejected(READONLY_CHECK, f"只允许 SELECT 查询，当前语句是 {type(tree).__name__}")
    if tree.find(*WRITE_NODES):
        raise SqlRejected(READONLY_CHECK, "查询里夹带了写操作")
    for select in tree.find_all(exp.Select):
        if select.args.get("into"):
            raise SqlRejected(READONLY_CHECK, "不允许 INTO（导出文件或给变量赋值）")
        if select.args.get("locks"):
            raise SqlRejected(READONLY_CHECK, "不允许加锁查询（FOR UPDATE / LOCK IN SHARE MODE）")


def check_table_whitelist(tree: exp.Expression, allowed_tables: set[str]) -> None:
    '''表白名单：树里用到的每张表名都得在白名单内，WITH 定义的临时表不算。'''

    local = _cte_names(tree)
    allowed = {name.lower() for name in allowed_tables}
    used = {table.name for table in tree.find_all(exp.Table) if table.name}
    unknown = sorted(name for name in used
                     if name.lower() not in allowed and name.lower() not in local)
    if unknown:
        raise SqlRejected(TABLE_CHECK, f"查询用到不存在的表：{'、'.join(unknown)}")


def check_column_whitelist(tree: exp.Expression, allowed_columns: set[str]) -> None:
    '''列白名单：树里出现的列名都得在白名单内，自己起的别名和 CTE 输出列不算。

    只比对列名本身，不管它是哪张表的列：join 时列前缀可能是表别名或 CTE 名，
    按前缀归属去查会把 `a.gmv`（a 是 CTE）这种合法写法误杀。
    '''

    allowed = {name.lower() for name in allowed_columns}
    local = _local_names(tree)
    unknown: set[str] = set()
    for column in tree.find_all(exp.Column):
        name = column.name
        if not name or name == "*":
            continue
        if name.lower() not in allowed and name.lower() not in local:
            unknown.add(name)
    if unknown:
        raise SqlRejected(COLUMN_CHECK, f"查询用到不存在的字段：{'、'.join(sorted(unknown))}")


def check_cost(plan: list[dict[str, Any]],
               max_scan_rows: int = DEFAULT_MAX_SCAN_ROWS) -> float:
    '''按 EXPLAIN 各步 rows × filtered 连乘估中间结果行数，超阈值就拒，返回估算值。

    为什么不用"各步 rows 相加"：多表 join 的中间结果是相乘的，三张 7 万行的表
    无条件 join，相加只有 21 万看着没事，相乘是 3.4e14，那才是真正爆掉的那个。
    为什么乘 filtered：日期过滤把 1042 天筛成 30 天，中间结果只有三十分之一，
    不乘就会把带过滤条件的正常 join 也判成天价。
    '''

    total = 1.0
    for step in plan:
        rows = float(step.get("rows") or 1)
        filtered = float(step["filtered"] if step.get("filtered") is not None else 100)
        total *= rows * filtered / 100.0
        if total > max_scan_rows:
            raise SqlRejected(
                COST_CHECK,
                f"查询代价过高（估算 {int(total):,} 行，上限 {max_scan_rows:,} 行）",
            )
    return total


def _safe_explain(explain: Callable[[str], list[dict[str, Any]]],
                  sql: str) -> list[dict[str, Any]]:
    '''调一次 EXPLAIN；拿不到计划就返回空表示这道跳过，不把异常漏给上层。

    这里故意 fail-open：安全由只读与白名单兜底，代价检查只是性能护栏，
    不该因为数据库一时拿不到计划就把用户的正常问题拒掉。
    '''

    try:
        return explain(sql) or []
    except Exception:
        return []


def _cte_names(tree: exp.Expression) -> set[str]:
    '''收集 WITH 定义的临时表名，它们是别名不是物理表，不能拿去比白名单。'''

    return {cte.alias_or_name.lower() for cte in tree.find_all(exp.CTE) if cte.alias_or_name}


def _local_names(tree: exp.Expression) -> set[str]:
    '''收集语句内自己定义的名字：SELECT 的 AS 别名、CTE 的输出列名。

    不排除它们会把 `ORDER BY total_gmv`、`GROUP BY 渠道`、`SELECT s FROM cte`
    这类合法写法误判成幻觉字段。
    '''

    names = {alias.alias.lower() for alias in tree.find_all(exp.Alias) if alias.alias}
    for cte in tree.find_all(exp.CTE):
        names |= {name.lower() for name in cte.this.named_selects if name}
    return names
