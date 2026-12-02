# 指标口径字典（datapilot_dw）

> 本文件是「同一句话、不同算法」的唯一仲裁依据。生成 SQL 前先查这里，口径没定义就反问，不许自己发明。
> 约定：每个指标写清 定义 / 公式 / 依赖字段 / 别名 / 陷阱。别名用来接住业务口语，向量检索靠它命中。

## 一、已定义指标总表

| 指标 | 版本 | 一句话定义 | 依赖 |
|---|---|---|---|
| GMV | v1（默认） | 支付成功订单的成交金额合计 | `dwd_order_item.gmv` |
| GMV | v2（财务口径） | 成交金额合计，含退款单 | 同上 |
| 订单数 | v1 | 去重订单号数量 | `order_no` |
| 买家数 | v1 | 去重下单用户数 | `user_key` |
| 客单价 AOV | v1 | GMV ÷ 订单数 | `gmv`、`order_no` |
| 商品均价 | v1 | 成交额 ÷ 销量，即每件多少钱 | `gmv`、`quantity` |
| 退款率 | v1 | 退款明细行 ÷ 全部明细行 | `order_status` |
| 新客 | v1 | 注册 30 天内下单的用户 | `register_date`、`date_key` |
| 复购率 | v1 | 90 天内下过 2 笔及以上订单 | `order_no`、`date_key` |
| 复购率 | v2 | 跨自然月下过 2 笔及以上订单 | 同上 |
| 环比 MoM | v1 | (本月 − 上月) ÷ 上月 | `yyyy_mm` |
| 同比 YoY | v1 | (本月 − 去年同月) ÷ 去年同月 | `yyyy_mm` |

## 二、GMV

**定义**：成交总额。用户口语里的「卖了多少钱」「成交额」「流水」「销售额」「营收」全部指 GMV。

**v1（默认口径）**：只算支付成功的订单，不含退款与取消。

```sql
SUM(f.gmv)  -- 并且 WHERE f.order_status = 'paid'
```

**v2（财务口径）**：不过滤状态，退款单也计入，用于和财务对账。

**冲突处理**：用户只说「GMV」时用 v1，并在答案里注明「口径：仅 paid」。用户明确说「财务口径 / 含退款」时才用 v2，且必须标注版本。

**陷阱**：
- `gmv` 是生成列（`quantity * unit_price - discount_amt`），直接求和。手写 `SUM(quantity * unit_price)` 会漏优惠，金额偏高。
- 退款行的 `gmv` 不会被置零，必须靠 `order_status` 过滤。

## 三、订单数

**定义**：去重订单号数量，不是明细行数。

```sql
COUNT(DISTINCT f.order_no) AS order_cnt
```

**别名**：多少单、单量、订单量、成交量。

**陷阱**：`COUNT(*)` 得到的是明细行数，平均是订单数的 1.5 倍（一单可含 1~3 个商品）。

## 四、买家数

**定义**：当期有支付订单的去重用户数。

```sql
COUNT(DISTINCT f.user_key) AS buyer_cnt  -- WHERE order_status = 'paid'
```

**别名**：多少人买、下单人数、购买用户数。不等于注册用户总数（注册表没有「活跃」概念）。

## 五、客单价 AOV

**定义**：GMV ÷ 订单数。

```sql
SUM(f.gmv) / COUNT(DISTINCT f.order_no) AS aov
```

**别名**：客单、客单价、平均订单金额、单均消费。

**陷阱**：分母必须是去重订单数。除以明细行数会系统性低估约三分之一。

**易混：客单价 ≠ 商品均价。** 客单价的单位是「每单多少钱」，商品均价的单位是「每件多少钱」，一单可以有多件，所以客单价通常明显高于商品均价。问「平均成交单价 / 均价 / 件单价 / 平均售价」时不要用客单价顶替，也不要用 `AVG(unit_price)` 顶替。

### 商品均价（平均成交单价）

**定义**：每件商品的平均成交价，成交额 ÷ 销量。

```sql
ROUND(SUM(f.gmv) / SUM(f.quantity), 2) AS avg_price  -- 并且 WHERE order_status = 'paid'
```

**别名**：平均成交单价、均价、件单价、平均售价、平均价格、平均单价、单品均价。

**陷阱**：
- **不是 `AVG(f.unit_price)`**。那是「每一明细行单价的算术平均」，一笔多件的大单和一笔一件的小单权重相同，结果会偏高。实测 2026-10 手机品类（全渠道全型号）：`SUM(gmv)/SUM(quantity)` = 5316.93，`AVG(unit_price)` = 5811.70，偏高 9.3%。
- **不是客单价 AOV**。AOV 的分母是去重订单数，商品均价的分母是销量件数，两者数量级不同。
- 分母是 `SUM(f.quantity)`，不是 `COUNT(*)`，也不是 `COUNT(DISTINCT f.order_no)`。
- 用户给了维度（渠道 / 品类 / 区域）就按维度分组算，不要直接给一个全局均价。

