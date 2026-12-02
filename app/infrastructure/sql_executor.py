'''SQL 执行器：只读账号 + 服务端超时 + KILL 看门狗 + 行数上限。'''

from __future__ import annotations

import time
from threading import Timer
from typing import Any, Callable

import pymysql

from app.domain.models import QueryResult
from app.domain.ports import SqlExecutor
from config.settings import Settings, get_settings

TIMEOUT_ERRNOS = (3024, 1317)
DISCONNECT_ERRNO = 2013


class MySqlExecutor(SqlExecutor):
    '''用只读账号跑 SELECT，任何失败都翻成 QueryResult 而不是抛异常。'''

    def __init__(self, settings: Settings | None = None,
                 connect_factory: Callable[..., Any] = pymysql.connect,
                 timeout_s: int = 30, max_rows: int = 1000) -> None:
        '''注入配置与连接工厂，工厂可替换是为了单测不碰真库。'''

        self._settings = settings or get_settings()
        self._connect_factory = connect_factory
        self._timeout_s = timeout_s
        self._max_rows = max_rows
        self._allowed_prefixes = ("select", "with")

    def run(self, sql: str, timeout_s: int | None = None,
            max_rows: int | None = None) -> QueryResult:
        '''执行一条只读 SQL，超时、报错、截断都体现在返回值里。'''

        timeout = timeout_s or self._timeout_s
        limit = max_rows or self._max_rows
        statement = sql.strip().rstrip(";").strip()
        self._guard(statement)
        started = time.perf_counter()
        conn = None
        timer = None
        fired = {"done": False}
        try:
            conn = self._connect(timeout)
            with conn.cursor() as cursor:
                cursor.execute(f"SET SESSION MAX_EXECUTION_TIME = {timeout * 1000}")
                timer = self._start_watchdog(conn.thread_id(), timeout, fired)
                cursor.execute(statement)
                columns, rows, truncated = self._fetch(cursor, limit)
            if fired["done"]:
                return self._fail(f"查询超过 {timeout}s，已被中断", started)
            return QueryResult(columns=columns, rows=rows, row_count=len(rows),
                               truncated=truncated, elapsed_ms=self._elapsed(started))
        except pymysql.err.MySQLError as exc:
            return self._fail(self._explain(exc, timeout), started)
        finally:
            if timer is not None:
                timer.cancel()
            if conn is not None:
                conn.close()


    def explain(self, sql: str) -> list[dict[str, Any]]:
        '''跑一次 EXPLAIN FORMAT=TRADITIONAL，把执行计划每一步转成字典列表。'''

        statement = sql.strip().rstrip(";").strip()
        self._guard(statement)
        conn = self._connect(5)
        try:
            with conn.cursor() as cursor:
                cursor.execute(f"EXPLAIN FORMAT=TRADITIONAL {statement}")
                columns = [item[0] for item in (cursor.description or [])]
                return [dict(zip(columns, row)) for row in cursor.fetchall()]
        finally:
            conn.close()


    def _guard(self, statement: str) -> None:
        '''粗筛语句：只放 SELECT / WITH，且不允许多条（W3 换 sqlglot 做正式校验）。'''

        if not statement:
            raise ValueError("SQL 为空")
        if not statement.lower().startswith(self._allowed_prefixes):
            raise ValueError("只允许 SELECT / WITH 查询")
        if ";" in statement:
            raise ValueError("不允许多条语句")

    def _connect(self, timeout_s: int) -> Any:
        '''按只读账号建连接，read_timeout 比业务超时多留 5 秒兜 socket。'''

        return self._connect_factory(
            host=self._settings.db_host,
            port=self._settings.db_port,
            user=self._settings.db_ro_user,
            password=self._settings.db_ro_password.get_secret_value(),
            database=self._settings.db_name,
            charset="utf8mb4",
            connect_timeout=5,
            read_timeout=timeout_s + 5,
            autocommit=True,
        )

    def _kill_query(self, thread_id: int) -> None:
        '''用独立连接发 KILL QUERY，杀不掉也不抛（主查询自己会超时收场）。'''

        try:
            conn = self._connect(5)
            try:
                with conn.cursor() as cursor:
                    cursor.execute("KILL QUERY %s", (thread_id,))
            finally:
                conn.close()
        except pymysql.err.MySQLError:
            pass

    def _start_watchdog(self, thread_id: int, timeout_s: int, fired: dict) -> Timer:
        '''起定时器，到点标记超时并杀掉那条查询。'''

        def _kill() -> None:
            fired["done"] = True
            self._kill_query(thread_id)

        timer = Timer(timeout_s, _kill)
        timer.daemon = True
        timer.start()
        return timer

    def _fetch(self, cursor: Any, max_rows: int) -> tuple[list[str], list[list[Any]], bool]:
        '''多取一行判断截断，返回列名、数据、截断标记。'''

        columns = [item[0] for item in (cursor.description or [])]
        raw = cursor.fetchmany(max_rows + 1)
        truncated = len(raw) > max_rows
        rows = [list(row) for row in raw[:max_rows]]
        return columns, rows, truncated

    def _explain(self, exc: Exception, timeout_s: int) -> str:
        '''把 MySQL 错误码翻成一句话，超时类统一措辞。'''

        code = exc.args[0] if exc.args else 0
        if code in TIMEOUT_ERRNOS:
            return f"查询超过 {timeout_s}s，已被中断"
        if code == DISCONNECT_ERRNO:
            return f"查询超过 {timeout_s}s，连接已断开"
        detail = exc.args[1] if len(exc.args) > 1 else str(exc)
        return f"SQL 执行失败（{code}）：{detail}"

    def _fail(self, message: str, started: float) -> QueryResult:
        '''构造失败结果，行列留空只带原因和耗时。'''

        return QueryResult(elapsed_ms=self._elapsed(started), error=message)

    @staticmethod
    def _elapsed(started: float) -> int:
        '''从起点到现在的毫秒数。'''

        return int((time.perf_counter() - started) * 1000)
