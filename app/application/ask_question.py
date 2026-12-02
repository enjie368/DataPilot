'''问数用例：生成 SQL → 执行 → 组装成一次完整回答。'''

from __future__ import annotations

import logging
import time
from typing import Any
from uuid import uuid4

from app.application.generate_sql import GenerateSql
from app.domain.models import (AskAnswer, QueryMetrics, QueryResult, QueryTrace,
                               STATUS_OK, STATUS_REJECTED, SqlCandidate,
                               STATUS_CLARIFY, ValidationReport)
from app.domain.ports import SqlExecutor,TraceRepository
from app.application.memory import ConversationMemory
from app.application.clarify import ask_for, missing_slots
from app.application.permissions import (AccessDenied, allows, inject_scope,
                                         mentioned_regions, resolve_scope)


logger = logging.getLogger(__name__)

ERROR_PREFIX = "SQL 执行失败（"
SQL_HINTS = ("SELECT", "WITH", "INSERT", "UPDATE", "DELETE", "REPLACE",
             "CREATE", "DROP", "ALTER", "TRUNCATE", "SHOW", "DESCRIBE", "EXPLAIN")

PRICE_IN_PER_M = 2.0
PRICE_OUT_PER_M = 8.0

def friendly_error(error: str) -> str:
    '''把执行器原文压成一句只带错误码的话，库名表名一律不出网。'''

    if not error.startswith(ERROR_PREFIX):
        return error
    code, sep, _ = error[len(ERROR_PREFIX):].partition("）")
    if not sep:
        return "查询执行失败"
    return f"查询执行失败（{code}）"


