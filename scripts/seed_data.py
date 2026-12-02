'''给 datapilot_dw 灌入日期 / 商品 / 用户 / 订单明细四张表。

用法（在项目根目录执行）：
    python scripts/seed_data.py

三个设计要点：
  1. 幂等 —— 每次先 TRUNCATE 再灌，随机种子固定，重复跑结果完全一致
  2. 批量插入 —— 用 executemany 分块提交，2 万行几秒完成
  3. 埋了一个已知答案 —— 2026-10 的"华东 + 手机 "刻意砍掉 55%，
     供后面的评测集当标准答案（GT, ground truth）。
     没有 GT，评测就是自说自话。
'''

from __future__ import annotations

import random
import sys
import time
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pymysql

# 直接 python scripts/seed_data.py 时，sys.path[0] 是 scripts/，项目根不在里面，
# 于是 import config 会失败。手动把项目根插到最前面解决。
BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

from config.settings import get_settings  # noqa: E402

# ---------------- 可调参数：想改数据量只动这里 ----------------
SEED = 20261108                        # 固定种子，保证可复现
START_DATE = date(2024, 1, 1)          # 数据起点
END_DATE = date(2026, 11, 7)           # 昨天；这样"上个月"= 2026-10，是完整月份
N_USERS = 500
N_PRODUCTS = 80
N_ORDER_ITEMS = 70_000
BATCH = 1000                           # 每批 executemany 的行数

# 5 个一级品类，每个带 3 个二级品类和价格区间
# 价格区间故意差得很大（食品 9 元 → 手机 8999 元），这样 GMV 会被手机主导，
# 归因分析才有"哪个品类拖累最多"的可讲之处
CATALOG = {
    "手机": {"subs": ["旗舰机", "中端机", "折叠屏"], "price": (2999, 8999)},
    "服饰": {"subs": ["T恤", "外套", "裤装"], "price": (79, 899)},
    "家电": {"subs": ["冰箱", "洗衣机", "空调"], "price": (1299, 6999)},
    "食品": {"subs": ["零食", "饮料", "粮油"], "price": (9, 199)},
    "美妆": {"subs": ["护肤", "彩妆", "香水"], "price": (69, 899)},
}

# 地区 → (省份列表, 用户占比)。region 是行级权限的依据，必须存在
REGIONS = {
    "华东": (["上海", "江苏", "浙江", "安徽"], 0.40),
    "华北": (["北京", "天津", "河北", "山西"], 0.25),
    "华南": (["广东", "广西", "福建", "海南"], 0.22),
    "西南": (["云南", "四川", "贵州", "重庆"], 0.13),
}

# 渠道占比：抖音最高，符合近两年电商现实
CHANNELS = [("抖音", 0.42), ("天猫", 0.33), ("京东", 0.25)]

CHANNEL_NAMES = [c[0] for c in CHANNELS]
CHANNEL_WEIGHTS = [c[1] for c in CHANNELS]
STATUS_NAMES = ["paid", "refunded", "cancelled"]
STATUS_WEIGHTS = [0.88, 0.08, 0.04]     # 88% 成交，8% 退款，4% 取消


def build_dates() -> list[tuple]:
    '''生成日期维度：一行一天，把"第几季度/是否周末"预先算好。

    为什么不在查询时用函数现算：NL2SQL 生成的 SQL 越短越稳，
    维度表里直接有 yyyy_mm、is_weekend，模型就不用写 DATE_FORMAT。
    '''
    rows = []
    d = START_DATE
    while d <= END_DATE:
        iso = d.isoweekday()             # 1=周一 ... 7=周日
        rows.append((
            int(d.strftime("%Y%m%d")),   # date_key：20261027 这种整数，比字符串好排序
            d,
            d.year,
            (d.month - 1) // 3 + 1,      # 1-12 月 → 1-4 季
            d.month,
            d.strftime("%Y-%m"),         # 注意列名叫 yyyy_mm，不能叫 year_month（MySQL 关键字）
            iso,
            1 if iso >= 6 else 0,
        ))
        d += timedelta(days=1)
    return rows


def build_products(rng: random.Random) -> list[tuple]:
    '''生成 80 个商品：5 个品类 × 16 个。'''
    rows = []
    key = 1
    per_cat = N_PRODUCTS // len(CATALOG)
    for cat, cfg in CATALOG.items():
        lo, hi = cfg["price"]
        for i in range(per_cat):
            sub = cfg["subs"][i % len(cfg["subs"])]
            # 名字里带品类和二级品类，方便肉眼核对，也方便向量检索做关键词匹配
            name = f"{cat}{sub}{i + 1:02d}"
            price = Decimal(str(round(rng.uniform(lo, hi), 2)))
            rows.append((key, name, cat, sub, price))
            key += 1
    return rows


