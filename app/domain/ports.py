'''端口：用例层只认这些抽象，不认具体实现。'''

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any

from app.domain.models import RetrievedChunk, Document, LlmResponse, QueryResult,QueryTrace


class EmbeddingClient(ABC):
    '''把文本批量转成向量。'''

    @property
    @abstractmethod
    def dimension(self) -> int:
        '''向量维度，入库前用它校验一致性。'''

    @abstractmethod
    def embed_batch(self, texts: list[str]) -> list[list[float]]:
        '''一批文本转向量，返回顺序与输入一一对应。'''


class VectorStore(ABC):
    '''向量库的写入、检索、计数、按文档删除。'''

    @abstractmethod
    def upsert(self, kb: str, ids: list[str], embeddings: list[list[float]],
               documents: list[str],
               metadatas: list[dict[str, Any]] | None = None) -> int:
        '''同一个 id 覆盖写，返回实际写入条数。'''

    @abstractmethod
    def query(self, kb: str, embedding: list[float], top_k: int = 5,
              where: dict[str, Any] | None = None) -> list[RetrievedChunk]:
        '''按向量找最相近的几段，分数越大越像。'''

    @abstractmethod
    def count(self, kb: str) -> int:
        '''某个知识库现有多少段。'''

    @abstractmethod
    def delete_by_doc(self, kb: str, doc_id: str) -> int:
        '''删掉某份文档的全部向量，返回删了几条。'''


class Retriever(ABC):
    '''唯一检索入口，四个知识库共用一套。'''

    @abstractmethod
    def search(self, query: str, kb: str | None = None, top_k: int = 5,
               where: dict[str, Any] | None = None) -> list[RetrievedChunk]:
        '''一句话问题换回最相近的几段，kb 为空时跨库检索。'''


class DocumentRepository(ABC):
    '''文档级元数据的存取，文件状态可查。'''

    @abstractmethod
    def save_status(self, doc: Document) -> None:
        '''插入或覆盖一份文档的处理状态。'''

    @abstractmethod
    def get(self, doc_id: str) -> Document | None:
        '''按 doc_id 取一份，没有返回 None。'''

    @abstractmethod
    def list_docs(self, kb: str | None = None) -> list[Document]:
        '''列出文档，可按知识库过滤。'''


class LlmClient(ABC):
    '''大模型对话接口，换模型只换实现。'''

    @abstractmethod
    def chat(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None,
             temperature: float = 0.0, max_tokens: int = 1024) -> LlmResponse:
        '''发一轮对话，返回正文与工具调用。'''


class SqlExecutor(ABC):
    '''执行只读 SQL，拿回结果表或失败原因。'''

    @abstractmethod
    def run(self, sql: str, timeout_s: int = 30, max_rows: int = 1000) -> QueryResult:
        '''执行一条 SELECT，失败通过 QueryResult.error 返回，不抛异常。'''


class TraceRepository(ABC):
    '''问数埋点的写入端，只写不读。'''

    @abstractmethod
    def record(self, trace: QueryTrace) -> None:
        '''写一行埋点；写失败自己吞掉，不影响问数主流程。'''

    @abstractmethod
    def set_feedback(self, trace_id: str, feedback: int, user_id: str = "") -> bool:
        '''改一行的反馈值，返回是否命中（不存在或不属于本人一律算未命中）。'''
