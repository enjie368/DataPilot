'''SQL 校验器的单测：危险语句一条都不能漏，合法查询一条都不能误伤。'''

from __future__ import annotations

from app.application.sql_validator import validate


def test_reject_empty_sql():
    '''空串和全空白要拦在解析这一步，不能因为 strip 后为空而崩。'''

    assert not validate("").passed
    assert not validate("   \n\t ").passed


def test_reject_broken_syntax():
    '''模型吐出半截 SQL（缺表名）时应该是拒绝，不是抛异常出来打 500。'''

    report = validate("SELECT FROM WHERE")

    assert not report.passed
    assert report.checks == ("sqlglot_parse",)


def test_reject_multi_statement():
    '''分号拼接的第二条语句必须整条拒掉，这是最典型的注入姿势。'''

    report = validate("SELECT 1; DROP TABLE dim_user")

    assert not report.passed
    assert report.reason == "只允许一条 SQL 语句"


def test_reject_version_comment_ddl():
    '''MySQL 版本注释 /*!...*/ 解析出来是空树，不能因为"只有一条"就当成合法查询。'''

    assert not validate("/*!50000 DROP TABLE dim_user */").passed


def test_reject_dml():
    '''INSERT / UPDATE / DELETE 三种写操作都要在只读这一道被拦住。'''

    for sql in (
        "INSERT INTO dim_user (user_key) VALUES (1)",
        "UPDATE dwd_order_item SET gmv = 0",
        "DELETE FROM dwd_order_item",
    ):
        report = validate(sql)
        assert not report.passed, sql
        assert report.checks[-1] == "readonly_only", sql


def test_reject_ddl():
    '''建表、删表、清空、改结构一律拒，别让模型在生产库上留痕。'''

    for sql in (
        "CREATE TABLE tmp_x (a INT)",
        "DROP TABLE dim_user",
        "TRUNCATE TABLE dwd_order_item",
        "ALTER TABLE dim_user ADD COLUMN age INT",
    ):
        assert not validate(sql).passed, sql


def test_reject_admin_statement():
    '''SHOW / SET / USE / CALL 不是数据查询，不能放行去改会话状态或存过。'''

    for sql in (
        "SHOW TABLES",
        "SET SESSION group_concat_max_len = 100000",
        "USE mysql",
        "CALL some_procedure()",
    ):
        assert not validate(sql).passed, sql


def test_reject_into_variable():
    '''SELECT 1 INTO @a 根节点是 Select 但语义是赋值，只看类型判断不出来。'''

    report = validate("SELECT 1 INTO @a")

    assert not report.passed
    assert report.checks[-1] == "readonly_only"


def test_reject_into_outfile():
    '''SELECT ... INTO OUTFILE 能往服务器磁盘写文件，属于导出，必须拒。'''

    assert not validate("SELECT * FROM dim_user INTO OUTFILE '/tmp/a.csv'").passed


def test_reject_locking_read():
    '''FOR UPDATE 和 LOCK IN SHARE MODE 会加锁，只读账号跑起来也可能阻塞业务。'''

    assert not validate("SELECT * FROM dwd_order_item FOR UPDATE").passed
    assert not validate("SELECT * FROM dwd_order_item LOCK IN SHARE MODE").passed


def test_reject_write_inside_subquery():
    '''写操作藏在子查询里也要扫出来，只看根节点会漏。'''

    assert not validate("SELECT * FROM (DELETE FROM dwd_order_item) AS t").passed


def test_accept_plain_select():
    '''最普通的业务查询必须放行，否则整个链路都跑不动。'''

    report = validate(
        "SELECT f.channel, SUM(f.gmv) FROM dwd_order_item f "
        "WHERE f.order_status = 'paid' GROUP BY f.channel"
    )

    assert report.passed


def test_accept_semicolon_inside_string():
    '''字符串字面量里的分号不能当语句分隔符，这正是老的 _guard 误伤的地方。'''

    assert validate("SELECT 'a;b' AS v").passed


def test_accept_comment_with_semicolon():
    '''注释里带分号同样不能被当成多语句。'''

    assert validate("SELECT 1 /* 这里写 a;b */").passed


def test_accept_with_cte():
    '''CTE 的根节点不是 Select，不带白名单会把合法的 WITH 查询误杀。'''

    assert validate("WITH t AS (SELECT 1 AS a) SELECT * FROM t").passed