class AskQuestion:
    '''一次问数的编排：只做组装，不写业务判断也不碰 IO。'''

    def __init__(self, generate_sql: GenerateSql, executor: SqlExecutor,
                 trace_repo: TraceRepository | None = None,
                 memory: ConversationMemory | None = None,
                 price_in: float = PRICE_IN_PER_M,
                 price_out: float = PRICE_OUT_PER_M
                 ) -> None:
        '''注入生成与执行两个已有能力，两者都可替换所以测试能全用 Fake。'''

        self._generate_sql = generate_sql
        self._executor = executor
        self._trace_repo = trace_repo
        self._memory = memory
        self._price_in = price_in
        self._price_out = price_out

    def execute(self, question: str, session_id: str = "", dept: str = "",user_id: str = "") -> AskAnswer:
        '''问题进，SQL 与结果表出；无论成败都写一行埋点。'''

        regions = resolve_scope(dept)
        if not allows(regions, question):
            answer = self._denied(regions, question)
            self._record(question, answer,user_id)
            return answer
        history = self._memory.messages(session_id) if self._memory else []
        slots = missing_slots(question, has_history=bool(history))
        if slots:
            answer = self._clarify_answer(ask_for(slots))
            self._record(question, answer,user_id)
            return answer
        answer = self._run(question, history,regions)
        self._record(question, answer,user_id)
        self._remember(session_id, question, answer)
        return answer

    def _run(self, question: str, history: list[dict[str, str]],
             regions: tuple[str, ...]) -> AskAnswer:
        '''生成 SQL 并执行，失败不抛异常，标成 rejected 返回。'''

        trace_id = f"tr_{uuid4().hex[:12]}"
        started = time.perf_counter()
        candidate = self._generate_sql.generate(question, history=history)
        if not any(hint in (candidate.sql or "").upper() for hint in SQL_HINTS):
            return self._rejected(trace_id, candidate,
                                  "这个问题数据库回答不了", started)
        try:
            scoped, touched = inject_scope(candidate.sql, regions)
        except AccessDenied as exc:
            return self._rejected(trace_id, candidate, exc.reason, started)
        try:
            result = self._executor.run(scoped)
        except ValueError as exc:
            return self._rejected(trace_id, candidate, str(exc), started)
        if not result.ok:
            return self._rejected(trace_id, candidate, result.error, started, result)
        if touched:
            logger.info("trace_id=%s 行级权限已注入 region=%s", trace_id, ",".join(regions))
        return AskAnswer(
            trace_id=trace_id,
            status=STATUS_OK,
            sql=scoped,
            validation=ValidationReport(),
            result=result,
            metrics=self._metrics(candidate, started),
        )

    def _clarify_answer(self, need: dict[str, Any]) -> AskAnswer:
        '''反问也是一次回答：给状态和问句，不跑 SQL、不记会话。'''

        return AskAnswer(
            trace_id=f"tr_{uuid4().hex[:12]}",
            status=STATUS_CLARIFY,
            sql="",
            validation=ValidationReport(),
            result=QueryResult(),
            metrics=QueryMetrics(),
            clarify=need,
        )

    def _remember(self, session_id: str, question: str, answer: AskAnswer) -> None:
        '''只记跑通的那一轮；失败的 SQL 也非空，记下来下一轮会照着错的改。'''

        if self._memory is None or answer.status == STATUS_REJECTED:
            return
        self._memory.remember(session_id, question, answer.sql)

    def _intent(self,answer: AskAnswer) -> str:
        '''埋点里标出这次是反问、越权还是正常查询，方便分开统计。'''

        if answer.status == STATUS_CLARIFY:
            return "clarify"
        if answer.status == STATUS_REJECTED and not answer.sql:
            return "denied"
        return ""

    def _record(self, question: str, answer: AskAnswer,user_id: str = "") -> None:
        '''把这次回答摊成一行埋点；没注入仓储就跳过，写失败由仓储自己吞。'''

        if self._trace_repo is None:
            return
        self._trace_repo.record(QueryTrace(
            trace_id=answer.trace_id,
            question=question,
            user_id=user_id,
            intent=self._intent(answer),
            sql=answer.sql,
            validation_passed=answer.validation.passed,
            retry_count=answer.validation.retry_count,
            exec_ok=answer.result.ok,
            row_count=answer.result.row_count,
            latency_ms=answer.metrics.latency_ms,
            prompt_tokens=answer.metrics.prompt_tokens,
            completion_tokens=answer.metrics.completion_tokens,
            cost_cny=answer.metrics.cost_cny,
            prompt_version=self._generate_sql.version,
        ))

    def _rejected(self, trace_id: str, candidate: SqlCandidate, reason: str,
                  started: float, result: QueryResult | None = None) -> AskAnswer:
        '''拒绝与执行失败统一包成 rejected，对外只给脱敏后的一句话。'''

        safe = friendly_error(reason)
        logger.warning("trace_id=%s sql=%s reason=%s", trace_id, candidate.sql, reason)
        return AskAnswer(
            trace_id=trace_id,
            status=STATUS_REJECTED,
            sql=candidate.sql,
            validation=ValidationReport(passed=False, checks=(), reason=safe),
            result=self._mask(result, safe),
            metrics=self._metrics(candidate, started),
        )

    def _mask(self, result: QueryResult | None, safe: str) -> QueryResult:
        '''失败结果只换掉错误话术，耗时留着跟 metrics 对得上。'''

        if result is None:
            return QueryResult()
        return QueryResult(elapsed_ms=result.elapsed_ms, error=safe)

    def _metrics(self, candidate: SqlCandidate, started: float) -> QueryMetrics:
        '''耗时按整个用例算，token 从模型回复的 usage 里取。'''

        usage = candidate.usage or {}
        prompt_tokens = int(usage.get("prompt_tokens") or 0)
        completion_tokens = int(usage.get("completion_tokens") or 0)
        cost = (prompt_tokens * self._price_in
                + completion_tokens * self._price_out) / 1_000_000
        return QueryMetrics(
            latency_ms=int((time.perf_counter() - started) * 1000),
            prompt_tokens=int(usage.get("prompt_tokens") or 0),
            completion_tokens=int(usage.get("completion_tokens") or 0),
            cost_cny=round(cost, 6),
        )

    def _denied(self, regions: tuple[str, ...], question: str) -> AskAnswer:
        '''问题点名的区域超出可见范围，直接拒绝，一条 SQL 都不生成。'''

        named = "、".join(mentioned_regions(question))
        allowed = "、".join(regions) or "无"
        return AskAnswer(
            trace_id=f"tr_{uuid4().hex[:12]}",
            status=STATUS_REJECTED,
            sql="",
            validation=ValidationReport(
                passed=False, checks=(),
                reason=f"无权访问{named}的数据，你的可见范围是{allowed}"),
            result=QueryResult(),
            metrics=QueryMetrics(),
        )



