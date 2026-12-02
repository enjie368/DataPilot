'''领域数据模型：纯 dataclass，不 import 本项目任何模块。'''

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class Document:
    '''一份待入库或已入库的文档及其处理状态。'''

    doc_id: str
    filename: str
    kb: str
    status: str = "uploaded"
    chunk_count: int = 0
    created_at: str = ""
    error: str = ""


@dataclass(frozen=True)
class Chunk:
    '''切好的一段正文，带它属于哪份文档、是第几段。'''

    doc_id: str
    chunk_index: int
    text: str

    @property
    def uid(self) -> str:
        '''向量库里的稳定 id：文档 id 加段号，重跑覆盖同一条。'''
        return f"{self.doc_id}:{self.chunk_index}"


@dataclass(frozen=True)
class RetrievedChunk:
    '''检索命中的一段，附带相似度分数和来源信息。'''

    text: str
    score: float
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class LlmResponse:
    '''模型一次回复的正文、工具调用和 token 用量。'''

    content: str
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    usage: dict[str, Any] = field(default_factory=dict)


@dataclass
class QueryResult:
    '''一次查询的结果表；失败时 error 非空，其余字段为空。'''

    columns: list[str] = field(default_factory=list)
    rows: list[list[Any]] = field(default_factory=list)
    row_count: int = 0
    truncated: bool = False
    elapsed_ms: int = 0
    error: str = ""

    @property
    def ok(self) -> bool:
        '''有没有出错，调用方读这个就够。'''

        return not self.error


STATUS_OK = "ok"
STATUS_CLARIFY = "need_clarify"
STATUS_REJECTED = "rejected"


@dataclass(frozen=True)
class SqlCandidate:
    '''生成阶段的产物：剥干净的 SQL 加这一次调用的 token 用量。'''

    sql: str
    usage: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ValidationReport:
    '''校验与执行阶段的结论，passed 为假时 reason 说明卡在哪。'''

    passed: bool = True
    checks: tuple[str, ...] = ("readonly_only",)
    retry_count: int = 0
    reason: str = ""


@dataclass(frozen=True)
class QueryMetrics:
    '''一次问数的耗时与 token 消耗，用于成本核算。'''

    latency_ms: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cost_cny: float = 0.0


@dataclass(frozen=True)
class QueryTrace:
    '''一次问数落库所需的全部字段，字段与 query_trace 表一一对应。'''

    trace_id: str
    question: str
    session_id: str = ""
    user_id: str = ""
    intent: str = ""
    recalled_tables: tuple[str, ...] = ()
    sql: str = ""
    validation_passed: bool = False
    retry_count: int = 0
    exec_ok: bool = False
    row_count: int = 0
    latency_ms: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cost_cny: float = 0.0
    prompt_version: str = ""
    feedback: int = 0


@dataclass(frozen=True)
class AskAnswer:
    '''一次问数的完整结果，字段与 POST /api/v1/ask 的响应一一对应。'''

    trace_id: str
    status: str
    sql: str
    validation: ValidationReport
    result: QueryResult
    metrics: QueryMetrics
    chart: dict[str, Any] | None = None
    answer: str = ""
    citations: tuple[dict[str, Any], ...] = ()
    clarify: dict[str, Any] | None = None
