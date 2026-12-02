'''归因模块的契约测试：四步取数、季节锚的位置判定、期间完整性护栏。'''

from __future__ import annotations

import calendar

from app.application.attribution import Attribution, _shift_month
from app.domain.models import QueryResult

FEB = {"2026-02": 2394021.14, "2026-01": 4169452.60,
       "2025-02": 2634729.31, "2025-01": 4181869.98,
       "2024-02": 2418104.94, "2024-01": 4151747.29}

MAR = {"2026-03": 3873801.97, "2026-02": 2394021.14,
       "2025-03": 4346358.79, "2025-02": 2634729.31,
       "2024-03": 4248609.41, "2024-02": 2418104.94}

SEP = {"2026-09": 3860602.65, "2026-08": 4255245.23,
       "2025-09": 4057917.51, "2025-08": 4082818.43,
       "2024-09": 3586629.39, "2024-08": 4266095.82}

OCT = {"2026-10": 3318012.86, "2026-09": 3860602.65,
       "2025-10": 3888397.78, "2025-09": 4057917.51,
       "2024-10": 4013417.80, "2024-09": 3586629.39}


class FakeExecutor:
    '''按 SQL 形状回放预置结果，并记下执行过的每一条语句。'''

    def __init__(self, total=None, slices=None, pairs=None, months=None,
                 days=None, error: str = "") -> None:
        '''各形状的数据分开给，没给的形状返回空表。'''

        self.total = total or []
        self.slices = slices or []
        self.pairs = pairs or []
        self.months = months or {}
        self.days = days or {}
        self.error = error
        self.sqls: list[str] = []

    def run(self, sql: str, timeout_s: int = 30, max_rows: int = 1000) -> QueryResult:
        '''维表天数永远成功，事实表按 error 参数决定成败。'''

        self.sqls.append(sql)
        if "COUNT(*) AS days" in sql:
            return QueryResult(rows=[[key, value] for key, value in self.days.items()])
        if self.error:
            return QueryResult(error=self.error)
        if "AS v FROM" in sql:
            return QueryResult(rows=[[key, value] for key, value in self.months.items()])
        if "GROUP BY a, b" in sql:
            return QueryResult(rows=self.pairs)
        if "GROUP BY k" in sql:
            return QueryResult(rows=self.slices)
        return QueryResult(rows=self.total)


def _days_of(months: dict[str, float]) -> dict[str, int]:
    '''按月表生成整月天数，默认让期间完整性检查通过。'''

    return {month: calendar.monthrange(int(month[:4]), int(month[5:7]))[1]
            for month in months}


def _attribute(months: dict[str, float], period: str, baseline: str = "",
               **kwargs) -> tuple[str, FakeExecutor]:
    '''只跑总量和季节两步，用来隔离季节判定的输出。'''

    base = baseline or _shift_month(period, -1)
    total = [[months.get(period, 0.0), months.get(base, 0.0)]]
    executor = FakeExecutor(total=total, months=months, days=_days_of(months), **kwargs)
    output = Attribution(executor).run(metric="gmv", period=period,
                                       baseline=baseline, dimensions=())
    return output, executor


def _metric_engine(total, slices=None, pairs=None, months=None, days=None, **kwargs):
    '''带维度拆解的引擎，period 固定 2026-10，基期 2026-09。'''

    filled = months if months is not None else OCT
    executor = FakeExecutor(total=total, slices=slices, pairs=pairs,
                            months=filled, days=days or _days_of(filled), **kwargs)
    return Attribution(executor), executor


def test_rejects_unknown_metric():
    '''指标不在白名单时直接给出可选值。'''

    engine = Attribution(FakeExecutor())
    assert "不支持的指标" in engine.run(metric="profit", period="2026-10")


def test_rejects_bad_period():
    '''观察期必须是 2026-10 这种七位格式。'''

    engine = Attribution(FakeExecutor())
    assert "观察期格式" in engine.run(metric="gmv", period="2026/10")


def test_rejects_bad_baseline():
    '''对比期格式错了也要拦，不能拼进 SQL。'''

    engine = Attribution(FakeExecutor())
    assert "对比期格式" in engine.run(metric="gmv", period="2026-10", baseline="2025")


