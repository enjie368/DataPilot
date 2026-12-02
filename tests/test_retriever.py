'''ChromaRetriever 的行为测试：全用假实现，不出网、不碰磁盘。'''

from __future__ import annotations

from typing import Any

import pytest

from app.domain.models import RetrievedChunk
from app.infrastructure.retriever import ChromaRetriever


class FakeEmbedder:
    '''假向量服务：记下调用次数与入参，固定返回三维向量。'''

    def __init__(self) -> None:
        '''调用计数与入参记录从零开始。'''

        self.calls = 0
        self.batches: list[list[str]] = []

    @property
    def dimension(self) -> int:
        '''假装自己是三维向量服务。'''

        return 3

    def embed_batch(self, texts: list[str]) -> list[list[float]]:
        '''每调用一次记一笔，返回与入参等长的固定向量。'''

        self.calls += 1
        self.batches.append(list(texts))
        return [[0.1, 0.2, 0.3] for _ in texts]


class FakeStore:
    '''假向量库：按库名返回预置命中，并记下每次查询的参数。'''

    def __init__(self, data: dict[str, list[RetrievedChunk]]) -> None:
        '''持有预置数据，查询记录从空开始。'''

        self._data = data
        self.queries: list[dict[str, Any]] = []

    def query(self, kb: str, embedding: list[float], top_k: int = 5,
              where: dict[str, Any] | None = None) -> list[RetrievedChunk]:
        '''记下库名、向量、条数和过滤条件，返回预置结果的前 top_k 条。'''

        self.queries.append(
            {"kb": kb, "embedding": embedding, "top_k": top_k, "where": where}
        )
        return list(self._data.get(kb, []))[:top_k]

    def upsert(self, kb: str, ids: list[str], embeddings: list[list[float]],
               documents: list[str], metadatas: list[dict[str, Any]] | None = None) -> int:
        '''测试不写入，永远返回零。'''

        return 0

    def count(self, kb: str) -> int:
        '''返回该库预置的条数。'''

        return len(self._data.get(kb, []))

    def delete_by_doc(self, kb: str, doc_id: str) -> int:
        '''测试不删除，永远返回零。'''

        return 0


def _chunk(text: str, score: float, **meta: Any) -> RetrievedChunk:
    '''造一条命中，省得每个用例都写全构造参数。'''

    return RetrievedChunk(text=text, score=score, metadata=dict(meta))


def test_single_kb_returns_only_that_kb():
    '''防单库检索误把别的库的结果混进来。'''

    store = FakeStore({"schema": [_chunk("订单表", 0.8, chunk_index=0)]})
    hits = ChromaRetriever(FakeEmbedder(), store).search("订单表有哪些字段", kb="schema")

    assert [h.text for h in hits] == ["订单表"]
    assert [q["kb"] for q in store.queries] == ["schema"]


def test_single_kb_tags_metadata_with_kb():
    '''防单库命中缺 kb，上层拼引用时不知道这段来自哪个库。'''

    store = FakeStore({"metrics": [_chunk("GMV 定义", 0.7, chunk_index=3)]})
    hits = ChromaRetriever(FakeEmbedder(), store).search("GMV 怎么算", kb="metrics")

    assert hits[0].metadata["kb"] == "metrics"
    assert hits[0].metadata["chunk_index"] == 3


def test_cross_kb_merges_every_library():
    '''防跨库检索只问了部分库。'''

    store = FakeStore({
        "schema": [_chunk("订单表", 0.6)],
        "metrics": [_chunk("GMV 定义", 0.7)],
        "fewshot": [_chunk("示例 SQL", 0.5)],
    })
    hits = ChromaRetriever(FakeEmbedder(), store).search("卖了多少", top_k=10)

    assert {h.metadata["kb"] for h in hits} == {"schema", "metrics", "fewshot"}


def test_cross_kb_sorts_by_score_desc():
    '''防合并后忘了排序，把最不像的排到最前面。'''

    store = FakeStore({
        "schema": [_chunk("低分", 0.2), _chunk("高分", 0.9)],
        "metrics": [_chunk("中分", 0.5)],
    })
    hits = ChromaRetriever(FakeEmbedder(), store).search("x", top_k=10)

    assert [h.text for h in hits] == ["高分", "中分", "低分"]


