'''行级权限的契约测试：部门翻区域、越权判定、AST 注入的形状。'''

from __future__ import annotations

from app.application.ask_question import AskQuestion
from app.application.permissions import (ALL_REGIONS, AccessDenied, ScopedExecutor,
                                         allows, inject_scope, mentioned_regions,
                                         resolve_scope)
from app.application.self_repair import SelfRepair
from app.domain.models import (QueryResult, SqlCandidate, STATUS_OK,
                               STATUS_REJECTED)

FACT_SQL = ("SELECT f.channel, SUM(f.gmv) FROM dwd_order_item f "
            "JOIN dim_date d ON d.date_key = f.date_key "
            "WHERE d.yyyy_mm = '2026-10' GROUP BY f.channel")


class FakeGenerator:
    '''返回预设 SQL 的假生成器。'''

    version = "v2"

    def __init__(self, sql: str) -> None:
        '''预设要返回的 SQL。'''

        self.sql = sql

    def generate(self, question: str, history=None) -> SqlCandidate:
        '''不看问题，原样返回。'''

        return SqlCandidate(sql=self.sql)


class FakeExecutor:
    '''记下实际执行的 SQL，返回一行结果。'''

    def __init__(self) -> None:
        '''从空记录开始。'''

        self.sqls: list[str] = []

    def run(self, sql: str, timeout_s: int = 30, max_rows: int = 1000) -> QueryResult:
        '''记下 SQL 并返回固定一行。'''

        self.sqls.append(sql)
        return QueryResult(columns=["x"], rows=[[1]], row_count=1)


class _UnusedLlm:
    '''自修复首跑就成功时不会调模型，这里只为满足构造签名。'''

    def chat(self, messages, tools=None, temperature=0.0, max_tokens=1024):
        '''真被调到就说明用例前提不成立。'''

        raise AssertionError("这一例不应该调模型")


def test_resolve_scope_maps_dept():
    '''四个部门各对应一个区域，大小写与空格要能容忍。'''

    assert resolve_scope("east") == ("华东",)
    assert resolve_scope("  EAST ") == ("华东",)
    assert resolve_scope("north") == ("华北",)


def test_resolve_scope_empty_is_denied():
    '''不传部门时不给任何区域，默认拒绝而不是默认全量。'''

    assert resolve_scope("") == ()


def test_resolve_scope_unknown_is_empty():
    '''不认识的部门不是全放行，而是什么都不给。'''

    assert resolve_scope("mars") == ()


def test_mentioned_regions_finds_names():
    '''问题里点名的区域要按固定顺序抽出来。'''

    assert mentioned_regions("华北区 GMV") == ("华北",)
    assert mentioned_regions("对比华北和华南") == ("华北", "华南")
    assert mentioned_regions("各渠道成交额") == ()


def test_allows_denies_cross_region():
    '''点名了范围外的区域就是越权，两个里有一个超出也不行。'''

    assert allows(("华东",), "华东成交额") is True
    assert allows(("华东",), "华北区 GMV") is False
    assert allows(("华东",), "对比华东和华北") is False


def test_inject_scope_keeps_sql_when_full():
    '''覆盖全部区域时不该改 SQL，省一次解析成本也让输出可对照。'''

    sql, touched = inject_scope(FACT_SQL, ALL_REGIONS)

    assert touched is False
    assert sql == FACT_SQL


def test_inject_scope_adds_semijoin_on_fact():
    '''只查事实表时必须走 user_key 半连接，因为事实表没有 region 列。'''

    sql, touched = inject_scope(FACT_SQL, ("华东",))

    assert touched is True
    assert "f.user_key IN (SELECT user_key FROM dim_user WHERE region IN ('华东'))" in sql


def test_inject_scope_limits_dim_user_directly():
    '''直接查 dim_user 时不必嵌套，直接限它自己的 region。'''

    sql, touched = inject_scope("SELECT province FROM dim_user", ("华东",))

    assert touched is True
    assert "dim_user.region IN ('华东')" in sql


def test_inject_scope_prefers_joined_dim_user():
    '''已经 JOIN 了 dim_user 就不再套子查询，直接限 region 更快也更短。'''

    sql, touched = inject_scope(
        "SELECT u.region FROM dwd_order_item f "
        "JOIN dim_user u ON u.user_key = f.user_key", ("华东",))

    assert touched is True
    assert "u.region IN ('华东')" in sql
    assert "SELECT user_key FROM dim_user" not in sql


