'''MySQL 实现：query_trace 埋点表，只写不读。'''

from __future__ import annotations

import json
import logging
from typing import Any, Callable

import pymysql

from app.domain.models import QueryTrace
from app.domain.ports import TraceRepository
from config.settings import Settings, get_settings

logger = logging.getLogger(__name__)

INSERT = '''
INSERT INTO query_trace (
    trace_id, session_id, user_id, question, intent, recalled_tables, sql_final,
    validation_passed, retry_count, exec_ok, row_count, latency_ms,
    prompt_tokens, completion_tokens, cost_cny, prompt_version, feedback
) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
'''

UPDATE_FEEDBACK = '''
UPDATE query_trace SET feedback = %s
WHERE trace_id = %s AND (user_id IS NULL OR user_id = %s)
'''


class MySqlTraceRepository(TraceRepository):
    '''埋点写 MySQL：写失败只打一条日志，绝不影响问数主流程。'''

    def __init__(self, settings: Settings | None = None,
                 connect_factory: Callable[..., Any] = pymysql.connect) -> None:
        '''注入配置与连接工厂，工厂可替换是为了单测不碰真库。'''

        self._settings = settings or get_settings()
        self._connect_factory = connect_factory

    def record(self, trace: QueryTrace) -> None:
        '''写一行埋点；任何异常都在这里吞掉，调用方不必 try。'''

        try:
            conn = self._connect()
            try:
                with conn.cursor() as cursor:
                    cursor.execute(INSERT, self._params(trace))
            finally:
                conn.close()
        except Exception as exc:
            logger.warning("埋点写入失败 trace_id=%s err=%s", trace.trace_id, exc)

    def set_feedback(self, trace_id: str, feedback: int,
                     user_id: str = "") -> bool:
        '''只改 feedback 一列，命中与否看 rowcount；连不上库按未命中处理。'''

        try:
            conn = self._connect()
            try:
                with conn.cursor() as cursor:
                    rowcount = cursor.execute(UPDATE_FEEDBACK,
                                              (feedback, trace_id, user_id))
            finally:
                conn.close()
        except Exception as exc:
            logger.warning("反馈写入失败 trace_id=%s err=%s", trace_id, exc)
            return False
        return bool(rowcount)


    def _params(self, trace: QueryTrace) -> tuple[Any, ...]:
        '''按 INSERT 占位符顺序拼参数，JSON 字段先转成字符串，空 session 拿 trace_id 顶。'''

        return (
            trace.trace_id,
            trace.session_id or trace.trace_id,
            trace.user_id or None,
            trace.question,
            trace.intent or None,
            json.dumps(list(trace.recalled_tables), ensure_ascii=False),
            trace.sql or None,
            int(trace.validation_passed),
            trace.retry_count,
            int(trace.exec_ok),
            trace.row_count,
            trace.latency_ms,
            trace.prompt_tokens,
            trace.completion_tokens,
            trace.cost_cny,
            trace.prompt_version,
            trace.feedback,
        )

    def _connect(self) -> Any:
        '''用写账号连库：埋点是全项目唯一需要 INSERT 的路径。'''

        return self._connect_factory(
            host=self._settings.db_host,
            port=self._settings.db_port,
            user=self._settings.db_user,
            password=self._settings.db_password.get_secret_value(),
            database=self._settings.db_name,
            charset="utf8mb4",
            connect_timeout=5,
            autocommit=True,
        )