def test_cross_kb_truncates_to_top_k():
    '''防合并后超出 top_k，把每个库的 top_k 条全数返回。'''

    store = FakeStore({
        "schema": [_chunk("a", 0.9), _chunk("b", 0.8)],
        "metrics": [_chunk("c", 0.7), _chunk("d", 0.6)],
    })

    assert len(ChromaRetriever(FakeEmbedder(), store).search("x", top_k=3)) == 3


def test_cross_kb_embeds_only_once():
    '''防每个库各编码一次，四个库白花四次接口钱。'''

    embedder = FakeEmbedder()
    store = FakeStore({"schema": [_chunk("a", 0.5)], "metrics": [_chunk("b", 0.5)]})

    ChromaRetriever(embedder, store).search("x", top_k=5)

    assert embedder.calls == 1
    assert len(store.queries) == 4


def test_custom_kbs_limits_scan_scope():
    '''防传了库名清单却仍然扫全部四个库。'''

    store = FakeStore({"schema": [_chunk("a", 0.5)], "docs": [_chunk("b", 0.5)]})
    hits = ChromaRetriever(FakeEmbedder(), store, kbs=("schema",)).search("x", top_k=5)

    assert len(hits) == 1
    assert hits[0].metadata["kb"] == "schema"


def test_blank_query_returns_empty():
    '''防空格问题也走到查库那一步。'''

    assert ChromaRetriever(FakeEmbedder(), FakeStore({})).search("   ") == []


def test_blank_query_skips_embedding_and_store():
    '''防空白问题白花一次向量接口钱和一次查库。'''

    embedder = FakeEmbedder()
    store = FakeStore({"schema": [_chunk("a", 0.5)]})

    ChromaRetriever(embedder, store).search("")

    assert embedder.calls == 0
    assert store.queries == []


def test_zero_top_k_returns_empty():
    '''防 top_k=0 时仍然返回一条。'''

    assert ChromaRetriever(FakeEmbedder(), FakeStore({})).search("x", top_k=0) == []


def test_negative_top_k_returns_empty():
    '''防负数 top_k 被 Python 切片解释成"从尾部取"。'''

    assert ChromaRetriever(FakeEmbedder(), FakeStore({})).search("x", top_k=-3) == []


def test_unknown_kb_raises():
    '''防库名写错时静默返回空列表，让人误判成"库是空的"。'''

    with pytest.raises(ValueError, match="未知知识库"):
        ChromaRetriever(FakeEmbedder(), FakeStore({})).search("x", kb="unknow")


def test_unknown_kb_skips_embedding_and_store():
    '''防库名非法时先把向量接口的钱花了才报错。'''

    embedder = FakeEmbedder()
    store = FakeStore({})

    with pytest.raises(ValueError):
        ChromaRetriever(embedder, store).search("x", kb="unknow")

    assert embedder.calls == 0
    assert store.queries == []


def test_where_is_passed_through():
    '''防 where 在适配器里被丢掉，让过滤条件形同虚设。'''

    store = FakeStore({"schema": [_chunk("a", 0.5)]})

    ChromaRetriever(FakeEmbedder(), store).search(
        "x", kb="schema", where={"chunk_index": {"$gte": 5}}
    )

    assert store.queries[0]["where"] == {"chunk_index": {"$gte": 5}}


def test_top_k_is_passed_through():
    '''防 top_k 没传到底层，永远只取默认的 5 条。'''

    store = FakeStore({"schema": [_chunk("a", 0.5)]})

    ChromaRetriever(FakeEmbedder(), store).search("x", kb="schema", top_k=9)

    assert store.queries[0]["top_k"] == 9


def test_original_hits_are_not_mutated():
    '''防直接往命中对象的 metadata 里塞 kb，污染底层缓存。'''

    origin = _chunk("a", 0.5, chunk_index=1)
    hits = ChromaRetriever(FakeEmbedder(), FakeStore({"schema": [origin]})).search(
        "x", kb="schema"
    )

    assert "kb" not in origin.metadata
    assert hits[0] is not origin
