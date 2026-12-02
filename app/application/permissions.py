'''行级权限：把提问人的部门翻成 SQL 上的区域谓词，越权数据不出网。'''

from __future__ import annotations

import sqlglot
from sqlglot import exp
from app.domain.models import QueryResult
from app.domain.ports import SqlExecutor


FACT_TABLE = "dwd_order_item"
USER_TABLE = "dim_user"
REGION_COLUMN = "region"
USER_KEY = "user_key"

ALL_REGIONS = ("华东", "华北", "华南", "西南")
DEPT_REGIONS = {
    "east": ("华东",),
    "north": ("华北",),
    "south": ("华南",),
    "southwest": ("西南",),
    "all": ALL_REGIONS,
}


def resolve_scope(dept: str) -> tuple[str, ...]:
    '''部门翻成可见区域；空值或不认识的部门一律返回空，交给调用方拒绝。'''

    return DEPT_REGIONS.get((dept or "").strip().lower(), ())


class AccessDenied(Exception):
    '''越权或无法安全改写时抛出，由用例层翻成 rejected。'''

    def __init__(self, reason: str) -> None:
        '''只带一句给人看的原因，不带 SQL 细节。'''

        super().__init__(reason)
        self.reason = reason


def mentioned_regions(question: str) -> tuple[str, ...]:
    '''问题里点名的区域，按固定顺序去重，用来判断有没有越权。'''

    text = question or ""
    return tuple(region for region in ALL_REGIONS if region in text)


def allows(regions: tuple[str, ...], question: str) -> bool:
    '''点名的区域必须全部落在可见范围内，任一个超出就是越权。'''

    return all(region in regions for region in mentioned_regions(question))


def inject_scope(sql: str, regions: tuple[str, ...]) -> tuple[str, bool]:
    '''把可见区域并进每一层的 WHERE，返回（可执行 SQL，是否改写过）。'''

    if not regions:
        raise AccessDenied("没有可访问的数据范围")
    if len(regions) >= len(ALL_REGIONS):
        return sql, False
    tree = _parse_statement(sql)
    literals = _literal_list(regions)
    touched = False
    for select in list(tree.find_all(exp.Select)):
        condition = _scope_condition(select, literals)
        if condition is None:
            continue
        _and_where(select, condition)
        touched = True
    if not touched:
        return sql, False
    return tree.sql(dialect="mysql"), True


def _parse_statement(sql: str) -> exp.Expression:
    '''解析整条 SQL；解析不了就不许执行，宁可拒绝也不放过未过滤的语句。'''

    try:
        return sqlglot.parse_one(sql, dialect="mysql")
    except Exception as exc:
        raise AccessDenied("SQL 结构无法识别，行级权限无法生效") from exc


def _scope_condition(select: exp.Expression, literals: str) -> exp.Expression | None:
    '''本层有 dim_user 就限 region，只有事实表就用 user_key 半连接。'''

    names = _layer_tables(select)
    user_alias = names.get(USER_TABLE)
    if user_alias:
        return _parse(f"{user_alias}.{REGION_COLUMN} IN ({literals})")
    fact_alias = names.get(FACT_TABLE)
    if fact_alias:
        return _parse(
            f"{fact_alias}.{USER_KEY} IN "
            f"(SELECT {USER_KEY} FROM {USER_TABLE} WHERE {REGION_COLUMN} IN ({literals}))")
    return None


def _layer_tables(select: exp.Expression) -> dict[str, str]:
    '''本层 FROM / JOIN 上的表名 → 别名，不越层去量子查询。'''

    from_ = select.args.get("from_")
    sources = [from_.this] if from_ is not None else []
    sources.extend(join.this for join in select.args.get("joins") or [])
    return {node.name.lower(): node.alias_or_name
            for node in sources
            if isinstance(node, exp.Table) and node.name}


def _and_where(select: exp.Expression, condition: exp.Expression) -> None:
    '''并进已有 WHERE；原条件是 OR 时 sqlglot 会自动补括号。'''

    where = select.args.get("where")
    if where is None:
        select.set("where", exp.Where(this=condition))
        return
    where.set("this", exp.and_(where.this, condition))


def _literal_list(regions: tuple[str, ...]) -> str:
    '''区域值来自常量表，仍然转义引号，避免拼出意外语法。'''

    return ", ".join("'" + region.replace("'", "''") + "'" for region in regions)


def _parse(text: str) -> exp.Expression:
    '''把一小段条件文本解析成表达式节点。'''

    return sqlglot.parse_one(text, dialect="mysql")


class ScopedExecutor(SqlExecutor):
    '''执行前按可见区域改写 SQL；包在真执行器外面，自修复的每次试跑也一起被限。'''

    def __init__(self, executor: SqlExecutor, regions: tuple[str, ...]) -> None:
        '''持有真执行器与可见区域；区域为空时任何查询都会失败。'''

        self._executor = executor
        self._regions = regions
        self.scoped_count = 0

    def run(self, sql: str, timeout_s: int = 30, max_rows: int = 1000) -> QueryResult:
        '''先注入区域谓词再执行；注入不了就返回失败，不把裸 SQL 落到库上。'''

        try:
            scoped, touched = inject_scope(sql, self._regions)
        except AccessDenied as exc:
            return QueryResult(error=f"行级权限无法生效：{exc.reason}")
        if touched:
            self.scoped_count += 1
        return self._executor.run(scoped, timeout_s=timeout_s, max_rows=max_rows)

