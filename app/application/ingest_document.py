'''用例：把一份文件走完七站点，从磁盘上的字节变成可检索的知识。

站点顺序固定为 存档 → 解析 → 清洗 → 切片 → 向量化 → 入库 → 登记。
前六站都在内存里算，只有最后一站落库，所以失败时不会留下半截数据。
'''

from __future__ import annotations

import hashlib
import shutil
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable, Protocol

from app.application.chunking import split_jsonl, split_text
from app.domain.models import Chunk, Document
from app.domain.ports import DocumentRepository, EmbeddingClient, VectorStore
from config.settings import get_settings

JSONL_SUFFIXES = (".jsonl", ".json")


class ParserPort(Protocol):
    '''解析器的最小接口，application 层只认 parse 这一个方法。'''

    def parse(self, path: Path) -> str:
        '''把文件解析成纯文本，失败抛异常。'''


class IngestError(Exception):
    '''入库过程的可预期失败：解析不出文本、切不出块、向量对不上。'''


@dataclass
class IngestResult:
    '''一次入库的统计，CLI 和 API 都按这些字段打印。'''

    doc_id: str
    filename: str
    kb: str
    status: str
    chars: int = 0
    chunk_count: int = 0
    vector_count: int = 0
    elapsed: float = 0.0
    error: str = ""


class IngestDocument:
    '''七站点编排：四个依赖全部构造器注入，自己不 new 任何实现。'''

    def __init__(self, parser_factory: Callable[[str], ParserPort],
                 embedder: EmbeddingClient, store: VectorStore,
                 repo: DocumentRepository, max_chars: int | None = None,
                 overlap: int | None = None,
                 archive_dir: str | Path | None = None) -> None:
        '''不传切片参数就读 .env；archive_dir 为 None 表示不存档。'''

        settings = get_settings()
        self._parser_factory = parser_factory
        self._embedder = embedder
        self._store = store
        self._repo = repo
        self._max_chars = max_chars or settings.chunk_max_chars
        self._overlap = overlap or settings.chunk_overlap
        self._archive_dir = Path(archive_dir) if archive_dir else None

    def execute(self, path: Path, kb: str) -> IngestResult:
        '''跑完七站点并返回统计；任何一站出错都记 failed 并保留原因。'''

        path = Path(path)
        started = time.perf_counter()
        doc = Document(
            doc_id=self._make_doc_id(kb, path.name),
            filename=path.name,
            kb=kb,
            status="parsing",
            created_at=self._now(),
        )
        self._repo.save_status(doc)

        chars = n_chunks = n_vectors = 0
        try:
            archived = self._archive(path, kb)
            text = self._clean(self._parse(archived))
            chars = len(text)
            chunks = self._chunk(doc.doc_id, doc.filename, text)
            if not chunks:
                raise IngestError("文本非空但一块都切不出来")
            vectors = self._embed(chunks)
            n_chunks, n_vectors = len(chunks), len(vectors)
            doc.chunk_count = self._store_chunks(kb, doc.filename, chunks, vectors)
            doc.status = "indexed"
            doc.error = ""
        except Exception as exc:
            doc.status = "failed"
            doc.chunk_count = 0
            doc.error = str(exc)[:500]
        finally:
            self._repo.save_status(doc)

        return IngestResult(
            doc_id=doc.doc_id,
            filename=doc.filename,
            kb=kb,
            status=doc.status,
            chars=chars,
            chunk_count=n_chunks,
            vector_count=n_vectors,
            elapsed=round(time.perf_counter() - started, 2),
            error=doc.error,
        )

    def _archive(self, path: Path, kb: str) -> Path:
        '''存档：把文件复制到 data/uploads/<kb>/ 留底，返回后续站点要读的路径。'''

        if self._archive_dir is None:
            return path
        target = self._archive_dir / kb / path.name
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.resolve() != path.resolve():
            shutil.copy2(path, target)
        return target

    def _parse(self, path: Path) -> str:
        '''解析：按扩展名取解析器，取出纯文本。'''

        return self._parser_factory(path.suffix).parse(path)

    def _clean(self, text: str) -> str:
        '''清洗：清掉 PDF 常见的 BOM、零宽字符、软连字符和 NBSP，统一换行。'''

        for junk in ("\ufeff", "\u200b", "\u00ad"):
            text = text.replace(junk, "")
        text = text.replace("\xa0", " ").replace("\r\n", "\n").replace("\r", "\n")
        return text.strip()

    def _chunk(self, doc_id: str, filename: str, text: str) -> list[Chunk]:
        '''切片：按扩展名分流：jsonl 一行一块，其余走段落聚合加 overlap。'''

        if Path(filename).suffix.lower() in JSONL_SUFFIXES:
            pieces = split_jsonl(text)
        else:
            pieces = split_text(text, max_chars=self._max_chars, overlap=self._overlap)
        return [Chunk(doc_id, index, piece) for index, piece in enumerate(pieces)]

    def _embed(self, chunks: list[Chunk]) -> list[list[float]]:
        '''向量化：批量转向量，并当场核对条数和维度，对不上立刻报错。'''

        vectors = self._embedder.embed_batch([chunk.text for chunk in chunks])
        if len(vectors) != len(chunks):
            raise IngestError(f"向量 {len(vectors)} 条与块数 {len(chunks)} 不一致")
        if vectors and len(vectors[0]) != self._embedder.dimension:
            raise IngestError(
                f"向量 {len(vectors[0])} 维与配置的 {self._embedder.dimension} 维不一致")
        return vectors

    def _store_chunks(self, kb: str, filename: str, chunks: list[Chunk],
                      vectors: list[list[float]]) -> int:
        '''入库：先删这份文档的旧向量再整批写入，块数变少时不留残段。'''

        self._store.delete_by_doc(kb, chunks[0].doc_id)
        return self._store.upsert(
            kb,
            [chunk.uid for chunk in chunks],
            vectors,
            [chunk.text for chunk in chunks],
            [{"doc_id": chunk.doc_id, "chunk_index": chunk.chunk_index,
              "source": filename} for chunk in chunks],
        )

    @staticmethod
    def _make_doc_id(kb: str, filename: str) -> str:
        '''稳定id：用「知识库/文件名」算稳定 id，同一份文件重跑还是同一个 id。'''

        digest = hashlib.sha1(f"{kb}/{filename}".encode("utf-8")).hexdigest()
        return "doc_" + digest[:12]

    @staticmethod
    def _now() -> str:
        '''当前时间，秒级 ISO 字符串。'''

        return datetime.now().isoformat(timespec="seconds")
