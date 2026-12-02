'''归因分析：把「为什么跌」拆成总量、单维、组合、季节四步，结论只用算出来的数。'''

from __future__ import annotations

import calendar
import logging
from dataclasses import dataclass
from typing import Any

from app.domain.ports import SqlExecutor

logger = logging.getLogger(__name__)

METRICS = {"gmv": "f.gmv", "quantity": "f.quantity", "order_cnt": ""}
DIMENSIONS = {"channel": "f.channel", "category": "p.category",
              "sub_category": "p.sub_category", "region": "u.region",
              "province": "u.province", "is_weekend": "d.is_weekend"}
LABELS = {"channel": "渠道", "category": "品类", "sub_category": "二级品类",
          "region": "区域", "province": "省份", "is_weekend": "是否周末"}
FROM_CLAUSE = ("dwd_order_item f "
               "JOIN dim_date d ON d.date_key = f.date_key "
               "JOIN dim_product p ON p.product_key = f.product_key "
               "JOIN dim_user u ON u.user_key = f.user_key")
FILTER = "f.order_status = 'paid'"


@dataclass(frozen=True)
class Change:
    '''一个切片在两期之间的变化，delta 为负表示下跌。'''

    key: str
    current: float
    previous: float

    @property
    def delta(self) -> float:
        '''本期减基期，归因排序只看这个。'''

        return self.current - self.previous

    @property
    def rate(self) -> float:
        '''变化率；基期为 0 时按 0 处理，避免除零。'''

        return self.delta / self.previous if self.previous else 0.0


