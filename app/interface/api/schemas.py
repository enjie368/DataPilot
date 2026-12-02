'''对外 HTTP 契约：请求与响应模型，只做形状校验，不含业务判断。'''

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

from app.domain.models import AskAnswer


class UserIn(BaseModel):
    '''提问人身份，仅用于埋点；可见范围以 token 为准，这里不留 dept。'''

    id: str = ""


class FeedbackRequest(BaseModel):
    '''对某一次问数的反馈：1 赞 / -1 踩 / 0 撤销。'''

    trace_id: str = Field(min_length=1, max_length=40)
    feedback: Literal[-1, 0, 1]


class FeedbackResponse(BaseModel):
    '''反馈是否落库；未命中说明这条问数不存在或不属于你。'''

    trace_id: str
    feedback: int
    updated: bool = True


class AskRequest(BaseModel):
    '''一次问数的入参，只有 question 必填。'''

    question: str = Field(min_length=1, max_length=500)
    session_id: str | None = None
    datasource_id: str = "ds_ecom"
    user: UserIn = Field(default_factory=UserIn)


class ValidationOut(BaseModel):
    '''校验与执行的结论，passed 为假时前端只看 reason。'''

    passed: bool = True
    checks: list[str] = Field(default_factory=list)
    retry_count: int = 0
    reason: str = ""


class ResultOut(BaseModel):
    '''结果表，失败时 error 非空、行列皆空。'''

    columns: list[str] = Field(default_factory=list)
    rows: list[list[Any]] = Field(default_factory=list)
    row_count: int = 0
    truncated: bool = False
    error: str = ""


class MetricsOut(BaseModel):
    '''耗时与 token 消耗，成本留给 W6 按当时价目表算。'''

    latency_ms: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cost_cny: float = 0.0


class AskResponse(BaseModel):
    '''一次问数的响应，字段照总规 2.1，chart 与 citations 先占位。'''

    trace_id: str
    status: Literal["ok", "need_clarify", "rejected"]
    sql: str = ""
    validation: ValidationOut
    result: ResultOut | None = None
    chart: dict[str, Any] | None = None
    answer: str = ""
    citations: list[dict[str, Any]] = Field(default_factory=list)
    clarify: dict[str, Any] | None = None
    metrics: MetricsOut

    @classmethod
    def from_answer(cls, answer: AskAnswer) -> "AskResponse":
        '''把用例的 dataclass 结果翻成响应模型，字段逐个显式映射。'''

        return cls(
            trace_id=answer.trace_id,
            status=answer.status,
            sql=answer.sql,
            validation=ValidationOut(
                passed=answer.validation.passed,
                checks=list(answer.validation.checks),
                retry_count=answer.validation.retry_count,
                reason=answer.validation.reason,
            ),
            result=ResultOut(
                columns=list(answer.result.columns),
                rows=[list(row) for row in answer.result.rows],
                row_count=answer.result.row_count,
                truncated=answer.result.truncated,
                error=answer.result.error,
            ),
            chart=answer.chart,
            answer=answer.answer,
            citations=list(answer.citations),
            clarify=answer.clarify,
            metrics=MetricsOut(
                latency_ms=answer.metrics.latency_ms,
                prompt_tokens=answer.metrics.prompt_tokens,
                completion_tokens=answer.metrics.completion_tokens,
                cost_cny=answer.metrics.cost_cny,
            ),
        )
