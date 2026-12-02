'''Chroma 实现：四个知识库对应四个 collection。'''

from __future__ import annotations

from pathlib import Path
from typing import Any

import chromadb

from app.domain.models import RetrievedChunk
from app.domain.ports import VectorStore
from config.settings import get_settings

KBS = ("schema", "metrics", "fewshot", "docs")


class ChromaStore(VectorStore):
    '''本地持久化的向量库，一个知识库一个 collection。'''

    def __init__(self, persist_dir: str | Path | None = None) -> None:
        '''打开或新建持久化目录，collection 用到时才创建。'''

        settings = get_settings()
        self._dir = Path(persist_dir or settings.chroma_dir)
        self._dir.mkdir(parents=True, exist_ok=True)
        self._client = chromadb.PersistentClient(path=str(self._dir))
        self._collections: dict[str, Any] = {}

    def _collection(self, kb: str):
        '''按知识库名取 collection，名字不认识就直接报错。'''

        if kb not in KBS:
            raise ValueError(f"未知知识库 {kb}，可选 {KBS}")
        if kb not in self._collections:
            self._collections[kb] = self._client.get_or_create_collection(
                name=kb,
                metadata={"hnsw:space": "cosine"},
            )
        return self._collections[kb]

    def upsert(self, kb: str, ids: list[str], embeddings: list[list[float]],
               documents: list[str],
               metadatas: list[dict[str, Any]] | None = None) -> int:
        '''同一个 id 覆盖写，返回写入条数。'''

        if not ids:
            return 0
        payload: dict[str, Any] = {"ids": ids, "embeddings": embeddings, "documents": documents}
        if metadatas:
            payload["metadatas"] = metadatas
        self._collection(kb).upsert(**payload)
        return len(ids)

    def query(self, kb: str, embedding: list[float], top_k: int = 5,
              where: dict[str, Any] | None = None) -> list[RetrievedChunk]:
        '''按向量找最相近的几段，余弦距离换算成相似度分数。'''

        collection = self._collection(kb)
        total = collection.count()
        if total == 0:
            return []
        result = collection.query(
            query_embeddings=[embedding],
            n_results=min(top_k, total),
            where=where or None,
            include=["documents", "metadatas", "distances"],
        )
        hits: list[RetrievedChunk] = []
        for i in range(len(result["ids"][0])):
            hits.append(RetrievedChunk(
                text=result["documents"][0][i],
                score=1.0 - result["distances"][0][i],
                metadata=result["metadatas"][0][i] or {},
            ))
        return hits

    def count(self, kb: str) -> int:
        '''某个知识库现有多少段。'''

        return self._collection(kb).count()

    def delete_by_doc(self, kb: str, doc_id: str) -> int:
        '''删掉某份文档的全部向量，返回删掉的条数。'''

        collection = self._collection(kb)
        before = collection.count()
        collection.delete(where={"doc_id": doc_id})
        return before - collection.count()