def build_users(rng: random.Random) -> list[tuple]:
    '''生成 500 个用户。region 按 REGIONS 里的占比分布（华东最多）。'''
    rows = []
    region_names = list(REGIONS)
    weights = [REGIONS[r][1] for r in region_names]
    for k in range(1, N_USERS + 1):
        region = rng.choices(region_names, weights=weights, k=1)[0]
        prov = rng.choice(REGIONS[region][0])
        city = f"{prov}{rng.choice(['城区', '开发区'])}"     # 合成数据，不追真实行政区划
        reg_date = START_DATE + timedelta(days=rng.randint(0, 900))
        channel = rng.choices(CHANNEL_NAMES, weights=CHANNEL_WEIGHTS, k=1)[0]
        rows.append((k, f"用户{k:04d}", reg_date, channel, prov, city, region))
    return rows


def date_weight(d: date) -> float:
    '''决定某一天被抽中"下单"的权重：周末高、大促月高、春节低。

    有波动才像真实数据；平铺直叙的随机数会让"环比"永远接近 0，
    归因分析就没什么可分析的。
    '''
    w = 1.0
    if d.isoweekday() >= 6:
        w *= 1.5                          # 周末下单多
    if d.month in (6, 11, 12):
        w *= 1.8                          # 618 / 双11 / 双12
    if d.month == 2:
        w *= 0.7                          # 春节淡季
    return w


def build_orders(rng, dates, products, users) -> list[tuple]:
    '''生成订单明细：一行 = 一个订单里的一个商品（这是 D1 定下的粒度）。'''
    keys = [r[0] for r in dates]
    wts = [date_weight(r[1]) for r in dates]
    date_by_key = {r[0]: r[1] for r in dates}

    rows: list[tuple] = []
    seq = 0
    while len(rows) < N_ORDER_ITEMS:
        seq += 1
        order_no = f"SO{seq:08d}"
        user = rng.choice(users)
        date_key = rng.choices(keys, weights=wts, k=1)[0]
        order_date = date_by_key[date_key]
        channel = rng.choices(CHANNEL_NAMES, weights=CHANNEL_WEIGHTS, k=1)[0]

        # 一单买 1~3 种商品：60% 买 1 种。这就是"订单≠明细行"的来源
        n_items = rng.choices([1, 2, 3], weights=[0.6, 0.3, 0.1], k=1)[0]
        picked = rng.sample(products, k=n_items)

        for product_key, _name, _cat, _sub, list_price in picked:
            qty = rng.choices([1, 2, 3], weights=[0.8, 0.15, 0.05], k=1)[0]
            # 成交价 = 标价 × 0.85~1.05 的浮动（模拟真实促销折扣）
            unit_price = (list_price * Decimal(str(round(rng.uniform(0.85, 1.05), 4)))).quantize(Decimal("0.01"))
            # 优惠金额最多 15%，注意 gmv 由数据库生成列算，这里绝不能写 gmv
            discount = (unit_price * qty * Decimal(str(round(rng.uniform(0, 0.15), 4)))).quantize(Decimal("0.01"))
            status = rng.choices(STATUS_NAMES, weights=STATUS_WEIGHTS, k=1)[0]
            created = datetime.combine(order_date, datetime.min.time()) + timedelta(
                hours=rng.randint(0, 23), minutes=rng.randint(0, 59)
            )
            rows.append((
                order_no, product_key, user[0], date_key, channel,
                qty, unit_price, discount, status, created,
            ))
    return rows[:N_ORDER_ITEMS]


def plant_anomaly(rng, rows, users, products) -> list[tuple]:
    '''在 2026-10 的"华东 + 手机"上砍掉 55% 的订单行。

    为什么刻意埋一个坑：
      后面评测集要问"上个月华东区哪个品类 GMV 环比跌最多"、
      "为什么跌"。如果数据是均匀随机的，答案就是"没有明显变化"，
      评测集无法判定对错，项目最核心的归因能力就没法验证。
      埋一个确定答案，才算有 GT（ground truth，标准答案）。
    '''
    user_region = {u[0]: u[6] for u in users}
    prod_cat = {p[0]: p[2] for p in products}

    kept = []
    dropped = 0
    for r in rows:
        if (str(r[3])[:6] == "202610"              # 2026 年 10 月
                and user_region[r[2]] == "华东"
                and prod_cat[r[1]] == "手机"):
            if rng.random() < 0.55:
                dropped += 1
                continue
        kept.append(r)
    print(f"  刻意丢弃 {dropped} 行（2026-10 / 华东 / 手机 ）")
    return kept