class Attribution:
    '''归因子 Agent：四步取数，输出一段带数字的结论，不猜原因。'''

    def __init__(self, executor: SqlExecutor, top_n: int = 3,
                 min_rate: float = 0.05, seasonal: bool = True,
                 stable_spread: float = 8.0) -> None:
        '''注入只读执行器；波动阈值和季节性开关都可调，方便演示。'''

        self._executor = executor
        self._top_n = max(1, top_n)
        self._min_rate = min_rate
        self._seasonal = seasonal
        self._stable_spread = stable_spread
        self._last_sql = ""

    def __call__(self, arguments: dict[str, Any]) -> str:
        '''工具调用入口：把模型给的参数摊平成四步归因需要的形状。'''

        dims = arguments.get("dims") or arguments.get("dimensions") or ()
        if isinstance(dims, str):
            dims = tuple(part.strip() for part in dims.split(",") if part.strip())
        return self.run(metric=str(arguments.get("metric") or "gmv"),
                        period=str(arguments.get("period") or ""),
                        baseline=str(arguments.get("baseline") or ""),
                        dimensions=tuple(dims))

    @property
    def last_sql(self) -> str:  # ← 新增
        '''最近一条打到事实表的 SQL，供上层记进会话记忆。'''

        return self._last_sql

    def run(self, metric: str, period: str, baseline: str = "",
            dimensions: tuple[str, ...] = ()) -> str:
        '''四步归因：总量 → 单维拆解 → 组合定位 → 排除季节性。'''

        if metric not in METRICS:
            return f"不支持的指标：{metric}，可选 {', '.join(METRICS)}"
        if not _is_month(period):
            return f"观察期格式应为 2026-10，收到：{period or '空'}"
        base = baseline or _shift_month(period, -1)
        if not _is_month(base):
            return f"对比期格式应为 2026-10，收到：{baseline}"
        if _month_index(base) >= _month_index(period):
            return f"对比期必须早于观察期：{base} 不早于 {period}"
        dims = tuple(dim for dim in (dimensions or ("channel", "category"))
                     if dim in DIMENSIONS)
        problem = self._incomplete(period, base)
        if problem:
            return problem
        total = self._total(metric, period, base)
        rising = total is not None and total.delta > 0
        if total is None:
            return f"总量取数失败：{metric} {period} 对比 {base} 没拿到数据"
        lines = [f"【归因】{metric} {period} 对比 {base}",
                 f"总量：{_amount(total.previous)} → {_amount(total.current)}，"
                 f"变化 {_signed(total.delta)}（{_rate(total.rate)}）"]
        if abs(total.rate) < self._min_rate:
            lines.append(f"波动不足 {self._min_rate:.0%}，不算异动；先确认口径或问题是否问错。")
            return "\n".join(lines)
        for dim in dims:
            changes = self._slices(metric, dim, period, base)
            if not changes:
                lines.append(f"按 {LABELS[dim]} 拆：没有可比数据")
                continue
            worst = sorted(changes, key=lambda item: item.delta,
                           reverse=rising)[: self._top_n]
            lines.append(f"按 {LABELS[dim]} 拆：" + "｜".join(
                f"{item.key} {_signed(item.delta)}（{_rate(item.rate)}）" for item in worst))
        if len(dims) >= 2:
            pairs = self._pairs(metric, dims[0], dims[1], period, base)
            if pairs:
                worst = (max(pairs, key=lambda item: item.delta) if rising
                         else min(pairs, key=lambda item: item.delta))
                share = worst.delta / total.delta if total.delta else 0.0
                note = "，其余组合反向抵消" if share > 1 else ""
                lines.append(f"主因组合：{worst.key} {_signed(worst.delta)}，"
                             f"占总变化 {share:.0%}{note}（基期 {_amount(worst.previous)}）")
        if self._seasonal:
            lines.append(self._season_note(metric, period, base))
        return "\n".join(lines)

    def _season_note(self, metric: str, period: str, baseline: str) -> str:
        '''拿去年、前年同月的环比做锚，说明本期相对历史同月的位置。'''

        if baseline != _shift_month(period, -1):
            return "季节性：对比期不是上月，季节锚不适用，跳过校正。"
        last, last_prev = _shift_month(period, -12), _shift_month(baseline, -12)
        before, before_prev = _shift_month(period, -24), _shift_month(baseline, -24)
        values = self._month_values(metric, (period, baseline, last, last_prev,
                                             before, before_prev))
        obs = _ratio(values.get(period), values.get(baseline))
        rates = [rate for rate in (_ratio(values.get(last), values.get(last_prev)),
                                   _ratio(values.get(before), values.get(before_prev)))
                 if rate is not None]
        if obs is None or not rates:
            return "季节性：缺同期数据，不做季节校正。"
        label = "｜".join(f"{name} {rate:+.2%}"
                         for name, rate in zip(("去年同月", "前年同月"), rates))
        if len(rates) == 1:
            return f"季节性：{label}（仅一年可参考）；本期 {obs:+.2%}。"
        low, high = min(rates), max(rates)
        span = (high - low) * 100
        if low < 0 < high:
            return f"季节性：{label}，两年方向相反，该月无稳定季节形态。"
        if span <= self._stable_spread:
            average = sum(rates) / 2
            real = (1 + obs) / (1 + average) - 1
            return (f"季节性：{label}，两年一致；本期 {obs:+.2%}，"
                    f"扣除季节性后真实变化 {real:+.2%}。")
        if low <= obs <= high:
            return (f"季节性：{label}，两年差异 {span:.1f}pp；本期 {obs:+.2%} "
                    f"介于两者之间，与历史同月同量级，季节性可解释主要变化。")
        edge = low if obs < low else high
        side = "下沿" if obs < low else "上沿"
        return (f"季节性：{label}，两年差异 {span:.1f}pp；本期 {obs:+.2%} "
                f"{'低于' if obs < low else '高于'}区间{side} {edge:+.2%} "
                f"共 {abs(obs - edge) * 100:.1f}pp，偏离历史同月常态。")

    def _incomplete(self, period: str, baseline: str) -> str | None:
        '''两期有任一月天数不足就拒答，避免拿半截月和整月比。'''

        sql = (f"SELECT d.yyyy_mm AS ym, COUNT(*) AS days FROM dim_date d "
               f"WHERE d.yyyy_mm IN ('{period}', '{baseline}') GROUP BY d.yyyy_mm")
        seen = {str(row[0]): int(row[1]) for row in self._rows(sql) if row[0]}
        for month in (period, baseline):
            need = calendar.monthrange(int(month[:4]), int(month[5:7]))[1]
            got = seen.get(month, 0)
            if got < need:
                return (f"期间不完整：{month} 只有 {got} 天（应有 {need} 天），"
                        f"两期不可比，不做归因。")
        return None

    def _month_values(self, metric: str, months: tuple[str, ...]) -> dict[str, float]:
        '''按月份清单一次取回指标值，只回需要的那几个月的行。'''

        quoted = ", ".join(f"'{month}'" for month in months)
        sql = (f"SELECT d.yyyy_mm AS ym, {_agg_expr(metric)} AS v FROM {FROM_CLAUSE} "
               f"WHERE {FILTER} AND d.yyyy_mm IN ({quoted}) GROUP BY d.yyyy_mm")
        return {str(row[0]): _num(row[1]) for row in self._rows(sql) if row[0]}


    def _total(self, metric: str, period: str, baseline: str) -> Change | None:
        '''两期总量一次查回来，避免两次往返之间数据变动。'''

        current, previous = _metric_pair(metric, period, baseline)
        sql = (f"SELECT {current} AS cur, {previous} AS prev FROM {FROM_CLAUSE} "
               f"WHERE {FILTER} AND d.yyyy_mm IN ('{period}', '{baseline}')")
        rows = self._rows(sql)
        if not rows:
            return None
        return Change(key="total", current=_num(rows[0][0]), previous=_num(rows[0][1]))

    def _slices(self, metric: str, dim: str, period: str,
                baseline: str) -> list[Change]:
        '''按一个维度分组，拿回每个取值的两期值。'''

        current, previous = _metric_pair(metric, period, baseline)
        sql = (f"SELECT {DIMENSIONS[dim]} AS k, {current} AS cur, {previous} AS prev "
               f"FROM {FROM_CLAUSE} WHERE {FILTER} "
               f"AND d.yyyy_mm IN ('{period}', '{baseline}') GROUP BY k")
        return [Change(key=str(row[0]), current=_num(row[1]), previous=_num(row[2]))
                for row in self._rows(sql) if row[0] is not None]

    def _pairs(self, metric: str, left: str, right: str, period: str,
               baseline: str) -> list[Change]:
        '''两维交叉，用来定位「哪个区域 × 哪个品类」贡献最大。'''

        current, previous = _metric_pair(metric, period, baseline)
        sql = (f"SELECT {DIMENSIONS[left]} AS a, {DIMENSIONS[right]} AS b, "
               f"{current} AS cur, {previous} AS prev FROM {FROM_CLAUSE} "
               f"WHERE {FILTER} AND d.yyyy_mm IN ('{period}', '{baseline}') "
               f"GROUP BY a, b")
        return [Change(key=f"{row[0]} × {row[1]}", current=_num(row[2]), previous=_num(row[3]))
                for row in self._rows(sql) if row[0] is not None and row[1] is not None]

    def _rows(self, sql: str) -> list[list[Any]]:
        '''跑一条 SQL；失败只留日志并返回空，归因不该把主链路炸掉。'''

        try:
            result = self._executor.run(sql)
        except ValueError as exc:
            logger.warning("attribution sql rejected: %s", exc)
            return []
        if not result.ok:
            logger.warning("attribution sql failed: %s", result.error)
            return []
        if "dwd_order_item" in sql.lower():  # ← 新增
            self._last_sql = sql
        return result.rows