## 六、退款率

**定义**：退款明细行 ÷ 全部明细行（含取消）。

```sql
SUM(f.order_status = 'refunded') / COUNT(*) * 100 AS refund_rate_pct
```

**别名**：退货率、退款比例。

**陷阱**：库里没有退款金额字段，只能按行数算，无法回答「退了多少钱」。

**陷阱：金额和退款率出现在同一个 SQL 里时，不许加 `WHERE order_status = 'paid'`。**

退款率要求分子分母都含全部状态，而 GMV 默认只算 paid。两者同查时，正确做法是**状态不进 WHERE，用 CASE 在指标里过滤**——一旦加了 `WHERE order_status = 'paid'`，分子里的 refunded 行已经被过滤掉，退款率必然恒等于 0.00。

```sql
SELECT f.channel,
       ROUND(SUM(CASE WHEN f.order_status = 'paid' THEN f.gmv END), 2) AS gmv,
       ROUND(SUM(f.order_status = 'refunded') / COUNT(*) * 100, 2) AS refund_rate_pct
FROM dwd_order_item f
JOIN dim_date d ON d.date_key = f.date_key
WHERE d.yyyy_mm = '2026-10'
GROUP BY f.channel
ORDER BY f.channel
```

**错误样本**（盲测实际跑出来的写法）：`WHERE order_status = 'paid'` 配 `SUM(f.order_status = 'refunded') / COUNT(*) * 100`，三个渠道退款率全是 `0.00`。同一条件下正确值为抖音 8.10 / 天猫 6.52 / 京东 8.93。

**判断口诀**：一个 SQL 里只要出现「退款率 / 退款比例 / 退货率」，状态条件就不能进 `WHERE`，全部改写成 `SUM(CASE WHEN ...)`。

## 七、新客

**定义**：注册日期在下单日期前 30 天内（含当日）的用户，其订单记为「新客订单」。

```sql
DATEDIFF(d.full_date, u.register_date) BETWEEN 0 AND 30
```

**别名**：新用户、拉新、新客首单。
**变体**：「首单」= 该用户全生命周期第一笔 paid 订单，需要按 `user_key` 取 `MIN(created_at)`，与新客是两件事。

## 八、复购率（**两个口径冲突，必须反问**）

| 版本 | 定义 | 公式 |
|---|---|---|
| v1 | 观察期内，下过 2 笔及以上 paid 订单的用户 / 有 paid 订单的用户 | 90 天窗口 |
| v2 | 跨自然月下过 2 笔及以上 paid 订单的用户 / 有 paid 订单的用户 | 按月去重 |

**两者的结果差异明显**（短周期内买两次的人和跨月买两次的人不是同一批），所以遇到「复购率」必须反问用户按哪个口径，**不许默认选一个**。这是系统 `need_clarify` 的典型场景。

## 九、环比与同比

**环比 MoM**：`(本月 − 上月) ÷ 上月 × 100%`
**同比 YoY**：`(本月 − 去年同月) ÷ 去年同月 × 100%`

```sql
ROUND((curr - prev) / NULLIF(prev, 0) * 100, 2) AS mom_pct
```

**陷阱**：
- 分母为 0 时必须用 `NULLIF(prev, 0)`，否则整行结果为 NULL 或报错。
- 「上个月」相对数据最新日 2026-11-07 计算，指 2026-10（完整月），不是 2026-11（只有 7 天）。
- 环比只看两个月，不要顺手算全年 12 个月。

## 十、维度口径

| 维度 | 口径 | 注意 |
|---|---|---|
| 渠道 | `dwd_order_item.channel`：抖音 / 天猫 / 京东 | 下单渠道，不是用户注册渠道 `dim_user.register_channel` |
| 地区 | `dim_user.region`：华东 / 华北 / 华南 / 西南 | 用户所属大区，不是收货地址 |
| 品类 | `dim_product.category`：手机 / 服饰 / 家电 / 食品 / 美妆 | 只有 5 个一级品类，没有「数码」「3C」这类别名，映射到手机或家电 |
| 时间 | `dim_date.yyyy_mm`：`'YYYY-MM'` 字符串 | 不要用 `DATE_FORMAT` 现算 |

## 十一、无法计算的指标

以下指标在本库无数据支撑，必须回答「数据不支持」，禁止用相近字段凑：

转化率 / 曝光 / 点击 / UV / PV / 库存 / 毛利率 / 净利润 / 退款金额 / 优惠券核销 / 物流时效 / DAU / MAU / 用户留存（无登录表）/ 商品评分。