VERIFY_SQL = """
SELECT p.category,
       SUM(CASE WHEN d.yyyy_mm = '2026-09' THEN f.gmv ELSE 0 END) AS gmv_09,
       SUM(CASE WHEN d.yyyy_mm = '2026-10' THEN f.gmv ELSE 0 END) AS gmv_10
FROM dwd_order_item f
JOIN dim_product p ON p.product_key = f.product_key
JOIN dim_user    u ON u.user_key    = f.user_key
JOIN dim_date    d ON d.date_key    = f.date_key
WHERE u.region = '华东'
  AND f.order_status = 'paid'
  AND d.yyyy_mm IN ('2026-09', '2026-10')
GROUP BY p.category
"""


def print_answer(rows) -> None:
    '''把"标准答案"直接打印出来，让人一眼确认坑埋成功了。'''
    stats = []
    for cat, g9, g10 in rows:
        g9, g10 = float(g9 or 0), float(g10 or 0)
        ratio = (g10 - g9) / g9 * 100 if g9 else 0.0
        stats.append((cat, g9, g10, ratio))

    print("\n【标准答案自检】2026-10 华东区各品类 GMV 环比（只算 paid）")
    print(f"{'品类':<4}{'9月':>14}{'10月':>14}{'环比':>10}")
    for cat, g9, g10, ratio in sorted(stats, key=lambda x: x[3]):
        print(f"{cat:<4}{g9:>14,.0f}{g10:>14,.0f}{ratio:>9.1f}%")

    if stats:
        worst = min(stats, key=lambda x: x[3])
        print(f"\n跌最多：{worst[0]}  {worst[3]:.1f}%   ← 这就是评测集的 GT")


def insert_many(cur, sql: str, rows: list[tuple]) -> None:
    '''分块 executemany：2 万行分 20 批发，而不是 2 万次网络往返。'''
    total = len(rows)
    for i in range(0, total, BATCH):
        cur.executemany(sql, rows[i:i + BATCH])
        print(f"    写入 {min(i + BATCH, total)}/{total}", end="\r")
    print()


def main() -> None:
    rng = random.Random(SEED)
    cfg = get_settings()

    print("生成数据中...")
    dates = build_dates()
    products = build_products(rng)
    users = build_users(rng)
    rows = build_orders(rng, dates, products, users)
    rows = plant_anomaly(rng, rows, users, products)
    print(f"  dim_date {len(dates)} 行 | dim_product {len(products)} 行 | "
          f"dim_user {len(users)} 行 | dwd_order_item {len(rows)} 行")

    conn = pymysql.connect(
        host=cfg.db_host, port=cfg.db_port,
        user=cfg.db_user, password=cfg.db_password.get_secret_value(),
        database=cfg.db_name, charset="utf8mb4",
        autocommit=False,                  # 全部成功才 commit，中途报错整体回滚
    )
    t0 = time.perf_counter()
    try:
        with conn.cursor() as cur:
            # TRUNCATE 而不是 DELETE：更快，且会把 AUTO_INCREMENT 归零，保证重复跑结果一致
            for table in ("dwd_order_item", "dim_user", "dim_product", "dim_date"):
                cur.execute(f"TRUNCATE TABLE {table}")

            insert_many(cur, (
                "INSERT INTO dim_date "
                "(date_key, full_date, year_num, quarter_num, month_num, yyyy_mm, day_of_week, is_weekend) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s)"
            ), dates)
            insert_many(cur, (
                "INSERT INTO dim_product "
                "(product_key, product_name, category, sub_category, list_price) "
                "VALUES (%s,%s,%s,%s,%s)"
            ), products)
            insert_many(cur, (
                "INSERT INTO dim_user "
                "(user_key, user_name, register_date, register_channel, province, city, region) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s)"
            ), users)
            insert_many(cur, (
                "INSERT INTO dwd_order_item "
                "(order_no, product_key, user_key, date_key, channel, quantity, "
                " unit_price, discount_amt, order_status, created_at) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)"
            ), rows)

            cur.execute(VERIFY_SQL)
            result = cur.fetchall()
        conn.commit()
    except Exception:
        conn.rollback()                    # 出错不留半截数据
        raise
    finally:
        conn.close()

    print(f"灌数完成，用时 {time.perf_counter() - t0:.2f}s")
    print_answer(result)


if __name__ == "__main__":
    main()