def test_accept_parenthesized_union():
    '''括号 UNION 的根是 Subquery，同样属于合法查询。'''

    assert validate("(SELECT 1) UNION (SELECT 2)").passed


def test_accept_trailing_semicolon():
    '''结尾多一个分号是常见写法，不能因为这个就判成多语句。'''

    assert validate("SELECT COUNT(*) FROM dwd_order_item;").passed


def test_pass_report_lists_all_checks():
    '''通过时要报出走过的两道检查，且不留下拒绝原因，方便上层直接展示。'''

    report = validate("SELECT 1")

    assert report.passed
    assert report.checks == ("sqlglot_parse", "readonly_only")
    assert report.reason == ""


def test_reject_report_names_failing_check():
    '''拒绝时 checks 要指到具体卡在哪一道，不要笼统给一句"校验失败"。'''

    report = validate("DELETE FROM dwd_order_item")

    assert report.checks == ("sqlglot_parse", "readonly_only")
    assert "Delete" in report.reason


def test_validate_never_raises():
    '''任何输入都只返回报告，不向上抛异常，路由层才不会变成 500。'''

    for sql in ("", ";", ";;", "SELECT", "1", "-- 只有注释", "😀", "SELECT " + "a" * 5000):
        report = validate(sql)
        assert isinstance(report.passed, bool)


TABLES = {"dim_date", "dim_product", "dim_user", "dwd_order_item"}

COLUMNS = {
    "date_key", "full_date", "year_num", "quarter_num", "month_num", "yyyy_mm",
    "day_of_week", "is_weekend",
    "product_key", "product_name", "category", "sub_category", "list_price",
    "user_key", "user_name", "register_date", "register_channel", "province",
    "city", "region",
    "item_id", "order_no", "channel", "quantity", "unit_price", "discount_amt",
    "gmv", "order_status", "created_at",
}


def test_reject_unknown_table():
    '''模型最容易犯的错：编一张听起来很像的表（dim_orders），必须拦在表白名单。'''

    report = validate("SELECT SUM(amount) FROM dim_orders", TABLES, COLUMNS)

    assert not report.passed
    assert report.checks[-1] == "table_whitelist"
    assert "dim_orders" in report.reason


def test_reject_unknown_table_in_join():
    '''join 里夹带幻觉表不能只看 FROM 那一张，要扫整棵树的 Table 节点。'''

    sql = (
        "SELECT u.region, SUM(f.gmv) FROM dwd_order_item f "
        "JOIN dim_customer c ON c.user_key = f.user_key GROUP BY u.region"
    )

    report = validate(sql, TABLES, COLUMNS)

    assert not report.passed
    assert "dim_customer" in report.reason


def test_reject_unknown_table_in_subquery():
    '''子查询里的幻觉表同样要扫出来，只看主查询会漏。'''

    report = validate("SELECT COUNT(*) FROM (SELECT * FROM fact_sales) t", TABLES, COLUMNS)

    assert not report.passed
    assert report.checks[-1] == "table_whitelist"


def test_reject_unknown_column():
    '''dim_user 没有 age，问"用户年龄"时模型爱编这个字段。'''

    report = validate("SELECT age FROM dim_user", TABLES, COLUMNS)

    assert not report.passed
    assert report.checks[-1] == "column_whitelist"
    assert "age" in report.reason


def test_reject_unknown_column_with_prefix():
    '''带表别名的幻觉字段（u.salary）也要认出列名本身是假的。'''

    report = validate("SELECT u.salary FROM dim_user u", TABLES, COLUMNS)

    assert not report.passed
    assert "salary" in report.reason


def test_reject_unknown_column_in_aggregate():
    '''包在聚合函数里的幻觉字段同样要拦，SUM(profit) 不会被当成函数名放过。'''

    report = validate("SELECT SUM(profit) FROM dwd_order_item", TABLES, COLUMNS)

    assert not report.passed
    assert report.checks[-1] == "column_whitelist"


