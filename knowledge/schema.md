# 电商数仓 schema 知识卡片（datapilot_dw）

> 本文件会被切片、向量化后存进 Chroma 的 `schema` 知识库，是 NL2SQL 生成 SQL 时唯一的表结构依据。
> 写法约定：每节都写全表名，不用「这张表」「它」这类指代，保证被切成片之后仍然独立可读。

## 一、库表总览

`datapilot_dw` 是星型模型：1 张事实表 + 3 张维度表。数据范围 2024-01-01 ~ 2026-11-07。

| 表名 | 类型 | 行数 | 一句话 |
|---|---|---|---|
| `dwd_order_item` | 事实表 | 69902 | 订单明细，粒度 = 一个订单中的一个商品 |
| `dim_product` | 维度表 | 80 | 商品，5 个一级品类 × 16 个 SKU |
| `dim_user` | 维度表 | 500 | 用户，含地区（行级权限依据） |
| `dim_date` | 维度表 | 1042 | 日期，预置年 / 季度 / 月 / 星期 / 是否周末 |

四张表只能通过 `date_key`、`product_key`、`user_key` 三个键关联，没有其他关联路径。

## 二、dwd_order_item（订单明细事实表）

粒度：一行 = 一个订单中的一个商品。同一个 `order_no` 可能有多行（一单买 1~3 种商品），所以**行数不等于订单数**。

| 字段 | 类型 | 含义 | 取值与注意 |
|---|---|---|---|
| `item_id` | BIGINT | 明细主键 | 自增，无业务含义 |
| `order_no` | VARCHAR(32) | 订单号 | 形如 `SO00001234`，同一单多行重复。算订单数必须 `COUNT(DISTINCT order_no)` |
| `product_key` | INT | 商品 | 关联 `dim_product.product_key` |
| `user_key` | INT | 下单用户 | 关联 `dim_user.user_key` |
| `date_key` | INT | 下单日期 | 关联 `dim_date.date_key`，形如 `20261027` |
| `channel` | VARCHAR(20) | 下单渠道 | `抖音` / `天猫` / `京东`，直接存在事实表上（退化维度） |
| `quantity` | INT | 件数 | 1 ~ 3 |
| `unit_price` | DECIMAL(10,2) | 成交单价 | 单位元，已含促销浮动，与 `list_price`（标价）不同 |
| `discount_amt` | DECIMAL(10,2) | 该行优惠金额 | 0 ~ 单价×件数×15% |
| `gmv` | DECIMAL(12,2) | 成交金额 | **生成列**，由数据库算：`quantity * unit_price - discount_amt`。只读，写入会报 3105 |
| `order_status` | VARCHAR(20) | 订单状态 | `paid` 已支付 / `refunded` 已退款 / `cancelled` 已取消 |
| `created_at` | DATETIME | 下单时间 | 精确到分钟 |

**dwd_order_item 的四个坑**

1. `gmv` 是生成列，直接 `SUM(f.gmv)`。写成 `SUM(quantity * unit_price)` 会漏掉 `discount_amt`，金额偏高且不报错。
2. 订单数用 `COUNT(DISTINCT f.order_no)`，`COUNT(*)` 得到的是明细行数（约 1.5 倍）。
3. 退款行（`order_status = 'refunded'`）仍保留原始 `gmv`，不置零。所有金额口径都要显式加 `order_status = 'paid'` 过滤。
4. 一个用户一单可买多个品类，所以要按品类拆分必须走 `product_key` 关联，不能按订单聚合。

## 三、dim_product（商品维度表）

| 字段 | 类型 | 含义 | 取值 |
|---|---|---|---|
| `product_key` | INT | 代理键 | 1 ~ 80 |
| `product_name` | VARCHAR(100) | 商品名 | 形如 `手机旗舰机01`、`食品零食07` |
| `category` | VARCHAR(50) | 一级品类 | `手机` / `服饰` / `家电` / `食品` / `美妆`（共 5 个） |
| `sub_category` | VARCHAR(50) | 二级品类 | 手机：旗舰机 / 中端机 / 折叠屏；服饰：T恤 / 外套 / 裤装；家电：冰箱 / 洗衣机 / 空调；食品：零食 / 饮料 / 粮油；美妆：护肤 / 彩妆 / 香水 |
| `list_price` | DECIMAL(10,2) | 标价 | 见下方价格区间 |

**一级品类价格区间**（判断「这个数字量级对不对」时用）

| 品类 | 标价区间（元） | SKU 数 |
|---|---|---|
| 手机 | 2999 ~ 8999 | 16 |
| 家电 | 1299 ~ 6999 | 16 |
| 服饰 | 79 ~ 899 | 16 |
| 美妆 | 69 ~ 899 | 16 |
| 食品 | 9 ~ 199 | 16 |

