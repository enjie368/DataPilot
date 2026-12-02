-- ============================================================
-- DataPilot 埋点表 DDL（MySQL 8.0+ / 9.x）
-- 执行方式：mysql -u root -p datapilot_dw < scripts/ddl_trace.sql
-- 为什么第一版就要建：执行一致率 / P95 延迟 / 单次成本
-- 三个对外数字全靠这张表统计，不埋点就永远只能靠感觉说"优化了"
-- ============================================================

USE datapilot_dw;

-- ------------------------------------------------------------
-- query_trace：一次提问一行
--   读路径永远走只读账号 datapilot_ro，写路径只有这一张表，
--   靠账号权限把"只能写埋点、不能改数据"钉死在数据库层
--   recalled_tables 用 JSON 而不是逗号串：报表里能直接 JSON_LENGTH
--   prompt_version 必须落库：v1→v2 的消融对比全靠它分组
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS query_trace (
    trace_id          VARCHAR(40)   NOT NULL COMMENT '一次问数的唯一 id，形如 tr_1a2b3c4d5e6f',
    session_id        VARCHAR(40)   NOT NULL DEFAULT '' COMMENT '会话 id，W4 多轮追问靠它串起来',
    user_id           VARCHAR(40)   DEFAULT NULL COMMENT '提问人，行级权限与归因按它区分',
    question          TEXT          NOT NULL COMMENT '用户原话，badcase 复盘要看原文',
    intent            VARCHAR(20)   DEFAULT NULL COMMENT '意图分类，W4 意图识别后填',
    recalled_tables   JSON          DEFAULT NULL COMMENT '召回的表名数组，算召回率用',
    sql_final         TEXT          COMMENT '最终执行的 SQL（含自修复后的版本）',
    validation_passed TINYINT(1)    NOT NULL DEFAULT 0 COMMENT '六层校验是否全过',
    retry_count       INT           NOT NULL DEFAULT 0 COMMENT '自修复改了几轮',
    exec_ok           TINYINT(1)    NOT NULL DEFAULT 0 COMMENT 'SQL 是否执行成功',
    row_count         INT           NOT NULL DEFAULT 0 COMMENT '结果行数',
    latency_ms        INT           NOT NULL DEFAULT 0 COMMENT '端到端耗时，P95 用它算',
    prompt_tokens     INT           NOT NULL DEFAULT 0 COMMENT '输入 token',
    completion_tokens INT           NOT NULL DEFAULT 0 COMMENT '输出 token',
    cost_cny          DECIMAL(10,6) NOT NULL DEFAULT 0 COMMENT '单次成本，单位元',
    prompt_version    VARCHAR(20)   NOT NULL DEFAULT '' COMMENT '提示词版本 v1/v2，消融分组键',
    feedback          TINYINT       NOT NULL DEFAULT 0 COMMENT '-1 踩 / 0 无 / 1 赞',
    created_at        DATETIME      NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '落库时间',
    PRIMARY KEY (trace_id),
    KEY idx_created (created_at),
    KEY idx_session (session_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='问数埋点：一次提问一行';
