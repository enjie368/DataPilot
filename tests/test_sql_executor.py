'''执行器单测：注入假连接，零真实数据库。'''

from __future__ import annotations

import pymysql
import pytest

from app.domain.models import QueryResult
from app.infrastructure.sql_executor import MySqlExecutor
from config.settings import Settings


class FakeCursor:
    '''假游标：记录执行过的 SQL，按预设返回行或抛错。'''

    def __init__(self, rows: list[tuple] | None = None, columns: list[str] | None = None,
                 error: Exception | None = None) -> None:
        '''预设结果集或要抛的异常。'''

        self.rows = rows or []
        self.columns = columns or []
        self.error = error
        self.executed: list[str] = []

    @property
    def description(self):
        '''列描述，形状照 PyMySQL：每列一个元组。'''

        return [(name,) for name in self.columns]

    def execute(self, sql: str, args=None) -> None:
        '''记下 SQL；只有业务语句才触发预设异常。'''

        self.executed.append(sql)
        if self.error is not None and "MAX_EXECUTION_TIME" not in sql:
            raise self.error

    def fetchmany(self, size: int) -> list[tuple]:
        '''按上限返回行。'''

        return self.rows[:size]

    def __enter__(self):
        '''支持 with 写法。'''

        return self

    def __exit__(self, *exc_info) -> None:
        '''退出 with 时不吞异常。'''

        return None


class FakeConnection:
    '''假连接：发同一个假游标，并记下是否被关闭。'''

    def __init__(self, cursor: FakeCursor) -> None:
        '''绑一个假游标。'''

        self._cursor = cursor
        self.closed = False

    def cursor(self) -> FakeCursor:
        '''把假游标交出去。'''

        return self._cursor

    def thread_id(self) -> int:
        '''假装自己是 42 号连接。'''

        return 42

    def close(self) -> None:
        '''标记已关闭。'''

        self.closed = True


@pytest.fixture
def make_executor(monkeypatch):
    '''造执行器：连接工厂换成假连接，看门狗换成不启线程的桩。'''

    def _make(cursor: FakeCursor, timeout_s: int = 30, max_rows: int = 1000):
        conn = FakeConnection(cursor)
        executor = MySqlExecutor(settings=Settings(db_ro_password="x"),
                                 connect_factory=lambda **kwargs: conn,
                                 timeout_s=timeout_s, max_rows=max_rows)

        class _DummyTimer:
            def cancel(self) -> None:
                '''什么都不做。'''

        monkeypatch.setattr(executor, "_start_watchdog",
                            lambda thread_id, seconds, fired: _DummyTimer())
        return executor, conn

    return _make


def _error(code: int, message: str = "boom") -> pymysql.err.OperationalError:
    '''造一个带错误码的 MySQL 异常。'''

    return pymysql.err.OperationalError(code, message)


def test_returns_columns_and_rows(make_executor):
    '''正常查询要带出列名和行数据。'''

    executor, _ = make_executor(FakeCursor(rows=[("家电", 16)], columns=["category", "n"]))
    result = executor.run("SELECT category, COUNT(*) FROM dim_product GROUP BY category")
    assert result.ok
    assert result.columns == ["category", "n"]
    assert result.rows == [["家电", 16]]
    assert result.row_count == 1


def test_sets_session_timeout_first(make_executor):
    '''必须先把服务端超时设上，再跑业务 SQL。'''

    cursor = FakeCursor(rows=[(1,)], columns=["x"])
    executor, _ = make_executor(cursor, timeout_s=7)
    executor.run("SELECT 1")
    assert cursor.executed[0] == "SET SESSION MAX_EXECUTION_TIME = 7000"
    assert cursor.executed[1] == "SELECT 1"


def test_rows_over_cap_mark_truncated(make_executor):
    '''超过上限要打 truncated，且只留上限条。'''

    executor, _ = make_executor(FakeCursor(rows=[(1,), (2,), (3,)], columns=["x"]), max_rows=2)
    result = executor.run("SELECT 1")
    assert result.truncated is True
    assert result.row_count == 2


