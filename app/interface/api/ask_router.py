'''问数接口：一条 HTTP 请求走完 生成 SQL → 只读执行 → 返回结果表。'''

from __future__ import annotations

import sys
import time
from functools import lru_cache
from pathlib import Path
from uuid import uuid4

ROOT_DIR = Path(__file__).resolve().parents[3]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from fastapi import APIRouter, Depends, HTTPException

from app.application.ask_knowledge import KB_DOCS, AskKnowledge, route_channel
from app.application.ask_question import (PRICE_IN_PER_M, PRICE_OUT_PER_M,
                                          AskQuestion)
from app.application.attribution import Attribution
from app.application.clarify import METRIC_WORDS
from app.application.generate_sql import GenerateSql
from app.application.memory import ConversationMemory
from app.application.permissions import allows, resolve_scope,ScopedExecutor
from app.application.react_agent import ReactAgent, ToolBox,AgentResult
from app.domain.ports import LlmClient, Retriever, SqlExecutor
from app.domain.models import (AskAnswer, QueryMetrics, QueryResult, QueryTrace,
                               STATUS_OK, STATUS_REJECTED, ValidationReport)
from app.infrastructure.chroma_store import ChromaStore
from app.infrastructure.deepseek_llm import DeepSeekLlm
from app.infrastructure.retriever import ChromaRetriever
from app.infrastructure.siliconflow_embedding import SiliconflowEmbedding
from app.infrastructure.sql_executor import MySqlExecutor
from app.infrastructure.trace_repo import MySqlTraceRepository
from app.interface.api.auth import Identity, current_identity
from app.interface.api.ratelimit import ask_limit
from app.interface.api.schemas import AskRequest, AskResponse, FeedbackRequest, FeedbackResponse


DS_DOCS = "ds_docs"
AGENT_VERSION = "agent/v1"
AGENT_MAX_STEPS = 8

WHY_WORDS = ("为什么", "为何", "为啥", "原因", "怎么回事", "怎么跌", "怎么涨", "解释一下")
POLICY_WORDS = ("制度", "政策", "规则", "报销", "流程", "审批", "申请", "标准",
                "上限", "假期", "年假", "差旅", "考勤", "入职", "离职", "社保", "住宿", "超标")

router = APIRouter(prefix="/api/v1", tags=["ask"])

@lru_cache
def get_trace_repo() -> MySqlTraceRepository:
    '''埋点仓储单例：写埋点和改反馈共用同一份配置。'''

    return MySqlTraceRepository()


@lru_cache
def get_memory() -> ConversationMemory:
    '''会话记忆单例：问数与归因两条通道必须共用同一份，否则追问串不上。'''

    return ConversationMemory()


@lru_cache
def get_ask_question() -> AskQuestion:
    '''装配一次问数要用的五个实现，整个进程只装配一次。'''

    retriever = ChromaRetriever(SiliconflowEmbedding(), ChromaStore())
    return AskQuestion(
        generate_sql=GenerateSql(DeepSeekLlm(), retriever,version="v2"),
        executor=MySqlExecutor(),
        trace_repo=get_trace_repo(),
        memory=get_memory(),
    )


@lru_cache
def get_ask_knowledge() -> AskKnowledge:
    '''装配制度通道：检索、模型、埋点三样和问数共用同一批实现。'''

    retriever = ChromaRetriever(SiliconflowEmbedding(), ChromaStore())
    return AskKnowledge(retriever=retriever, llm=DeepSeekLlm(),
                        trace_repo=get_trace_repo())

@lru_cache
def get_retriever() -> Retriever:
    '''向量检索器要打开 Chroma 持久化目录，整进程复用一份。'''

    return ChromaRetriever(SiliconflowEmbedding(), ChromaStore())


@lru_cache
def get_llm() -> LlmClient:
    '''模型客户端无状态，整进程复用一份。'''

    return DeepSeekLlm()


@lru_cache(maxsize=8)
def get_scoped_executor(regions: tuple[str, ...]) -> SqlExecutor:
    '''按可见区域缓存执行器；包装器只存一个元组，按区域各留一份就够。'''

    return ScopedExecutor(MySqlExecutor(), regions)


def get_react_agent(regions: tuple[str, ...]) -> ReactAgent:
    '''每次新建 ToolBox 与 Agent：两者都带请求内状态，跨请求共享会串数据。'''

    executor = get_scoped_executor(regions)
    toolbox = ToolBox(llm=get_llm(), retriever=get_retriever(), executor=executor,
                      attribution=Attribution(executor))
    return ReactAgent(get_llm(), toolbox, max_steps=AGENT_MAX_STEPS)


def _is_why(question: str) -> bool:
    '''问因不问数：带原因类词且不带制度词才算归因，制度问题留给文档通道。'''

    text = (question or "").strip()
    if any(word in text for word in POLICY_WORDS):
        return False
    return any(word in text for word in WHY_WORDS)


def _is_policy(question: str) -> bool:
    '''制度问题走文档通道：既没有数据词、又命中制度词才算。'''

    text = (question or "").strip()
    if route_channel(text) != KB_DOCS:
        return False
    return any(word in text for word in POLICY_WORDS)


