'''用例验收：七站点跑通、重跑幂等、失败可查、块数变少不留残段。

全部走 Fake，不出网、不花钱、不碰 Chroma 和 SQLite。
'''

from __future__ import annotations

import copy
from pathlib import Path

import pytest

from app.application.ingest_document import IngestDocument
from app.domain.models import Document
from app.domain.ports import DocumentRepository, EmbeddingClient, VectorStore

BIG_TEXT = "".join(f"第{i}段：华东区手机 GMV 环比下滑 66.7%。\n" for i in range(120))
SHORT_TEXT = "退款率等于退款金额除以支付金额，分母只算已支付订单。"
JSONL_TEXT = (
    '{"question":"华东手机为什么跌","sql":"SELECT 1","layer":"L1"}\n'
    '{"question":"退款率怎么算","sql":"SELECT 2","layer":"L2"}\n'
)


class FakeParser:
    '''假解析器：直接吐构造时给的文本，也可以吐一个异常。'''

    def __init__(self, text: str | Exception) -> None:
        '''记下要吐的东西。'''

        self._text = text

    def parse(self, path: Path) -> str:
        '''原样返回，或者把预设的异常抛出来。'''

        if isinstance(self._text, Exception):
            raise self._text
        return self._text


class FakeEmbedding(EmbeddingClient):
    '''假向量模型：向量内容不重要，长度和条数可控才重要。'''

    def __init__(self, dimension: int = 8, drop: int = 0,
                 actual: int | None = None) -> None:
        '''dimension 是配置值，actual 是实际返回的维度，用来造不一致。'''

        self._dimension = dimension
        self._actual = actual or dimension
        self._drop = drop
        self.batch_calls = 0

    @property
    def dimension(self) -> int:
        '''配置里声称的向量维度。'''

        return self._dimension

    def embed_batch(self, texts: list[str]) -> list[list[float]]:
        '''按条数造向量，drop 用来模拟接口少返回。'''

        self.batch_calls += 1
        vectors = [[float(len(t))] * self._actual for t in texts]
        return vectors[:len(vectors) - self._drop] if self._drop else vectors


class FakeStore(VectorStore):
    '''内存版向量库：按 kb 分桶，只存 id 和正文。'''

    def __init__(self) -> None:
        '''一开始全是空的。'''

        self.buckets: dict[str, dict[str, str]] = {}

    def upsert(self, kb: str, ids: list[str], embeddings: list[list[float]],
               documents: list[str],
               metadatas: list[dict] | None = None) -> int:
        '''同一个 id 覆盖写。'''

        bucket = self.buckets.setdefault(kb, {})
        for index, uid in enumerate(ids):
            bucket[uid] = documents[index]
        return len(ids)

    def query(self, kb: str, embedding: list[float], top_k: int = 5,
              where: dict | None = None) -> list:
        '''用例不检索，固定返回空。'''

        return []

    def count(self, kb: str) -> int:
        '''桶里有几条。'''

        return len(self.buckets.get(kb, {}))

    def delete_by_doc(self, kb: str, doc_id: str) -> int:
        '''按 id 前缀删掉一份文档的全部段。'''

        bucket = self.buckets.setdefault(kb, {})
        victims = [uid for uid in bucket if uid.startswith(doc_id + ":")]
        for uid in victims:
            del bucket[uid]
        return len(victims)


class FakeRepo(DocumentRepository):
    '''内存版元数据表：存副本，避免读到被后续修改的同一个对象。'''

    def __init__(self) -> None:
        '''一开始没有记录。'''

        self.docs: dict[str, Document] = {}

    def save_status(self, doc: Document) -> None:
        '''按 doc_id 覆盖存一份。'''

        self.docs[doc.doc_id] = copy.copy(doc)

    def get(self, doc_id: str) -> Document | None:
        '''按 id 取一份。'''

        return self.docs.get(doc_id)

    def list_docs(self, kb: str | None = None) -> list[Document]:
        '''列出全部，可按库过滤。'''

        return [d for d in self.docs.values() if kb is None or d.kb == kb]


def build(text: str | Exception, archive_dir: Path | None = None,
          embedder: EmbeddingClient | None = None, max_chars: int = 500,
          store: FakeStore | None = None,
          repo: FakeRepo | None = None) -> tuple[IngestDocument, FakeStore, FakeRepo]:
    '''装配一个全 Fake 的用例对象，返回它和两个可断言的替身。'''

    store = store or FakeStore()
    repo = repo or FakeRepo()
    parser = FakeParser(text)
    ingestor = IngestDocument(
        parser_factory=lambda ext: parser,
        embedder=embedder or FakeEmbedding(),
        store=store,
        repo=repo,
        max_chars=max_chars,
        overlap=100,
        archive_dir=archive_dir,
    )
    return ingestor, store, repo


def write(tmp_path: Path, name: str, text: str) -> Path:
    '''在临时目录里造一个文件，返回它的路径。'''

    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


def test_ingest_indexes_document(tmp_path):
    '''一份长文档走完全程，状态是 indexed 且入库条数与切片数一致。'''

    ingestor, store, repo = build(BIG_TEXT)
    result = ingestor.execute(write(tmp_path, "schema.md", "x"), "schema")

    assert result.status == "indexed"
    assert result.chunk_count > 1
    assert result.vector_count == result.chunk_count
    assert store.count("schema") == result.chunk_count
    assert repo.get(result.doc_id).status == "indexed"
    assert repo.get(result.doc_id).chunk_count == result.chunk_count


