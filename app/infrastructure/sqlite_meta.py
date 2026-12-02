'''SQLite 实现：documents 元数据表。'''

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

from app.domain.models import Document
from app.domain.ports import DocumentRepository

SCHEMA = '''
CREATE TABLE IF NOT EXISTS documents (
    doc_id      TEXT PRIMARY KEY,
    filename    TEXT NOT NULL,
    kb          TEXT NOT NULL,
    status      TEXT NOT NULL,
    chunk_count INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL,
    error       TEXT NOT NULL DEFAULT ''
)
'''

UPSERT = '''
INSERT INTO documents (doc_id, filename, kb, status, chunk_count, created_at, error)
VALUES (?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(doc_id) DO UPDATE SET
    filename = excluded.filename,
    kb = excluded.kb,
    status = excluded.status,
    chunk_count = excluded.chunk_count,
    created_at = excluded.created_at,
    error = excluded.error
'''


class SqliteDocumentRepository(DocumentRepository):
    '''文档级元数据落 SQLite，文件状态随时可查。'''

    def __init__(self, db_path: str | Path) -> None:
        '''建库建表，父目录不存在就先建出来。'''

        self._path = Path(db_path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._execute(SCHEMA)

    def save_status(self, doc: Document) -> None:
        '''按 doc_id 插入或覆盖一条记录。'''

        params = (doc.doc_id, doc.filename, doc.kb, doc.status,
                  doc.chunk_count, doc.created_at, doc.error)
        self._execute(UPSERT, params)

    def get(self, doc_id: str) -> Document | None:
        '''按 doc_id 取一份，没有就返回 None。'''

        rows = self._query("SELECT * FROM documents WHERE doc_id = ?", (doc_id,))
        return self._to_document(rows[0]) if rows else None

    def list_docs(self, kb: str | None = None) -> list[Document]:
        '''列出文档，可按知识库过滤，新的在前。'''

        if kb is None:
            rows = self._query("SELECT * FROM documents ORDER BY created_at DESC")
        else:
            rows = self._query(
                "SELECT * FROM documents WHERE kb = ? ORDER BY created_at DESC", (kb,))
        return [self._to_document(row) for row in rows]

    def _execute(self, sql: str, params: tuple = ()) -> None:
        '''执行一条写语句，提交后立刻关连接。'''

        with closing(self._connect()) as conn, conn:
            conn.execute(sql, params)

    def _query(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        '''执行一条读语句，结果全部取回后再关连接。'''

        with closing(self._connect()) as conn:
            return conn.execute(sql, params).fetchall()

    def _connect(self) -> sqlite3.Connection:
        '''开一条连接，行按列名取值。'''

        conn = sqlite3.connect(self._path)
        conn.row_factory = sqlite3.Row
        return conn

    def _to_document(self, row: sqlite3.Row) -> Document:
        '''把一行记录转成 Document。'''

        return Document(
            doc_id=row["doc_id"],
            filename=row["filename"],
            kb=row["kb"],
            status=row["status"],
            chunk_count=row["chunk_count"],
            created_at=row["created_at"],
            error=row["error"],
        )