def _continues_agent(question: str, last_channel: str) -> bool:
    '''上一轮是归因、且本句是不带指标词的短追问时，继续走 ReAct。'''

    text = (question or "").strip()
    if last_channel != "agent" or len(text) > 20:
        return False
    return not any(word in text.lower() for word in METRIC_WORDS)


def _scoped_question(question: str, regions: tuple[str, ...]) -> str:
    '''把可见范围写进问题里：ReAct 自己写 SQL，只能靠提示词挡住越权查询。'''

    if not regions:
        return question
    return (f"{question}\n（本次只能查询 {'、'.join(regions)} 的数据，"
            f"SQL 里不要出现其他区域）")


def _denied_answer(regions: tuple[str, ...]) -> AskAnswer:
    '''问题点名的区域超出可见范围，连 Agent 都不启动。'''

    return AskAnswer(
        trace_id=f"tr_{uuid4().hex[:12]}",
        status=STATUS_REJECTED,
        sql="",
        validation=ValidationReport(passed=False, checks=(),
                                    reason=f"你的可见范围是{'、'.join(regions) or '无'}"),
        result=QueryResult(),
        metrics=QueryMetrics(),
    )


def _agent_answer(result: AgentResult, question: str, user_id: str,
                  started: float,
                  repo: MySqlTraceRepository | None = None) -> AskAnswer:
    '''把 Agent 结果翻成和问数同一种回答；给了埋点仓储就顺手落一行。'''

    usage = result.usage or {}
    prompt_tokens = int(usage.get("prompt_tokens") or 0)
    completion_tokens = int(usage.get("completion_tokens") or 0)
    ok = bool((result.answer or "").strip()) and result.result.ok
    answer = AskAnswer(
        trace_id=f"tr_{uuid4().hex[:12]}",
        status=STATUS_OK if ok else STATUS_REJECTED,
        sql=result.sql,
        validation=ValidationReport(passed=ok, checks=(),
                                    reason="" if ok else "归因没能得出结论，换个问法再试"),
        result=result.result,
        metrics=QueryMetrics(
            latency_ms=int((time.perf_counter() - started) * 1000),
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            cost_cny=round((prompt_tokens * PRICE_IN_PER_M
                            + completion_tokens * PRICE_OUT_PER_M) / 1_000_000, 6)),
        chart=result.chart,
        answer=result.answer,
    )
    if repo is not None:
        repo.record(QueryTrace(
            trace_id=answer.trace_id,
            question=question,
            user_id=user_id,
            intent="why",
            sql=answer.sql,
            validation_passed=answer.validation.passed,
            exec_ok=answer.result.ok,
            row_count=answer.result.row_count,
            latency_ms=answer.metrics.latency_ms,
            prompt_tokens=answer.metrics.prompt_tokens,
            completion_tokens=answer.metrics.completion_tokens,
            cost_cny=answer.metrics.cost_cny,
            prompt_version=AGENT_VERSION,
        ))
    return answer



@router.post("/ask", response_model=AskResponse)
def ask(payload: AskRequest,
        identity: Identity = Depends(current_identity),
        _limit: None = Depends(ask_limit),
        use_case: AskQuestion = Depends(get_ask_question),
        kb_use_case: AskKnowledge = Depends(get_ask_knowledge)) -> AskResponse:
    '''一次问数：问「为什么」走 ReAct 归因，问制度走文档，其余走问数。'''

    regions = resolve_scope(identity.dept)
    memory = get_memory()
    session = f"{identity.employee_id}:{payload.session_id or ''}"

    if payload.datasource_id == DS_DOCS or _is_policy(payload.question):
        return AskResponse.from_answer(
            kb_use_case.execute(payload.question, user_id=identity.employee_id))

    last_channel = memory.last_channel(session)
    if _is_why(payload.question) or _continues_agent(payload.question, last_channel):
        if not allows(regions, payload.question):
            return AskResponse.from_answer(_denied_answer(regions))
        started = time.perf_counter()
        result = get_react_agent(regions).run(
            _scoped_question(payload.question, regions), history=memory.messages(session))
        answer = _agent_answer(result, payload.question, identity.employee_id,
                               started, repo=get_trace_repo())
        if answer.status == STATUS_OK:
            memory.remember(session, payload.question, result.sql, channel="agent")
        return AskResponse.from_answer(answer)

    return AskResponse.from_answer(
        use_case.execute(payload.question, session_id=session, dept=identity.dept,
                         user_id=identity.employee_id))



@router.post("/feedback", response_model=FeedbackResponse)
def feedback(payload: FeedbackRequest,
             identity: Identity = Depends(current_identity),
             repo: MySqlTraceRepository = Depends(get_trace_repo)) -> FeedbackResponse:
    '''给某一次问数打赞或踩；只能改自己那条，改不到一律 404 不泄露存在性。'''

    updated = repo.set_feedback(payload.trace_id, payload.feedback,
                                identity.employee_id)
    if not updated:
        raise HTTPException(status_code=404, detail="没有这条问数记录")
    return FeedbackResponse(trace_id=payload.trace_id, feedback=payload.feedback)
