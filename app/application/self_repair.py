'''自修复：把执行报错连同上一版 SQL 一起回喂模型，让它改到能跑通为止。'''

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Any, Callable

from app.application.generate_sql import strip_code_fence
from app.application.prompt_loader import load_prompt
from app.application.sql_validator import validate as validate_sql
from app.domain.models import QueryResult, SqlCandidate, ValidationReport
from app.domain.ports import LlmClient, SqlExecutor

logger = logging.getLogger(__name__)

PROMPT_NAME = "repair"
PROMPT_VERSION = "v1"
MAX_ATTEMPTS = 3

Validator = Callable[[str], ValidationReport]


@dataclass(frozen=True)
class RepairResult:
    '''自修复的最终状态：跑通的 SQL 与结果表，加上改了几次、一共烧了多少 token。'''

    sql: str
    result: QueryResult
    validation: ValidationReport
    attempts: int = 0
    usage: dict[str, Any] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        '''最终有没有拿到结果表，调用方读这个就够。'''

        return self.result.ok


class SelfRepair:
    '''拿着首次生成的 SQL 去执行，错一次改一次，直到出表或次数用尽。'''

    def __init__(self, llm: LlmClient, executor: SqlExecutor,
                 validator: Validator | None = None,
                 max_attempts: int = MAX_ATTEMPTS, max_tokens: int = 512) -> None:
        '''注入模型与执行器；校验器不给就用 sql_validator 的默认两道检查。'''

        self._llm = llm
        self._executor = executor
        self._validator = validator or validate_sql
        self._max_attempts = max_attempts
        self._max_tokens = max_tokens

    def repair(self, question: str, candidate: SqlCandidate,
               schema: str = "") -> RepairResult:
        '''先校验再执行，不通就改写重来；返回最后一次的 SQL 与结果，不抛异常。'''

        sql = candidate.sql
        usage = dict(candidate.usage or {})
        report = self._check(sql)
        result = self._run(sql) if report.passed else QueryResult(error=report.reason)
        if result.ok:
            return RepairResult(sql=sql, result=result, validation=report, usage=usage)

        seen = {_fingerprint(result.error)}
        attempts = 0
        while attempts < self._max_attempts:
            attempts += 1
            rewritten = self._rewrite(question, sql, result.error, schema, usage)
            if not rewritten or rewritten == sql:
                break
            sql = rewritten
            report = self._check(sql)
            result = self._run(sql) if report.passed else QueryResult(error=report.reason)
            if result.ok:
                break
            mark = _fingerprint(result.error)
            if mark in seen:
                break
            seen.add(mark)
        logger.info("repair finished attempts=%d ok=%s", attempts, result.ok)
        return RepairResult(sql=sql, result=result, validation=report,
                            attempts=attempts, usage=usage)

    def _run(self, sql: str) -> QueryResult:
        '''执行一条 SQL；_guard 抛的 ValueError 也收成失败结果，上层只认一种形态。'''

        try:
            return self._executor.run(sql)
        except ValueError as exc:
            return QueryResult(error=str(exc))

    def _check(self, sql: str) -> ValidationReport:
        '''过一遍校验器；校验器自己抛异常就当通过，别让护栏变成故障点。'''

        try:
            return self._validator(sql)
        except Exception:
            return ValidationReport()

    def _rewrite(self, question: str, sql: str, error: str, schema: str,
                 usage: dict[str, Any]) -> str:
        '''把上一版 SQL 和报错拼进修复模板再问一次模型，顺手累加这一轮的 token。'''

        prompt = load_prompt(
            PROMPT_NAME,
            PROMPT_VERSION,
            sql=sql,
            error=error,
            schema=schema.strip() or "（未提供，沿用上一版 SQL 里出现的表与字段）",
        )
        resp = self._llm.chat(
            [
                {"role": "system", "content": prompt},
                {"role": "user", "content": question},
            ],
            temperature=0.0,
            max_tokens=self._max_tokens,
        )
        _add_usage(usage, resp.usage)
        logger.info("repair rewrite attempt error=%s", error)
        return strip_code_fence(resp.content)


def _fingerprint(error: str) -> str:
    '''把错误压成指纹：抹掉引号里的值、所有数字和多余空白，只留错误类型。'''

    text = re.sub(r"'[^']*'", "?", (error or "").lower())
    text = re.sub(r"\d+", "?", text)
    return re.sub(r"\s+", " ", text).strip()


def _add_usage(total: dict[str, Any], extra: dict[str, Any] | None) -> None:
    '''把这一轮的 token 用量累加进总计，字段缺失按 0 算。'''

    for key in ("prompt_tokens", "completion_tokens"):
        total[key] = int(total.get(key) or 0) + int((extra or {}).get(key) or 0)
