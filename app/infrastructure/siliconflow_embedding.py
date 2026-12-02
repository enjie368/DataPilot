'''SiliconFlow 实现：把文本批量转成向量。'''

from __future__ import annotations

from openai import OpenAI

from app.domain.ports import EmbeddingClient
from config.settings import get_settings


class SiliconflowEmbedding(EmbeddingClient):
    '''调硅基流动的 /embeddings，按批发送。'''

    def __init__(self, api_key: str | None = None, base_url: str | None = None,
                 model: str | None = None, batch_size: int | None = None,
                 dimension: int | None = None) -> None:
        '''参数都可省，省了就用 .env 里的配置。'''

        settings = get_settings()
        self._model = model or settings.embedding_model
        self._batch_size = batch_size or settings.embedding_batch_size
        self._dimension = dimension or settings.embedding_dimension
        self._client = OpenAI(
            api_key=api_key or settings.siliconflow_api_key.get_secret_value(),
            base_url=base_url or settings.embedding_base_url,
            timeout=30.0,
            max_retries=2,
        )

    @property
    def dimension(self) -> int:
        '''向量维度，默认 1024。'''

        return self._dimension

    def embed_batch(self, texts: list[str]) -> list[list[float]]:
        '''按 batch_size 分批调接口，结果按输入顺序拼回。'''

        if not texts:
            return []
        vectors: list[list[float]] = []
        for start in range(0, len(texts), self._batch_size):
            window = texts[start:start + self._batch_size]
            response = self._client.embeddings.create(model=self._model, input=window)
            for item in response.data:
                if len(item.embedding) != self._dimension:
                    raise ValueError(
                        f"模型返回 {len(item.embedding)} 维，与配置的 {self._dimension} 维不一致")
                vectors.append(item.embedding)
        return vectors