def test_reingest_same_file_no_duplicate(tmp_path):
    '''同一份文件在同一个库里跑两次，条数不翻倍。'''

    path = write(tmp_path, "schema.md", "x")
    ingestor, store, _ = build(BIG_TEXT)

    first = ingestor.execute(path, "schema")
    baseline = store.count("schema")
    again = ingestor.execute(path, "schema")

    assert baseline > 1
    assert store.count("schema") == baseline
    assert again.chunk_count == first.chunk_count


def test_reingest_shorter_text_removes_stale(tmp_path):
    '''文件改短之后再入库，旧的多余段不会留在库里。'''

    path = write(tmp_path, "schema.md", "x")
    long_run, store, repo = build(BIG_TEXT)
    long_run.execute(path, "schema")
    assert store.count("schema") > 1

    short_run, _, _ = build(SHORT_TEXT, store=store, repo=repo)
    result = short_run.execute(path, "schema")

    assert result.status == "indexed"
    assert store.count("schema") == 1


def test_parse_error_marks_failed(tmp_path):
    '''解析失败时状态是 failed，原因可查，库里一条都没写。'''

    ingestor, store, repo = build(ValueError("PDF 已加密"))
    result = ingestor.execute(write(tmp_path, "q3.pdf", "x"), "docs")

    assert result.status == "failed"
    assert "PDF 已加密" in result.error
    assert store.count("docs") == 0
    assert repo.get(result.doc_id).status == "failed"


def test_vector_count_mismatch_marks_failed(tmp_path):
    '''向量条数少于切片数时判定失败，不让半截数据进库。'''

    ingestor, store, _ = build(BIG_TEXT, embedder=FakeEmbedding(drop=1))
    result = ingestor.execute(write(tmp_path, "schema.md", "x"), "schema")

    assert result.status == "failed"
    assert store.count("schema") == 0


def test_dimension_mismatch_marks_failed(tmp_path):
    '''模型返回的维度和配置不一致时立刻失败。'''

    ingestor, store, _ = build(SHORT_TEXT, embedder=FakeEmbedding(dimension=8, actual=4))
    result = ingestor.execute(write(tmp_path, "schema.md", "x"), "schema")

    assert result.status == "failed"
    assert "4 维" in result.error
    assert store.count("schema") == 0


def test_jsonl_one_line_one_chunk(tmp_path):
    '''jsonl 一行一块，两条示例就是两块，不会被合并。'''

    ingestor, store, _ = build(JSONL_TEXT)
    result = ingestor.execute(write(tmp_path, "fewshot.jsonl", "x"), "fewshot")

    assert result.status == "indexed"
    assert result.chunk_count == 2
    assert store.count("fewshot") == 2


def test_bad_jsonl_marks_failed(tmp_path):
    '''jsonl 里有一行不是合法 JSON 时整份失败，不静默跳过。'''

    ingestor, store, _ = build('{"question":"好的"}\n这一行写坏了\n')
    result = ingestor.execute(write(tmp_path, "fewshot.jsonl", "x"), "fewshot")

    assert result.status == "failed"
    assert "第 2 行" in result.error
    assert store.count("fewshot") == 0


def test_doc_id_is_stable(tmp_path):
    '''同一份文件跑两次得到同一个 doc_id，这是覆盖写的前提。'''

    path = write(tmp_path, "schema.md", "x")
    first, _, _ = build(SHORT_TEXT)
    second, _, _ = build(SHORT_TEXT)

    assert first.execute(path, "schema").doc_id == second.execute(path, "schema").doc_id


def test_doc_id_differs_across_kb(tmp_path):
    '''同名文件放进不同知识库，doc_id 不同，元数据不会互相覆盖。'''

    path = write(tmp_path, "notes.md", "x")
    a, _, _ = build(SHORT_TEXT)
    b, _, _ = build(SHORT_TEXT)

    assert a.execute(path, "schema").doc_id != b.execute(path, "docs").doc_id


def test_archive_copies_file(tmp_path):
    '''开了存档就把文件复制到 uploads/<kb>/ 下。'''

    path = write(tmp_path, "schema.md", "x")
    ingestor, _, _ = build(SHORT_TEXT, archive_dir=tmp_path / "uploads")
    ingestor.execute(path, "schema")

    assert (tmp_path / "uploads" / "schema" / "schema.md").is_file()


def test_no_archive_when_disabled(tmp_path):
    '''不开存档就不该在磁盘上多出任何副本。'''

    path = write(tmp_path, "schema.md", "x")
    ingestor, _, _ = build(SHORT_TEXT, archive_dir=None)
    ingestor.execute(path, "schema")

    assert not (tmp_path / "uploads").exists()


def test_clean_strips_zero_width(tmp_path):
    '''BOM 和零宽字符在清洗站被清掉，不会跟着向量进库。'''

    ingestor, store, _ = build("\ufeff退款率\u200b等于退款金额。")
    result = ingestor.execute(write(tmp_path, "metrics.md", "x"), "metrics")

    assert result.status == "indexed"
    assert result.chars == len("退款率等于退款金额。")
    assert "\u200b" not in "".join(store.buckets["metrics"].values())