手机单价是食品的 30 倍以上，所以 GMV 天然被手机和家电主导，按行数看和按金额看会得到完全不同的结论。

**dim_product 的坑**：`list_price` 是标价，实际成交看 `dwd_order_item.unit_price`。按 `list_price` 算销售额会偏高。

## 四、dim_user（用户维度表）

| 字段 | 类型 | 含义 | 取值 |
|---|---|---|---|
| `user_key` | INT | 代理键 | 1 ~ 500 |
| `user_name` | VARCHAR(50) | 昵称 | 形如 `用户0001` |
| `register_date` | DATE | 注册日期 | 2024-01-01 ~ 2026-07 之间，算新客用 |
| `register_channel` | VARCHAR(20) | 注册来源 | `抖音` / `天猫` / `京东` |
| `province` | VARCHAR(20) | 省 | 上海 / 江苏 / 浙江 / 安徽 / 北京 / 天津 / 河北 / 山西 / 广东 / 广西 / 福建 / 海南 / 云南 / 四川 / 贵州 / 重庆 |
| `city` | VARCHAR(20) | 市 | 合成数据，形如 `江苏开发区` |
| `region` | VARCHAR(10) | 大区 | `华东` / `华北` / `华南` / `西南`，**行级权限的过滤依据** |

**大区与省份对照**

| region | 包含省份 |
|---|---|
| 华东 | 上海、江苏、浙江、安徽 |
| 华北 | 北京、天津、河北、山西 |
| 华南 | 广东、广西、福建、海南 |
| 西南 | 云南、四川、贵州、重庆 |

**dim_user 的坑**：`register_channel` 是注册来源，`dwd_order_item.channel` 是下单渠道，两者是不同概念，不能互相替代。

## 五、dim_date（日期维度表）

| 字段 | 类型 | 含义 | 取值 |
|---|---|---|---|
| `date_key` | INT | 代理键 | `20261027` 形式 |
| `full_date` | DATE | 完整日期 | 2024-01-01 ~ 2026-11-07 |
| `year_num` | SMALLINT | 年 | 2024 / 2025 / 2026 |
| `quarter_num` | TINYINT | 季度 | 1 ~ 4 |
| `month_num` | TINYINT | 月 | 1 ~ 12 |
| `yyyy_mm` | CHAR(7) | 年月字符串 | 形如 `2026-10`，按月聚合直接用 |
| `day_of_week` | TINYINT | 星期 | 1 = 周一 … 7 = 周日（ISO 周，周一为第一天） |
| `is_weekend` | TINYINT | 是否周末 | 1 = 周末，0 = 工作日 |

**dim_date 的坑**：`yyyy_mm` 是字符串 `'2026-10'`，不是日期类型。不要写 `DATE_FORMAT(created_at, '%Y-%m')` 现算——既慢又容易被模型写错格式，直接 `WHERE d.yyyy_mm = '2026-10'`。

## 六、标准 JOIN 骨架

```sql
SELECT p.category, SUM(f.gmv) AS gmv
FROM dwd_order_item f
JOIN dim_product p ON p.product_key = f.product_key
JOIN dim_user    u ON u.user_key    = f.user_key
JOIN dim_date    d ON d.date_key    = f.date_key
WHERE d.yyyy_mm = '2026-10'
  AND f.order_status = 'paid'
GROUP BY p.category;
```

只用事实表能回答的问题（渠道、件数、单价）不必 JOIN；一旦涉及品类、地区、月份，必须按上面三个键 JOIN。

## 七、常见问法对应字段

| 用户说法 | 实际取 |
|---|---|
| 卖了多少 / 成交额 / 流水 / 营收 | `SUM(f.gmv)`，过滤 `paid` |
| 多少单 / 单量 | `COUNT(DISTINCT f.order_no)` |
| 多少人买 / 买家数 | `COUNT(DISTINCT f.user_key)` |
| 哪个品类 / 什么品类 | `dim_product.category` |
| 哪个区 / 华东区 | `dim_user.region` |
| 哪个省 / 哪个城市 | `dim_user.province` / `dim_user.city` |
| 哪个渠道 | `dwd_order_item.channel` |
| 上个月 / 最近一个月 | 数据最新日是 2026-11-07，上一完整月 = `yyyy_mm = '2026-10'` |
| 去年同月 | `yyyy_mm = '2025-10'` |

## 八、数据不支持的问题

库里没有这些信息，遇到时必须说明「数据不支持」，不要编造字段或表：

流量与转化（曝光、点击、UV、PV、转化率）、库存、商品成本与毛利、退款金额（只有状态，无退款金额字段）、优惠券与营销活动、物流与配送、用户年龄性别、竞品数据。