def test_rows_at_cap_not_truncated(make_executor):
    '''正好等于上限不算截断。'''

    executor, _ = make_executor(FakeCursor(rows=[(1,), (2,)], columns=["x"]), max_rows=2)
    assert executor.run("SELECT 1").truncated is False


def test_insert_rejected(make_executor):
    '''写语句直接拒绝，不连库。'''

    executor, conn = make_executor(FakeCursor())
    with pytest.raises(ValueError):
        executor.run("INSERT INTO dwd_order_item VALUES (1)")
    assert conn.closed is False


def test_multiple_statements_rejected(make_executor):
    '''一次只许一条语句。'''

    executor, _ = make_executor(FakeCursor())
    with pytest.raises(ValueError):
        executor.run("SELECT 1; DROP TABLE dwd_order_item")


def test_empty_sql_rejected(make_executor):
    '''空 SQL 直接拒。'''

    executor, _ = make_executor(FakeCursor())
    with pytest.raises(ValueError):
        executor.run("   ")


def test_trailing_semicolon_allowed(make_executor):
    '''末尾分号是合法的，不该被当成多条语句。'''

    cursor = FakeCursor(rows=[(1,)], columns=["x"])
    executor, _ = make_executor(cursor)
    executor.run("SELECT 1;")
    assert cursor.executed[1] == "SELECT 1"


def test_timeout_errno_mapped(make_executor):
    '''3024（服务端超时）要翻成看得懂的话。'''

    executor, _ = make_executor(FakeCursor(error=_error(3024, "max execution time")))
    result = executor.run("SELECT SLEEP(60)", timeout_s=2)
    assert result.ok is False
    assert "2s" in result.error and "中断" in result.error


def test_killed_errno_mapped(make_executor):
    '''1317（被 KILL）同样算超时。'''

    executor, _ = make_executor(FakeCursor(error=_error(1317, "interrupted")))
    assert "中断" in executor.run("SELECT SLEEP(60)").error


def test_lost_connection_mapped(make_executor):
    '''2013（连接断开）算超时的另一种表现。'''

    executor, _ = make_executor(FakeCursor(error=_error(2013, "Lost connection")))
    assert "断开" in executor.run("SELECT 1").error


def test_other_error_keeps_message(make_executor):
    '''普通 SQL 错误要保留原始报错，别一律说超时。'''

    executor, _ = make_executor(FakeCursor(error=_error(1146, "Table 'x' doesn't exist")))
    result = executor.run("SELECT * FROM x")
    assert "1146" in result.error
    assert "doesn't exist" in result.error


def test_connection_closed_on_error(make_executor):
    '''出错也要把连接关掉，不能泄漏。'''

    executor, conn = make_executor(FakeCursor(error=_error(1146, "boom")))
    executor.run("SELECT * FROM x")
    assert conn.closed is True


def test_elapsed_ms_recorded(make_executor):
    '''耗时字段要有值且非负。'''

    executor, _ = make_executor(FakeCursor(rows=[(1,)], columns=["x"]))
    assert executor.run("SELECT 1").elapsed_ms >= 0


def test_kill_query_sends_kill_statement(make_executor):
    '''看门狗动作用的是 KILL QUERY + 连接号。'''

    cursor = FakeCursor()
    executor, _ = make_executor(cursor)
    executor._kill_query(42)
    assert cursor.executed[-1] == "KILL QUERY %s"


def test_failure_result_has_empty_table(make_executor):
    '''失败结果的列和行必须是空表，不能留半截数据。'''

    executor, _ = make_executor(FakeCursor(error=_error(1146, "boom")))
    result = executor.run("SELECT * FROM x")
    assert isinstance(result, QueryResult)
    assert result.columns == [] and result.rows == [] and result.row_count == 0