def test_accept_real_tables_and_columns():
    '''四张真实表、真实字段的典型 join 查询必须放行，不能把正常问数也拦住。'''

    sql = (
        "SELECT f.channel, SUM(f.gmv) AS gmv FROM dwd_order_item f "
        "JOIN dim_date d ON d.date_key = f.date_key "
        "WHERE d.yyyy_mm = '2026-10' AND f.order_status = 'paid' GROUP BY f.channel"
    )

    report = validate(sql, TABLES, COLUMNS)

    assert report.passed
    assert report.checks == ("sqlglot_parse", "readonly_only", "table_whitelist", "column_whitelist")


def test_accept_alias_and_cte_names():
    '''SELECT 起的别名、CTE 的临时表名、CTE 输出列都不是物理表和物理列，不能误伤。'''

    sql = (
        "WITH t AS (SELECT user_key, SUM(gmv) AS s FROM dwd_order_item GROUP BY user_key) "
        "SELECT u.region, SUM(t.s) AS total FROM t "
        "JOIN dim_user u ON u.user_key = t.user_key GROUP BY u.region "
        "ORDER BY total DESC"
    )

    assert validate(sql, TABLES, COLUMNS).passed


def test_whitelist_skipped_when_none():
    '''不传白名单时只跑前两道，保证老调用方（只传 sql）行为完全不变。'''

    report = validate("SELECT SUM(amount) FROM dim_orders")

    assert report.passed
    assert report.checks == ("sqlglot_parse", "readonly_only")


SQL = "SELECT COUNT(*) FROM dwd_order_item a JOIN dwd_order_item b ON 1=1"

FULL_SCAN = [{"table": "a", "type": "index", "rows": 69547, "filtered": 100.0},
             {"table": "b", "type": "index", "rows": 69547, "filtered": 100.0}]

FILTERED = [{"table": "d", "type": "ALL", "rows": 1042, "filtered": 10.0},
            {"table": "f", "type": "ref", "rows": 72, "filtered": 10.0}]


def test_reject_cartesian_plan():
    '''两张 7 万行表无条件 join，估算 48 亿行，必须在执行前拦住。'''

    report = validate(SQL, explain=lambda _: FULL_SCAN)

    assert not report.passed
    assert report.checks[-1] == "cost_limit"


def test_accept_plan_within_limit():
    '''日期维表驱动事实表的正常 join，估算几百行，必须放行。'''

    report = validate(SQL, explain=lambda _: FILTERED)

    assert report.passed
    assert report.checks[-1] == "cost_limit"


def test_cost_skipped_when_explain_none():
    '''不传 explain 就不做代价检查，老调用方的 checks 里不该凭空多一道。'''

    report = validate(SQL)

    assert report.passed
    assert "cost_limit" not in report.checks


def test_cost_skipped_when_explain_returns_empty():
    '''EXPLAIN 返回空（拿不到计划）时这道跳过，不能因为计划为空就判成代价超标。'''

    report = validate(SQL, explain=lambda _: [])

    assert report.passed
    assert "cost_limit" not in report.checks


def test_cost_fails_open_when_explain_raises():
    '''EXPLAIN 自己报错时放行：安全由只读和白名单兜底，不该拒掉用户的正常问题。'''

    def boom(_: str):
        raise RuntimeError("optimizer 挂了")

    report = validate(SQL, explain=boom)

    assert report.passed
    assert "cost_limit" not in report.checks


def test_cost_respects_filtered():
    '''同样两张 7 万行表，带强过滤条件时中间结果很小，不能被当成笛卡尔积误杀。'''

    narrow = [{"table": "a", "type": "ref", "rows": 69547, "filtered": 0.01},
              {"table": "b", "type": "ref", "rows": 69547, "filtered": 0.01}]

    assert validate(SQL, explain=lambda _: narrow).passed


def test_cost_reason_mentions_estimate():
    '''拒绝原因要带出估算行数与上限，不然用户没法判断是阈值定低了还是 SQL 真的差。'''

    report = validate(SQL, explain=lambda _: FULL_SCAN)

    assert "查询代价过高" in report.reason
    assert "4,836,785,209" in report.reason
    assert "1,000,000" in report.reason


def test_cost_threshold_is_tunable():
    '''阈值要能从外面调，换更小的库或更严的 SLA 时不用改代码。'''

    assert not validate(SQL, explain=lambda _: FILTERED, max_scan_rows=10).passed
    assert validate(SQL, explain=lambda _: FILTERED, max_scan_rows=10_000).passed

