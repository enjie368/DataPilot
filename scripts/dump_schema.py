'''从 datapilot_dw 导出表结构 + 枚举值，作为 NL2SQL 的 prompt 素材。

不手写文档的原因：手写必然与真实表结构脱节，而这份文件是 prompt 的固定输入，
一旦给错，排查时会在"模型很笨"和"数据很怪"之间反复怀疑。

用法：python scripts/dump_schema.py  ->  data/schema.json
'''

from __future__ import annotations

import json
import sys
from datetime import datetime
from pathlib import Path

import pymysql

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

from config.settings import get_settings  # noqa: E402

OUT_FILE = BASE_DIR / "data" / "schema.json"
MAX_ENUM = 30   # 不同取值超过这个数就只报个数，列出来只会烧 token


def probe_values(cur, table: str, col: str, col_type: str) -> dict | None:
    '''探测一列的取值空间。字符串列给枚举，数值/时间列给 min/max。'''
    t = col_type.lower()

    if t.startswith(("varchar", "char", "enum")):
        cur.execute(f"SELECT COUNT(DISTINCT `{col}`) FROM `{table}`")
        distinct = cur.fetchone()[0]
        if not distinct:
            return None
        if distinct <= MAX_ENUM:
            cur.execute(f"SELECT DISTINCT `{col}` FROM `{table}` ORDER BY `{col}`")
            return {"kind": "enum", "list": [r[0] for r in cur.fetchall()]}
        cur.execute(f"SELECT MIN(`{col}`), MAX(`{col}`) FROM `{table}`")
        lo, hi = cur.fetchone()
        return {"kind": "high_cardinality", "distinct": distinct,
                "min": str(lo), "max": str(hi)}

    if t.startswith(("int", "bigint", "smallint", "tinyint",
                     "decimal", "float", "double", "date", "datetime", "timestamp")):
        cur.execute(f"SELECT MIN(`{col}`), MAX(`{col}`) FROM `{table}`")
        lo, hi = cur.fetchone()
        if lo is None:
            return None
        return {"kind": "range", "min": str(lo), "max": str(hi)}

    return None


def main() -> None:
    cfg = get_settings()
    conn = pymysql.connect(
        host=cfg.db_host, port=cfg.db_port,
        user=cfg.db_user, password=cfg.db_password.get_secret_value(),
        database=cfg.db_name, charset="utf8mb4", autocommit=True,
    )

    tables: list[dict] = []
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT TABLE_NAME, TABLE_COMMENT FROM information_schema.TABLES "
                "WHERE TABLE_SCHEMA = %s AND TABLE_TYPE = 'BASE TABLE' "
                "ORDER BY TABLE_NAME",
                (cfg.db_name,),
            )
            for tname, tcomment in cur.fetchall():
                # 用 information_schema 而不是 DESC：DESC 不返回 COLUMN_COMMENT
                cur.execute(
                    "SELECT COLUMN_NAME, COLUMN_TYPE, IS_NULLABLE, COLUMN_KEY, "
                    "       COLUMN_DEFAULT, EXTRA, COLUMN_COMMENT "
                    "FROM information_schema.COLUMNS "
                    "WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s "
                    "ORDER BY ORDINAL_POSITION",
                    (cfg.db_name, tname),
                )
                columns = []
                for cname, ctype, nullable, ckey, cdefault, extra, ccomment in cur.fetchall():
                    col = {
                        "name": cname,
                        "type": ctype,
                        "nullable": nullable == "YES",
                        "comment": ccomment or "",
                    }
                    if ckey:                      # PRI / UNI / MUL
                        col["key"] = ckey
                    if extra:                     # auto_increment / STORED GENERATED
                        col["extra"] = extra
                    if cdefault is not None:
                        col["default"] = str(cdefault)
                    values = probe_values(cur, tname, cname, ctype)
                    if values:
                        col["values"] = values
                    columns.append(col)

                cur.execute(
                    "SELECT INDEX_NAME, NON_UNIQUE, "
                    "       GROUP_CONCAT(COLUMN_NAME ORDER BY SEQ_IN_INDEX) "
                    "FROM information_schema.STATISTICS "
                    "WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s "
                    "GROUP BY INDEX_NAME, NON_UNIQUE ORDER BY INDEX_NAME",
                    (cfg.db_name, tname),
                )
                indexes = [
                    {"name": n, "columns": c.split(","), "unique": nu == 0}
                    for n, nu, c in cur.fetchall()
                ]

                cur.execute(f"SELECT COUNT(*) FROM `{tname}`")
                tables.append({
                    "name": tname,
                    "comment": tcomment or "",
                    "row_count": cur.fetchone()[0],
                    "columns": columns,
                    "indexes": indexes,
                })
    finally:
        conn.close()

    payload = {
        "database": cfg.db_name,
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "tables": tables,
    }

    OUT_FILE.parent.mkdir(parents=True, exist_ok=True)
    # ensure_ascii=False 必须，否则中文全变 \u534e\u4e1c
    OUT_FILE.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"已导出 {len(tables)} 张表 -> {OUT_FILE}")
    for t in tables:
        print(f"  {t['name']:16} {t['row_count']:>7} 行  {len(t['columns'])} 个字段")


if __name__ == "__main__":
    main()