def test_rejects_reversed_period():
    '''对比期晚于观察期时没有归因意义。'''

    engine = Attribution(FakeExecutor())
    output = engine.run(metric="gmv", period="2026-10", baseline="2026-11")
    assert "必须早于观察期" in output


def test_total_missing():
    '''总量查不到就停在这一步，不去拆维度。'''

    days = {"2026-10": 31, "2026-09": 30}
    executor = FakeExecutor(total=[], days=days)
    output = Attribution(executor).run(metric="gmv", period="2026-10")
    assert "总量取数失败" in output
    assert "季节性" not in output


def test_small_change_returns_early():
    '''波动不足阈值时提前返回，不进入季节判定。'''

    days = {"2026-10": 31, "2026-09": 30}
    executor = FakeExecutor(total=[[100.0, 101.0]], days=days)
    output = Attribution(executor).run(metric="gmv", period="2026-10")
    assert "不算异动" in output
    assert "季节性" not in output


def test_slices_descending_picks_worst():
    '''下跌时按 delta 升序取前三，跌得最多的排最前。'''

    slices = [["拼多多", 200, 200], ["天猫", 500, 600], ["抖音", 100, 300]]
    engine, _ = _metric_engine(total=[[800, 1100]], slices=slices)
    output = engine.run(metric="gmv", period="2026-10", dimensions=("channel",))
    assert output.index("抖音") < output.index("天猫") < output.index("拼多多")


def test_slices_ascending_picks_best():
    '''上涨时反过来按 delta 降序，涨得最多的排最前。'''

    slices = [["拼多多", 250, 200], ["天猫", 600, 500], ["抖音", 900, 300]]
    engine, _ = _metric_engine(total=[[1750, 1000]], slices=slices)
    output = engine.run(metric="gmv", period="2026-10", dimensions=("channel",))
    assert output.index("抖音") < output.index("天猫") < output.index("拼多多")


def test_pairs_share_under_one():
    '''主因占比不到 100% 时不加反向抵消的提示。'''

    pairs = [["华东", "手机", 100, 600], ["华北", "电脑", 300, 200]]
    engine, _ = _metric_engine(total=[[400, 1000]], pairs=pairs)
    output = engine.run(metric="gmv", period="2026-10",
                        dimensions=("region", "category"))
    assert "主因组合" in output
    assert "反向抵消" not in output


def test_pairs_share_over_one():
    '''主因跌幅超过总量跌幅时说明其它组合在抵销。'''

    pairs = [["华东", "手机", 100, 600], ["华北", "电脑", 300, 200]]
    engine, _ = _metric_engine(total=[[500, 900]], pairs=pairs)
    output = engine.run(metric="gmv", period="2026-10",
                        dimensions=("region", "category"))
    assert "反向抵消" in output


def test_unknown_dimension_dropped():
    '''不在白名单里的维度被丢掉，不报错也不拼进 SQL。'''

    engine, executor = _metric_engine(total=[[800, 1100]], slices=[])
    output = engine.run(metric="gmv", period="2026-10",
                        dimensions=("channel", "colour"))
    assert "按 渠道 拆" in output
    assert all("colour" not in sql for sql in executor.sqls)


def test_dims_as_string():
    '''工具调用传进来的是逗号串时能摊平成元组。'''

    engine, _ = _metric_engine(total=[[800, 1100]], slices=[["抖音", 800, 1100]])
    output = engine({"metric": "gmv", "period": "2026-10",
                     "dims": "channel, category"})
    assert "按 渠道 拆" in output


def test_single_dim_skips_pairs():
    '''只给一个维度时不跑两维交叉。'''

    engine, executor = _metric_engine(total=[[800, 1100]], slices=[["抖音", 800, 1100]])
    output = engine.run(metric="gmv", period="2026-10", dimensions=("channel",))
    assert "主因组合" not in output
    assert all("GROUP BY a, b" not in sql for sql in executor.sqls)


def test_empty_slice_shows_no_data():
    '''维度查不到行时给提示，不让结论缺一块还没话说。'''

    engine, _ = _metric_engine(total=[[800, 1100]], slices=[])
    output = engine.run(metric="gmv", period="2026-10", dimensions=("channel",))
    assert "没有可比数据" in output


