'''运行报表：把线上埋点和离线评测明细，汇成一份能直接贴进 README 的 md。

    python scripts/eval_report.py trace                      # 只看线上埋点
    python scripts/eval_report.py eval --in data/eval_v1.jsonl
    python scripts/eval_report.py all  --in data/eval_v1.jsonl

离线明细由 `python eval/run_eval.py --out data/eval_v1.jsonl` 产出。
'''

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

import pymysql
import pymysql.cursors

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from config.settings import get_settings

PRICE_PROMPT_PER_M = 2.0
PRICE_COMPLETION_PER_M = 8.0
DEFAULT_OUT_DIR = "data/reports"

TRACE_SQL = '''
SELECT trace_id, question, sql_final, validation_passed, retry_count,
       exec_ok, row_count, latency_ms, prompt_tokens, completion_tokens,
       cost_cny, prompt_version, created_at
FROM query_trace
ORDER BY created_at DESC
'''


def _percentile(values: list[int], ratio: float) -> int:
    '''线性插值算分位数，空列表给 0。'''

    if not values:
        return 0
    ordered = sorted(values)
    position = (len(ordered) - 1) * ratio
    low = int(position)
    high = min(low + 1, len(ordered) - 1)
    weight = position - low
    return int(ordered[low] + (ordered[high] - ordered[low]) * weight)


def _cost_cny(prompt_tokens: int, completion_tokens: int) -> float:
    '''按 token 单价估成本，单价常量在文件头，按实际账单校准。'''

    return (prompt_tokens / 1_000_000 * PRICE_PROMPT_PER_M
            + completion_tokens / 1_000_000 * PRICE_COMPLETION_PER_M)


def _connect() -> Any:
    '''用只读账号连库：报表只 SELECT，全程不需要写权限。'''

    settings = get_settings()
    return pymysql.connect(
        host=settings.db_host,
        port=settings.db_port,
        user=settings.db_ro_user,
        password=settings.db_ro_password.get_secret_value(),
        database=settings.db_name,
        charset="utf8mb4",
        connect_timeout=5,
        cursorclass=pymysql.cursors.DictCursor,
    )


def load_traces() -> list[dict[str, Any]]:
    '''读全量埋点，按时间倒序，列名与 query_trace 表一致。'''

    conn = _connect()
    try:
        with conn.cursor() as cursor:
            cursor.execute(TRACE_SQL)
            return list(cursor.fetchall())
    finally:
        conn.close()


def summarize_traces(rows: list[dict[str, Any]]) -> dict[str, Any]:
    '''把埋点摊成报表要的数：延迟分位、成本、成功率、修复轮数分布。'''

    latencies = [int(row["latency_ms"] or 0) for row in rows]
    prompt_tokens = sum(int(row["prompt_tokens"] or 0) for row in rows)
    completion_tokens = sum(int(row["completion_tokens"] or 0) for row in rows)
    stored = sum(float(row["cost_cny"] or 0) for row in rows)

    by_version: dict[str, dict[str, Any]] = {}
    retry_hist: dict[int, int] = {}
    for row in rows:
        version = row["prompt_version"] or "(空)"
        stat = by_version.setdefault(version, {"total": 0, "ok": 0, "retry": 0, "ms": 0})
        stat["total"] += 1
        stat["ok"] += int(row["exec_ok"] or 0)
        stat["retry"] += int(row["retry_count"] or 0)
        stat["ms"] += int(row["latency_ms"] or 0)
        retry = int(row["retry_count"] or 0)
        retry_hist[retry] = retry_hist.get(retry, 0) + 1

    return {
        "total": len(rows),
        "ok": sum(int(row["exec_ok"] or 0) for row in rows),
        "p50": _percentile(latencies, 0.50),
        "p95": _percentile(latencies, 0.95),
        "worst": max(latencies) if latencies else 0,
        "avg_ms": int(sum(latencies) / len(latencies)) if latencies else 0,
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "cost": stored if stored > 0 else _cost_cny(prompt_tokens, completion_tokens),
        "cost_from_tokens": stored <= 0,
        "by_version": by_version,
        "retry_hist": retry_hist,
        "failures": [row for row in rows if not row["exec_ok"]][:5],
    }


def render_traces(summary: dict[str, Any]) -> str:
    '''线上埋点那一段 md：一张总表 + 版本分组 + 修复轮数 + 最近失败。'''

    if summary["total"] == 0:
        return ("## 一、线上埋点\n\n表里没有数据。先启动服务发几个问题，"
                "或执行 `scripts/ddl_trace.sql` 建表。\n")

    total = summary["total"]
    ok_rate = summary["ok"] / total * 100
    lines = [
        "## 一、线上埋点",
        "",
        f"数据源：`query_trace`，共 {total} 行。",
        "",
        "| 指标 | 值 |",
        "|---|---|",
        f"| 提问次数 | {total} |",
        f"| 执行成功率 | {ok_rate:.1f}%（{summary['ok']}/{total}）|",
        f"| 延迟 P50 / P95 / 最慢 | {summary['p50']} / {summary['p95']} / "
        f"{summary['worst']} ms |",
        f"| 平均延迟 | {summary['avg_ms']} ms |",
        f"| token 输入 / 输出 | {summary['prompt_tokens']} / "
        f"{summary['completion_tokens']} |",
        f"| 成本 | {summary['cost']:.4f} 元 |",
        "",
    ]
    if summary["cost_from_tokens"]:
        lines.append("> 表里 `cost_cny` 全为 0，成本是按 token 与文件头单价重算的。")
        lines.append("")

    lines += ["### 1.1 按提示词版本", "",
              "| 版本 | 次数 | 执行成功率 | 平均修改轮数 | 平均延迟 |",
              "|---|---|---|---|---|"]
    for version, stat in sorted(summary["by_version"].items()):
        rate = stat["ok"] / stat["total"] * 100 if stat["total"] else 0.0
        avg_retry = stat["retry"] / stat["total"] if stat["total"] else 0.0
        avg_ms = int(stat["ms"] / stat["total"]) if stat["total"] else 0
        lines.append(f"| {version} | {stat['total']} | {rate:.1f}% | "
                     f"{avg_retry:.2f} | {avg_ms} ms |")

    lines += ["", "### 1.2 自修复轮数分布", "", "| 改了几轮 | 条数 |", "|---|---|"]
    for retry, count in sorted(summary["retry_hist"].items()):
        lines.append(f"| {retry} | {count} |")

    lines += ["", "### 1.3 最近失败", ""]
    if not summary["failures"]:
        lines.append("最近没有失败。")
    else:
        lines += ["| trace_id | 问题 | SQL |", "|---|---|---|"]
        for row in summary["failures"]:
            sql = (row["sql_final"] or "(空)").replace("\n", " ")[:80]
            question = (row["question"] or "").replace("|", "／")[:40]
            lines.append(f"| {row['trace_id']} | {question} | {sql} |")
    lines.append("")
    return "\n".join(lines)


