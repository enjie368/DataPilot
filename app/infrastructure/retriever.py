'''检索适配器：把一句问题和多个知识库之间的比对收敛到一个入口。'''

from __future__ import annotations

from typing import Any

from app.domain.models import RetrievedChunk
from app.domain.ports import EmbeddingClient, Retriever, VectorStore
from app.infrastructure.chroma_store import KBS


class ChromaRetriever(Retriever):
    '''跨库检索：一条查询向量同时问多个 collection，结果按分数合并取前几条。'''

    def __init__(self, embedder: EmbeddingClient, store: VectorStore,
                 kbs: tuple[str, ...] = KBS) -> None:
        '''注入向量化与向量库两个端口，库名清单默认取全部四个。'''

        self._embedder = embedder
        self._store = store
        self._kbs = kbs

    def search(self, query: str, kb: str | None = None, top_k: int = 5,
               where: dict[str, Any] | None = None) -> list[RetrievedChunk]:
        '''按问题检索，kb 为空时跨库合并后按相似度取前 top_k 条。'''

        text = query.strip()
        if not text or top_k < 1:
            return []
        targets = self._targets(kb)
        embedding = self._embedder.embed_batch([text])[0]
        hits: list[RetrievedChunk] = []
        for name in targets:
            hits.extend(self._tag(name, self._store.query(name, embedding, top_k, where)))
        hits.sort(key=lambda item: item.score, reverse=True)
        return hits[:top_k]

    def _targets(self, kb: str | None) -> tuple[str, ...]:
        '''确定这次要扫哪几个库，库名非法时当场报错而不是静默返回空。'''

        if kb is None:
            return self._kbs
        if kb not in self._kbs:
            raise ValueError(f"未知知识库 {kb}，可选 {self._kbs}")
        return (kb,)

    def _tag(self, kb: str, hits: list[RetrievedChunk]) -> list[RetrievedChunk]:
        '''给每条命中补上来源库名，跨库合并后上层才知道这段来自哪个库。'''

        return [
            RetrievedChunk(text=hit.text, score=hit.score,
                           metadata={**hit.metadata, "kb": kb})
            for hit in hits
        ]
