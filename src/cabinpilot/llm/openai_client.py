"""OpenAI-compatible 客户端（官方 SDK 适配层）。

为什么用官方 `openai` SDK 而不是自己拼 HTTP：

- 它**本来**就支持自定义 `base_url` —— 云端（DeepSeek/Qwen）与端侧（`llama.cpp --server`）
  是同一个客户端，只是 base_url 不同；
- 自带 429/5xx/408 重试与指数退避、typed response、超时分类、连接池；
- 后续要测 TTFT 需要 `stream=True`，SDK 的流式增量解析不用自己写。

这一层只做两件事：把我们的 `Message` 翻成 SDK 的入参；把 `ChatCompletion` 翻回
`ModelResponse`（含延迟统计），并把 SDK 的异常统一成 `LLMError`（上层只认识一种错）。
"""

from __future__ import annotations

import json
import os
import time
from typing import Any

import httpx
from openai import (
    APIConnectionError,
    APIStatusError,
    APITimeoutError,
    AsyncOpenAI,
)

from cabinpilot.llm.base import LLMError, Message, ModelResponse, Role, ToolCall, Usage


class OpenAICompatLLM:
    def __init__(
        self,
        *,
        base_url: str,
        model: str,
        api_key: str | None = None,
        api_key_env: str | None = None,
        timeout_s: float = 30.0,
        temperature: float = 0.1,
        max_tokens: int = 1024,
        max_retries: int = 2,
        client: httpx.AsyncClient | None = None,
        sdk_client: AsyncOpenAI | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.temperature = temperature
        self.max_tokens = max_tokens
        self.timeout_s = timeout_s

        if sdk_client is not None:
            self._client = sdk_client
        else:
            key = api_key or (os.environ.get(api_key_env, "") if api_key_env else "")
            self._client = AsyncOpenAI(
                base_url=self.base_url,
                # 本地 llama.cpp 不校验 key，但 SDK 要求非空字符串
                api_key=key or "not-needed",
                timeout=timeout_s,
                max_retries=max_retries,
                http_client=client,
            )

    async def aclose(self) -> None:
        await self._client.close()

    async def chat(self, messages: list[Message], tools: list[dict[str, Any]]) -> ModelResponse:
        request: dict[str, Any] = {
            "model": self.model,
            "messages": [_to_openai_message(m) for m in messages],
            "temperature": self.temperature,
            "max_tokens": self.max_tokens,
        }
        if tools:
            request["tools"] = tools
            request["tool_choice"] = "auto"

        started = time.perf_counter()
        try:
            completion = await self._client.chat.completions.create(**request)
        except APITimeoutError:
            raise LLMError(f"模型超时（>{self.timeout_s}s）: {self.base_url}") from None
        except APIConnectionError as exc:
            raise LLMError(f"模型请求失败: {type(exc).__name__}: {exc}") from None
        except APIStatusError as exc:
            raise LLMError(f"模型返回 HTTP {exc.status_code}: {str(exc)[:200]}") from None
        latency_ms = (time.perf_counter() - started) * 1000

        if not completion.choices:
            raise LLMError("模型响应里没有 choices")

        choice = completion.choices[0]
        message = choice.message

        tool_calls: list[ToolCall] = []
        for index, raw in enumerate(message.tool_calls or []):
            arguments = raw.function.arguments or "{}"
            try:
                args = json.loads(arguments) if isinstance(arguments, str) else dict(arguments)
            except json.JSONDecodeError as exc:
                # 参数不是合法 JSON：fail-closed，不猜模型想干嘛
                raise LLMError(
                    f"工具参数不是合法 JSON: {exc}: {str(arguments)[:100]}"
                ) from None
            tool_calls.append(
                ToolCall(
                    id=raw.id or f"call_{index + 1}",
                    name=raw.function.name,
                    args=args,
                )
            )

        usage = completion.usage
        return ModelResponse(
            text=message.content,
            tool_calls=tool_calls,
            usage=Usage(
                prompt_tokens=int(getattr(usage, "prompt_tokens", 0) or 0),
                completion_tokens=int(getattr(usage, "completion_tokens", 0) or 0),
                latency_ms=latency_ms,
            ),
            model=completion.model or self.model,
            finish_reason=choice.finish_reason or "stop",
        )


def _to_openai_message(message: Message) -> dict[str, Any]:
    if message.role is Role.TOOL:
        return {
            "role": "tool",
            "tool_call_id": message.tool_call_id or "",
            "content": message.content or "",
        }
    payload: dict[str, Any] = {"role": str(message.role), "content": message.content}
    if message.tool_calls:
        payload["tool_calls"] = [
            {
                "id": call.id,
                "type": "function",
                "function": {
                    "name": call.name,
                    "arguments": json.dumps(call.args, ensure_ascii=False),
                },
            }
            for call in message.tool_calls
        ]
    return payload