def load_eval(path: str) -> list[dict[str, Any]]:
    '''读 run_eval.py 落盘的逐条明细，空路径或文件不存在直接退出。'''

    target = Path(path)
    if not target.is_file():
        raise SystemExit(f"找不到评测明细: {target}（先跑 eval/run_eval.py --out）")
    lines = target.read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines if line.strip()]


def summarize_eval(records: list[dict[str, Any]]) -> dict[str, Any]:
    '''离线评测的总体一致率、分层一致率、失败分布、耗时与 token。'''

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
        "avg_ms": int(sum(int(r["latency_ms"] or 0) for r in records) / total) if total else 0,
        "prompt_tokens": sum(int(r["prompt_tokens"] or 0) for r in records),
        "completion_tokens": sum(int(r["completion_tokens"] or 0) for r in records),
        "failed_records": [r for r in records if r["status"] != "ok"],
    }


def render_eval(summary: dict[str, Any]) -> str:
    '''离线评测那一段 md：总分 + 分层 + 失败分布 + 失败逐条。'''

    if summary["total"] == 0:
        return "## 二、离线评测\n\n明细是空的。\n"

    lines = [
        "## 二、离线评测",
        "",
        "> 判分口径：结果集归一化后逐格比对，不看 SQL 文本。"
        "这一节测的是「答得对不对」，上面那节测的是「跑得动、多快、多贵」。",
        "",
        f"一致 **{summary['passed']} / {summary['total']}**，"
        f"一致率 **{summary['rate'] * 100:.1f}%**，"
        f"平均 {summary['avg_ms']} ms/条，"
        f"token {summary['prompt_tokens']} + {summary['completion_tokens']}。",
        "",
        "| 层 | 条数 | 一致 | 一致率 |",
        "|---|---|---|---|",
    ]
    for layer in sorted(summary["layers"]):
        stat = summary["layers"][layer]
        rate = stat["passed"] / stat["total"] * 100 if stat["total"] else 0.0
        lines.append(f"| {layer} | {stat['total']} | {stat['passed']} | {rate:.1f}% |")

    lines += ["", "失败分布：" + (" · ".join(
        f"{name} {count}" for name, count in sorted(summary["failures"].items())) or "无"), ""]

    if summary["failed_records"]:
        lines += ["| id | 类型 | 问题 | SQL / 错误 |", "|---|---|---|---|"]
        for record in summary["failed_records"]:
            tail = record["error"] or (record["sql"] or "").replace("\n", " ")
            lines.append(f"| {record['id']} | {record['status']} | "
                         f"{record['question'][:30]} | {tail[:90]} |")
    lines.append("")
    return "\n".join(lines)


def _write(text: str, out: str) -> str:
    '''写 md 到磁盘，目录不存在就建，返回最终路径。'''

    if out:
        target = Path(out)
    else:
        stamp = datetime.now().strftime("%Y%m%d_%H%M")
        target = Path(DEFAULT_OUT_DIR) / f"report_{stamp}.md"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    return str(target)


def main(argv: list[str] | None = None) -> int:
    '''按子命令拼报表：trace 只读库，eval 只读 jsonl，all 两份都要。'''

    parser = argparse.ArgumentParser(description="生成 DataPilot 运行报表")
    parser.add_argument("mode", nargs="?", default="all",
                        choices=["trace", "eval", "all"], help="报表范围")
    parser.add_argument("--in", dest="source", default="", help="离线明细 jsonl 路径")
    parser.add_argument("--out", default="", help="md 输出路径，默认 data/reports/")
    args = parser.parse_args(argv)

    parts = [f"# DataPilot 运行报表\n", f"生成时间：{datetime.now():%Y-%m-%d %H:%M}\n"]
    if args.mode in ("trace", "all"):
        try:
            parts.append(render_traces(summarize_traces(load_traces())))
        except Exception as exc:
            parts.append(f"## 一、线上埋点\n\n跳过：{exc}\n")
    if args.mode in ("eval", "all"):
        if not args.source:
            parts.append("## 二、离线评测\n\n跳过：没给 `--in` 明细路径。\n")
        else:
            parts.append(render_eval(summarize_eval(load_eval(args.source))))

    text = "\n".join(parts)
    path = _write(text, args.out)
    print(text)
    print(f"已写入 {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