def test_inject_scope_adds_where_when_missing():
    '''原本没有 WHERE 时要新建一个，不能把条件丢掉。'''

    sql, touched = inject_scope("SELECT COUNT(*) FROM dwd_order_item", ("华东",))

    assert touched is True
    assert "WHERE dwd_order_item.user_key IN" in sql


def test_inject_scope_wraps_existing_or():
    '''原条件是 OR 必须加括号，否则权限条件会被 OR 短路掉。'''

    sql, touched = inject_scope(
        "SELECT channel FROM dwd_order_item WHERE a = 1 OR b = 2", ("华东",))

    assert touched is True
    assert "(a = 1 OR b = 2) AND" in sql


def test_inject_scope_reaches_cte_inner():
    '''CTE 的子查询也要注入，只改最外层等于没改。'''

    sql, touched = inject_scope(
        "WITH p AS (SELECT * FROM dwd_order_item) SELECT channel FROM p", ("华东",))

    assert touched is True
    assert "region IN ('华东')" in sql


def test_inject_scope_ignores_sql_without_business_table():
    '''只查日期表或商品维表时不注入，也不该报错。'''

    assert inject_scope("SELECT COUNT(*) FROM dim_date", ("华东",))[1] is False
    assert inject_scope("SELECT category FROM dim_product", ("华东",))[1] is False


def test_inject_scope_rejects_empty_scope():
    '''没有任何可见区域时不能放过原 SQL。'''

    try:
        inject_scope("SELECT 1", ())
    except AccessDenied as exc:
        assert exc.reason == "没有可访问的数据范围"
    else:
        raise AssertionError("空范围必须抛 AccessDenied")


def test_inject_scope_rejects_unparsable_sql():
    '''解析不了就没法保证权限，宁可拒绝。'''

    try:
        inject_scope("SELECT FROM WHERE ((", ("华东",))
    except AccessDenied as exc:
        assert exc.reason.startswith("SQL 结构无法识别")
    else:
        raise AssertionError("解析失败必须抛 AccessDenied")


def test_ask_question_executes_scoped_sql():
    '''用例层要把注入版送去执行，answer.sql 也必须是注入版。'''

    executor = FakeExecutor()
    answer = AskQuestion(FakeGenerator(FACT_SQL), executor).execute(
        "各渠道成交额", dept="east")

    assert answer.status == STATUS_OK
    assert executor.sqls[0] == answer.sql
    assert "region IN ('华东')" in answer.sql


def test_ask_question_denies_cross_region():
    '''点名别的区域时一条 SQL 都不生成，直接 rejected。'''

    executor = FakeExecutor()
    answer = AskQuestion(FakeGenerator(FACT_SQL), executor).execute(
        "华北区成交额", dept="east")

    assert answer.status == STATUS_REJECTED
    assert answer.sql == ""
    assert executor.sqls == []
    assert "无权访问华北" in answer.validation.reason


def test_scoped_executor_rewrites_before_run():
    '''事实表 SQL 进执行器之前就已经带上区域半连接。'''

    fake = FakeExecutor()
    result = ScopedExecutor(fake, ("华东",)).run(FACT_SQL)

    assert result.ok
    assert "user_key IN (SELECT user_key FROM dim_user WHERE region IN ('华东'))" in fake.sqls[0]


def test_scoped_executor_passes_through_for_all_regions():
    '''全区域不注入，底层收到的 SQL 与传入一字不差。'''

    fake = FakeExecutor()
    ScopedExecutor(fake, ALL_REGIONS).run(FACT_SQL)

    assert fake.sqls == [FACT_SQL]


def test_scoped_executor_denies_without_regions():
    '''区域为空直接失败，一条 SQL 都不执行。'''

    fake = FakeExecutor()
    result = ScopedExecutor(fake, ()).run(FACT_SQL)

    assert not result.ok and "行级权限" in result.error
    assert fake.sqls == []


def test_scoped_executor_denies_unparsable_sql():
    '''解析不了的 SQL 不放过，宁可不查也不裸奔。'''

    fake = FakeExecutor()
    result = ScopedExecutor(fake, ("华东",)).run("SELECT ((( FROM")

    assert not result.ok
    assert fake.sqls == []


def test_self_repair_first_run_is_scoped():
    '''自修复的首次执行就已带权限，不是等跑通之后再补。'''

    fake = FakeExecutor()
    repair = SelfRepair(_UnusedLlm(), ScopedExecutor(fake, ("华东",)))
    repair.repair("各渠道成交额", SqlCandidate(sql=FACT_SQL))

    assert "region IN ('华东')" in fake.sqls[0]