def test_order_cnt_uses_distinct():
    '''订单数不能用 SUM，必须按订单号去重计数。'''

    executor = FakeExecutor(total=[[100, 120]], days={"2026-10": 31, "2026-09": 30})
    Attribution(executor).run(metric="order_cnt", period="2026-10", dimensions=())
    assert any("COUNT(DISTINCT CASE" in sql for sql in executor.sqls)


def test_sql_error_does_not_raise():
    '''事实表查询失败只回空表，归因不该把主链路炸掉。'''

    days = {"2026-10": 31, "2026-09": 30}
    executor = FakeExecutor(days=days, error="boom")
    output = Attribution(executor).run(metric="gmv", period="2026-10")
    assert "总量取数失败" in output


def test_call_unpacks_arguments():
    '''工具调用入口把字典摊平成 run 的参数。'''

    engine, _ = _metric_engine(total=[[800, 1100]], slices=[])
    output = engine({"metric": "gmv", "period": "2026-10"})
    assert "【归因】" in output


def test_seasonal_off():
    '''关掉季节开关后不再出现季节那一行。'''

    filled = OCT
    executor = FakeExecutor(total=[[800, 1100]], slices=[["抖音", 800, 1100]],
                            months=filled, days=_days_of(filled))
    quiet = Attribution(executor, seasonal=False)
    output = quiet.run(metric="gmv", period="2026-10", dimensions=("channel",))
    assert "季节性" not in output


def test_incomplete_period_rejected():
    '''半截月不能和整月比，2026-11 只有 7 天数据。'''

    days = {"2026-11": 7, "2026-10": 31}
    executor = FakeExecutor(total=[[1779508.28, 3318012.86]], days=days,
                            months={"2026-11": 1779508.28, "2026-10": 3318012.86})
    output = Attribution(executor).run(metric="gmv", period="2026-11")
    assert "期间不完整" in output
    assert "7 天" in output
    assert "季节性" not in output


def test_complete_period_passes():
    '''两期都是整月时正常往下走。'''

    output, _ = _attribute(SEP, "2026-09")
    assert "期间不完整" not in output
    assert "季节性" in output


def test_season_consistent_gives_estimate():
    '''两年同月差异小于阈值时给扣除季节后的点估计。'''

    output, _ = _attribute(FEB, "2026-02")
    assert "两年一致" in output
    assert "真实变化 -5." in output


def test_season_between_anchors():
    '''本期变化夹在两年同月之间时按同量级处理。'''

    output, _ = _attribute(SEP, "2026-09")
    assert "介于两者之间" in output
    assert "同量级" in output


def test_season_below_lower_edge():
    '''本期比两年中较弱的一年还低时给出差额。'''

    output, _ = _attribute(MAR, "2026-03")
    assert "低于区间下沿" in output
    assert "3.2pp" in output


def test_season_above_upper_edge():
    '''本期比两年中较强的一年还高时同样给出差额。'''

    months = dict(MAR)
    months["2026-03"] = 2394021.14 * 1.80
    output, _ = _attribute(months, "2026-03")
    assert "高于区间上沿" in output


def test_season_opposite_direction():
    '''两年同月方向相反说明该月没有稳定季节形态。'''

    output, _ = _attribute(OCT, "2026-10")
    assert "两年方向相反" in output
    assert "无稳定季节形态" in output


def test_season_single_anchor():
    '''只有一年同期数据时不给判定，只说参考价值有限。'''

    months = {key: value for key, value in SEP.items() if key.startswith("2025")
              or key.startswith("2026")}
    output, _ = _attribute(months, "2026-09")
    assert "仅一年可参考" in output


def test_season_skipped_when_baseline_not_last_month():
    '''对比期不是上月时季节锚不适用，直接跳过。'''

    output, _ = _attribute(OCT, "2026-10", baseline="2025-10")
    assert "不是上月" in output
    assert "跳过校正" in output


def test_season_missing_anchors():
    '''两年同月都查不到时不做季节校正。'''

    months = {"2026-10": 3318012.86, "2026-09": 3860602.65}
    output, _ = _attribute(months, "2026-10")
    assert "缺同期数据" in output
