'''评测入口：把 dataset.jsonl 里的问题跑一遍，出真实一致率。

    python eval/run_eval.py

判定的是结果集而不是 SQL 文本：两边都归一化（数值留两位、行排序、
列名不看）再逐格比对，同一件事写成不同 SQL 也算对。
'''

from __future__ import annotations

import json
import sys
import time
from decimal import Decimal
from pathlib import Path
from typing import Any
import argparse


ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.application.generate_sql import GenerateSql
from app.domain.models import QueryResult
from app.domain.ports import SqlExecutor
from app.infrastructure.chroma_store import ChromaStore
from app.infrastructure.deepseek_llm import DeepSeekLlm
from app.infrastructure.retriever import ChromaRetriever
from app.infrastructure.siliconflow_embedding import SiliconflowEmbedding
from app.infrastructure.sql_executor import MySqlExecutor

DATASET_PATH = Path(__file__).resolve().parent / "dataset.jsonl"
REQUIRED_KEYS = ("id", "layer", "question", "gold_sql", "must_tables")


def _norm_cell(value: Any) -> Any:
    '''单格归一化：数字统一成保留两位的 float，其余转成去空白的字符串。'''

    if value is None:
        return None
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, Decimal):
        return round(float(value), 2)
    if isinstance(value, (int, float)):
        return round(float(value), 2)
    return str(value).strip()


def _norm_rows(result: QueryResult) -> list[tuple]:
    '''把结果表压成可比较的形状：每格归一化，行按内容排序。'''

    rows = [tuple(_norm_cell(cell) for cell in row) for row in result.rows]
    return sorted(rows, key=lambda row: tuple(str(cell) for cell in row))


def _same(gold: QueryResult, pred: QueryResult) -> bool:
    '''结果集是否一致：都为空算一致，否则逐行逐格比。'''

    return _norm_rows(gold) == _norm_rows(pred)


def _missing_tables(sql: str, must_tables: list[str]) -> list[str]:
    '''模型 SQL 里没出现的必需表，用来区分表召回错和口径错。'''

    lowered = sql.lower()
    return [name for name in must_tables if name.lower() not in lowered]


def load_dataset(path: Path) -> list[dict]:
    '''读 jsonl 评测集，缺字段直接退出，别让跑到一半才发现。'''

    if not path.is_file():
        raise SystemExit(f"找不到评测集: {path}")

    items: list[dict] = []
    for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        item = json.loads(line)
        missing = [key for key in REQUIRED_KEYS if key not in item]
        if missing:
            raise SystemExit(f"{path.name} 第 {lineno} 行缺字段: {missing}")
        items.append(item)
    return items


def _build(version: str, top_k: int) -> tuple[GenerateSql, SqlExecutor]:
    '''装配生成器与执行器，和 ask_router 用同一套实现。'''

    retriever = ChromaRetriever(SiliconflowEmbedding(), ChromaStore())
    return GenerateSql(DeepSeekLlm(), retriever, version=version,
                       schema_top_k=top_k), MySqlExecutor()


def _judge_one(item: dict, gold: QueryResult, generator: GenerateSql,
               executor: SqlExecutor) -> dict:
    '''跑一条：生成 SQL、执行、和 gold 结果集比，返回一条记录。'''

    record = {
        "id": item["id"],
        "layer": item["layer"],
        "question": item["question"],
        "status": "",
        "sql": "",
        "error": "",
        "latency_ms": 0,
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "gold_rows": gold.row_count,
        "pred_rows": 0,
        "missing_tables": [],
    }
    if not gold.ok:
        record.update(status="gold_broken", error=gold.error)
        return record

    started = time.perf_counter()
    try:
        candidate = generator.generate(item["question"])
    except Exception as exc:
        record.update(status="gen_error", error=f"{type(exc).__name__}: {exc}")
        record["latency_ms"] = int((time.perf_counter() - started) * 1000)
        return record

    record["sql"] = candidate.sql
    usage = candidate.usage or {}
    record["prompt_tokens"] = int(usage.get("prompt_tokens") or 0)
    record["completion_tokens"] = int(usage.get("completion_tokens") or 0)

    try:
        pred = executor.run(candidate.sql)
    except ValueError as exc:
        record.update(status="blocked", error=str(exc))
        record["latency_ms"] = int((time.perf_counter() - started) * 1000)
        return record
    except Exception as exc:
        record.update(status="exec_error", error=f"{type(exc).__name__}: {exc}")
        record["latency_ms"] = int((time.perf_counter() - started) * 1000)
        return record

    record["pred_rows"] = pred.row_count
    record["latency_ms"] = int((time.perf_counter() - started) * 1000)
    if not pred.ok:
        record.update(status="exec_error", error=pred.error)
        return record

    missing = _missing_tables(candidate.sql, item["must_tables"])
    record["missing_tables"] = missing
    if _same(gold, pred):
        record["status"] = "ok"
    else:
        record["status"] = "table_miss" if missing else "value_diff"
    return record


