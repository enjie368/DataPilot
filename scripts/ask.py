'''单问调试的命令行入口：一条问题走完整链路，手验权限、看 SQL、看耗时。

    python scripts/ask.py "2026年10月各渠道成交额"
    python scripts/ask.py "2026年10月各渠道成交额" --dept east
    python scripts/ask.py "华北区 2026年10月 GMV" --dept east      # 越权，直接拒
    python scripts/ask.py "再按品类拆" --session s1               # 带上一轮上下文
    python scripts/ask.py "住宿标准是多少" --dept all --kb docs    # 走制度通道
    python scripts/ask.py "为什么手机跌了" --dept all --why --period 2026-10  # 走归因

'''

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.application.attribution import Attribution
from app.application.ask_question import AskQuestion
from app.application.generate_sql import GenerateSql, SchemaNotReady
from app.application.memory import ConversationMemory
from app.domain.models import AskAnswer, STATUS_OK
from app.infrastructure.chroma_store import ChromaStore
from app.infrastructure.deepseek_llm import DeepSeekLlm
from app.infrastructure.retriever import ChromaRetriever
from app.infrastructure.siliconflow_embedding import SiliconflowEmbedding
from app.infrastructure.sql_executor import MySqlExecutor
from app.infrastructure.trace_repo import MySqlTraceRepository
from app.application.ask_knowledge import KB_DOCS, AskKnowledge


def _build_use_case(version: str) -> AskQuestion:
    '''装配五个实现，和 HTTP 接口同一套，保证命令行能复现接口行为。'''

    retriever = ChromaRetriever(SiliconflowEmbedding(), ChromaStore())
    return AskQuestion(
        generate_sql=GenerateSql(DeepSeekLlm(), retriever, version=version),
        executor=MySqlExecutor(),
        trace_repo=MySqlTraceRepository(),
        memory=ConversationMemory(),
    )


def _build_knowledge() -> AskKnowledge:
    '''装配制度通道，提示词版本固定 v1，与问数的 v2 互不影响。'''

    retriever = ChromaRetriever(SiliconflowEmbedding(), ChromaStore())
    return AskKnowledge(retriever=retriever, llm=DeepSeekLlm(),
                        trace_repo=MySqlTraceRepository())


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    '''解析参数；dept 必须显式给，--session 相同才算同一轮对话。'''

    parser = argparse.ArgumentParser(description="单问调试：生成 SQL、执行、打印结果")
    parser.add_argument("questions",nargs="+", help="自然语言问题，可连写多条验证追问")
    parser.add_argument("--dept", default="", help="east/north/south/southwest/all，必填")
    parser.add_argument("--session", default="", help="会话 id，用来验证追问")
    parser.add_argument("--version", default="v2", help="prompt 版本，默认 v2")
    parser.add_argument("--rows", type=int, default=10, help="最多打印几行")
    parser.add_argument("--kb", default="", choices=("", KB_DOCS),help="docs 走制度通道，留空走问数")
    parser.add_argument("--why", action="store_true", help="走归因通道，四步拆解涨跌原因")
    parser.add_argument("--metric", default="gmv", choices=("gmv", "quantity", "order_cnt"),
                        help="归因指标，默认 gmv")
    parser.add_argument("--period", default="", help="观察月，如 2026-10")
    parser.add_argument("--baseline", default="", help="对比月，留空自动取上月")
    parser.add_argument("--dims", default="channel,category",
                        help="归因维度，逗号分隔，默认 channel,category")

    args = parser.parse_args(argv)
    if not args.dept:
        parser.error("必须用 --dept 指定可见范围：east/north/south/southwest/all")
    return args


def _print_row(row: list) -> str:
    '''一行结果拼成竖线分隔的文本，None 打成空串。'''

    return " | ".join("" if cell is None else str(cell) for cell in row)


def _print_answer(answer: AskAnswer, limit: int) -> None:
    '''按 ok / need_clarify / rejected 三态分别打印，越权时把原因亮出来。'''

    print(f"[{answer.status}] trace={answer.trace_id} "
          f"{answer.metrics.latency_ms}ms "
          f"token={answer.metrics.prompt_tokens}+{answer.metrics.completion_tokens}")
    if answer.clarify:
        print(f"反问：{answer.clarify.get('question', '')}")
        return
    if answer.status != STATUS_OK:
        print(f"原因：{answer.validation.reason}")
        print(f"SQL：{answer.sql or '（未生成）'}")
        return
    print(f"SQL：{answer.sql}")
    print(f"行数：{answer.result.row_count}（执行 {answer.result.elapsed_ms}ms）")
    if answer.result.columns:
        print(" | ".join(answer.result.columns))
    for row in answer.result.rows[:limit]:
        print(_print_row(row))


def _print_doc_answer(answer: AskAnswer) -> None:
    '''文档通道没有 SQL，只打答案和出处，未命中时明说引用为空。'''

    print(f"[{answer.status}] trace={answer.trace_id} "
          f"{answer.metrics.latency_ms}ms "
          f"token={answer.metrics.prompt_tokens}+{answer.metrics.completion_tokens} "
          f"cost={answer.metrics.cost_cny}")
    print(f"答案：{answer.answer}")
    if not answer.citations:
        print("引用：无（未命中，未调模型）")
        return
    for index, cite in enumerate(answer.citations, start=1):
        print(f"引用[{index}] {cite.get('source', '')} "
              f"#{cite.get('chunk_index')} score={cite.get('score')}")


def _run_knowledge(args: argparse.Namespace) -> int:
    '''制度通道：逐条检索作答，没有 SQL 也没有权限范围。'''

    use_case = _build_knowledge()
    for index, question in enumerate(args.questions, start=1):
        print(f"--- 第 {index} 问：{question}")
        _print_doc_answer(use_case.execute(question))
    return 0


def _run_why(args: argparse.Namespace) -> int:
    '''归因通道：直接跑四步取数，全程不调模型，所以不花 token。'''

    if not args.period:
        print("归因必须给 --period，例如 --period 2026-10")
        return 2
    dims = tuple(part.strip() for part in args.dims.split(",") if part.strip())
    agent = Attribution(MySqlExecutor())
    print(agent.run(metric=args.metric, period=args.period,
                    baseline=args.baseline, dimensions=dims))
    return 0


def _run_data(args: argparse.Namespace) -> int:
    '''问数通道：逐条生成执行，ok 记 0，任一条反问或被拒就记 1。'''

    use_case = _build_use_case(args.version)
    code = 0
    for index, question in enumerate(args.questions, start=1):
        print(f"--- 第 {index} 问：{question}")
        try:
            answer = use_case.execute(question, session_id=args.session, dept=args.dept)
        except SchemaNotReady as exc:
            print(f"知识库没准备好：{exc}")
            return 2
        _print_answer(answer, args.rows)
        if answer.status != STATUS_OK:
            code = 1
    return code



def main(argv: list[str] | None = None) -> int:
    '''按 --kb / --why 分流到三条通道，两个都没给就走普通问数。'''

    args = _parse_args(argv)
    if args.kb:
        return _run_knowledge(args)
    if args.why:
        return _run_why(args)
    return _run_data(args)



if __name__ == "__main__":
    raise SystemExit(main())
