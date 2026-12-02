'''DeepSeek 适配器：用 openai SDK 打兼容接口。'''

from __future__ import annotations

from typing import Any

from openai import OpenAI

from app.domain.models import LlmResponse
from app.domain.ports import LlmClient
from config.settings import Settings, get_settings


class DeepSeekLlm(LlmClient):
    '''LlmClient 的 DeepSeek 实现，一个实例复用一个连接池。'''

    def __init__(self, settings: Settings | None = None, timeout: float = 60.0,
                 max_retries: int = 2) -> None:
        '''读配置建客户端，key 为空时立刻报错而不是等到第一次调用。'''

        cfg = settings or get_settings()
        if not cfg.has_api_key:
            raise ValueError("缺少 DEEPSEEK_API_KEY，请在 .env 里配置")
        self._model = cfg.llm_model
        self._effort = "medium" if cfg.llm_thinking else "none"
        self._client = OpenAI(
            api_key=cfg.deepseek_api_key.get_secret_value(),
            base_url=cfg.llm_base_url,
            timeout=timeout,
            max_retries=max_retries,
        )

    def chat(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None,
             temperature: float = 0.0, max_tokens: int = 1024) -> LlmResponse:
        '''发一轮对话，把 openai 的响应压成领域里的 LlmResponse。'''

        payload: dict[str, Any] = {
            "model": self._model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "reasoning_effort": self._effort,
        }
        if tools:
            payload["tools"] = tools
        resp = self._client.chat.completions.create(**payload)
        msg = resp.choices[0].message
        tool_calls = [call.model_dump() for call in (msg.tool_calls or [])]
        usage = resp.usage.model_dump() if resp.usage else {}
        return LlmResponse(content=msg.content or "", tool_calls=tool_calls, usage=usage)