def evaluate(items: list[dict], generator: GenerateSql,
             executor: SqlExecutor) -> list[dict]:
    '''逐条评测，gold 只跑一次，后面每条都拿它比对。'''

    gold = {item["id"]: executor.run(item["gold_sql"]) for item in items}
    return [_judge_one(item, gold[item["id"]], generator, executor) for item in items]


def _summarize(records: list[dict]) -> dict:
    '''算出总体和分层一致率，以及失败类型的分布。'''

    total = len(records)
    passed = sum(1 for record in records if record["status"] == "ok")
    layers: dict[str, dict[str, int]] = {}
    failures: dict[str, int] = {}
    for record in records:
        stat = layers.setdefault(record["layer"], {"total": 0, "passed": 0})
        stat["total"] += 1
        stat["passed"] += record["status"] == "ok"
        if record["status"] != "ok":
            failures[record["status"]] = failures.get(record["status"], 0) + 1
    return {
        "total": total,
        "passed": passed,
        "rate": passed / total if total else 0.0,
        "layers": layers,
        "failures": failures,
        "latency_ms": sum(record["latency_ms"] for record in records),
        "prompt_tokens": sum(record["prompt_tokens"] for record in records),
        "completion_tokens": sum(record["completion_tokens"] for record in records),
    }


def _print_report(summary: dict, records: list[dict]) -> None:
    '''打印一致率、分层表、失败分布和逐条明细。'''

    print(f"\n条数 {summary['total']}  一致 {summary['passed']}  "
          f"一致率 {summary['rate'] * 100:.1f}%")
    print("\n层     条数  一致    一致率")
    for layer in sorted(summary["layers"]):
        stat = summary["layers"][layer]
        rate = stat["passed"] / stat["total"] * 100 if stat["total"] else 0.0
        print(f"{layer:5}{stat['total']:>5}{stat['passed']:>6}{rate:>9.1f}%")

    if summary["failures"]:
        parts = [f"{name} {count}" for name, count in sorted(summary["failures"].items())]
        print("\n失败分布：" + " · ".join(parts))

    total_ms = summary["latency_ms"]
    print(f"\ntoken prompt {summary['prompt_tokens']} / "
          f"completion {summary['completion_tokens']}  "
          f"累计 {total_ms / 1000:.1f}s  "
          f"平均 {total_ms / max(summary['total'], 1):.0f}ms/条")

    print("\n逐条：")
    for record in records:
        tail = record["error"] or record["sql"].replace("\n", " ") or "(空 SQL)"
        print(f"{record['id']:8}{record['status']:12}{tail[:100]}")

def _dump(records: list[dict], path: Path) -> None:
    '''把逐条明细写成 jsonl，给 scripts/eval_report.py 当数据源。'''

    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps(record, ensure_ascii=False) for record in records]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> int:
    '''读全量评测集、装配一次、逐条跑完、打印报告，可选落盘明细。'''

    parser = argparse.ArgumentParser(description="跑评测集并输出一致率")
    parser.add_argument("--version", default="v1", help="提示词版本")
    parser.add_argument("--top-k", type=int, default=8, help="schema 召回条数")
    parser.add_argument("--out", default="", help="逐条明细落盘路径（jsonl）")
    parser.add_argument("--dataset", default="", help="评测集路径，留空用 eval/dataset.jsonl")
    args = parser.parse_args()

    items = load_dataset(Path(args.dataset) if args.dataset else DATASET_PATH)
    generator, executor = _build(args.version, args.top_k)
    records = evaluate(items, generator, executor)
    _print_report(_summarize(records), records)
    if args.out:
        _dump(records, Path(args.out))
        print(f"\n明细已写入 {args.out}")
    return 0



if __name__ == "__main__":
    sys.exit(main())
