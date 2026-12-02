-- ============================================================
-- DataPilot 电商数仓 DDL（MySQL 8.0+ / 9.x）
-- 执行方式：进 mysql 客户端后 source 本文件，见教学说明
-- ============================================================

-- 建库：utf8mb4 才能存中文和 emoji，0900_ai_ci 是 8.0 之后的默认排序规则
CREATE DATABASE IF NOT EXISTS datapilot_dw
    DEFAULT CHARACTER SET utf8mb4
    COLLATE utf8mb4_0900_ai_ci;

-- 切到新库，后面的建表都落在这里
USE datapilot_dw;

-- ------------------------------------------------------------
-- 1. 日期维度：一年 365 行，预先算好"第几季度/第几周/是否周末"
--    为什么要这张表：归因分析要按周、按季度聚合，也要排除周末波动
--    如果每次查询都现算，SQL 会变长、变慢，模型也更容易写错
-- ------------------------------------------------------------
CREATE TABLE dim_date (
    date_key    INT      NOT NULL COMMENT '代理键，形如 20261027',
    full_date   DATE     NOT NULL COMMENT '完整日期',
    year_num    SMALLINT NOT NULL COMMENT '年',
    quarter_num TINYINT  NOT NULL COMMENT '季度 1-4',
    month_num   TINYINT  NOT NULL COMMENT '月 1-12',
    yyyy_mm  CHAR(7)  NOT NULL COMMENT '2026-10，按月聚合时直接用，不用拼字符串',
    day_of_week TINYINT  NOT NULL COMMENT '1=周一 ... 7=周日',
    is_weekend  TINYINT  NOT NULL COMMENT '1=周末',
    PRIMARY KEY (date_key)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='日期维度';

-- ------------------------------------------------------------
-- 2. 商品维度
--    product_key 是"代理键"（自增数字），与业务编码解耦
--    好处：商品改名只改这一行，不动订单事实表
-- ------------------------------------------------------------
CREATE TABLE dim_product (
    product_key  INT           NOT NULL AUTO_INCREMENT COMMENT '代理键',
    product_name VARCHAR(100)  NOT NULL COMMENT '商品名',
    category     VARCHAR(50)   NOT NULL COMMENT '一级品类：手机/服饰/家电',
    sub_category VARCHAR(50)   NOT NULL COMMENT '二级品类',
    list_price   DECIMAL(10,2) NOT NULL COMMENT '标价，用于和成交价比对',
    PRIMARY KEY (product_key),
    KEY idx_category (category)          -- 按品类聚合是最高频操作，先建索引
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='商品维度';

-- ------------------------------------------------------------
-- 3. 用户维度
--    region 这个字段要记住：阶段③ 的行级权限靠它过滤
--    （华东区经理只能看 region='华东'，且必须由代码强制注入，不能靠提示词）
-- ------------------------------------------------------------
CREATE TABLE dim_user (
    user_key         INT         NOT NULL AUTO_INCREMENT COMMENT '代理键',
    user_name        VARCHAR(50) NOT NULL COMMENT '昵称',
    register_date    DATE        NOT NULL COMMENT '注册日期，算新老客用',
    register_channel VARCHAR(20) NOT NULL COMMENT '抖音/天猫/京东',
    province         VARCHAR(20) NOT NULL COMMENT '省',
    city             VARCHAR(20) NOT NULL COMMENT '市',
    region           VARCHAR(10) NOT NULL COMMENT '华东/华北/华南/西南，行级权限依据',
    PRIMARY KEY (user_key),
    KEY idx_region (region)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='用户维度';

-- ------------------------------------------------------------
-- 4. 订单明细事实表
--    粒度（grain）：一行 = 一个订单中的一个商品
--    为什么不是"一行一个订单"：一个订单可能同时含手机和衣服，
--    按订单存就无法按品类拆分，而"哪个品类跌最多"正是核心场景
--
--    gmv 是「生成列」，由数据库自己算，写入时不能赋值：
--      GENERATED ALWAYS AS (...) STORED → 结果真实存盘，可建索引
--    意义：GMV 口径写进数据库约束，人插数据、大模型生成 SQL 都篡改不了
-- ------------------------------------------------------------
CREATE TABLE dwd_order_item (
    item_id      BIGINT        NOT NULL AUTO_INCREMENT COMMENT '事实表代理键',
    order_no     VARCHAR(32)   NOT NULL COMMENT '订单号，一单可含多行',
    product_key  INT           NOT NULL COMMENT '外键 → dim_product',
    user_key     INT           NOT NULL COMMENT '外键 → dim_user',
    date_key     INT           NOT NULL COMMENT '外键 → dim_date（下单日）',
    channel      VARCHAR(20)   NOT NULL COMMENT '退化维度：抖音/天猫/京东',
    quantity     INT           NOT NULL COMMENT '件数',
    unit_price   DECIMAL(10,2) NOT NULL COMMENT '成交单价',
    discount_amt DECIMAL(10,2) NOT NULL DEFAULT 0.00 COMMENT '该行优惠金额',
    gmv          DECIMAL(12,2) GENERATED ALWAYS AS
                 (quantity * unit_price - discount_amt) STORED COMMENT '成交金额，口径锁定',
    order_status VARCHAR(20)   NOT NULL COMMENT 'paid/refunded/cancelled，算 GMV 要过滤',
    created_at   DATETIME      NOT NULL COMMENT '下单时间',
    PRIMARY KEY (item_id),
    KEY idx_date (date_key),
    KEY idx_user (user_key),
    KEY idx_product (product_key),
    KEY idx_order (order_no)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
  COMMENT='订单明细事实表（粒度=一个订单中的一个商品）';