def _metric_pair(metric: str, period: str, baseline: str) -> tuple[str, str]:
    '''把指标翻成两期各一个聚合表达式，总量和分组共用同一套口径。'''

    if metric == "order_cnt":
        return (f"COUNT(DISTINCT CASE WHEN d.yyyy_mm = '{period}' THEN f.order_no END)",
                f"COUNT(DISTINCT CASE WHEN d.yyyy_mm = '{baseline}' THEN f.order_no END)")
    column = METRICS[metric]
    return (f"SUM(CASE WHEN d.yyyy_mm = '{period}' THEN {column} END)",
            f"SUM(CASE WHEN d.yyyy_mm = '{baseline}' THEN {column} END)")


def _is_month(text: str) -> bool:
    '''只接受 2026-10 这种七位月份，别让奇怪的输入拼进 SQL。'''

    return (len(text) == 7 and text[4] == "-"
            and text[:4].isdigit() and text[5:].isdigit())


def _shift_month(month: str, delta: int) -> str:
    '''按月份前后推，跨年由总月数自然进位。'''

    index = _month_index(month) - 1 + delta
    return f"{index // 12:04d}-{index % 12 + 1:02d}"


def _num(value: Any) -> float:
    '''库里的 Decimal / None 统一转成 float，0 值保持 0。'''

    return float(value) if value is not None else 0.0


def _amount(value: float) -> str:
    '''金额和计数都用千分位，别让人数零。'''

    return f"{value:,.0f}"


def _signed(value: float) -> str:
    '''增减量带正负号，负号一眼能看见。'''

    return f"{value:+,.0f}"


def _rate(value: float) -> str:
    '''比率固定一位小数，正负号保留。'''

    return f"{value:+.1%}"

def _agg_expr(metric: str) -> str:
    '''把指标翻成单月聚合表达式，月度序列和季节锚共用一套口径。'''

    if metric == "order_cnt":
        return "COUNT(DISTINCT f.order_no)"
    return f"SUM({METRICS[metric]})"


def _month_index(month: str) -> int:
    '''把 2026-10 折成连续月序号，方便加减和比较先后。'''

    return int(month[:4]) * 12 + int(month[5:7])


def _ratio(current: float | None, previous: float | None) -> float | None:
    '''两期比值减一；任一期缺失或基期为 0 返回 None。'''

    if current is None or previous is None or not previous:
        return None
    return current / previous - 1


def _range(low: float, high: float) -> str:
    '''把季节区间写成带正负号的闭区间。'''

    return f"[{low:+.2%}, {high:+.2%}]"

