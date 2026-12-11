"""Token 计量。

不引 tokenizer 依赖（M8 接真实模型时再换 tiktoken / 模型自带 tokenizer）：
中文按 1 字 ≈ 1 token，ASCII 按 4 字符 ≈ 1 token。对「上下文预算」这种量级
（差 5% 无感）足够，且让单测完全确定。
"""

from __future__ import annotations

import json
import math
import re
from typing import Iterable

from cabinpilot.llm.base import Message

_CJK = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\u3040-\u30ff\uac00-\ud7af]")


def estimate_tokens(text: str | None) -> int:
    if not text:
        return 0
    cjk = len(_CJK.findall(text))
    other = len(text) - cjk
    return cjk + math.ceil(other / 4)


class TokenCounter:
    """每条消息有固定开销（role / 分隔符），别只数字符。"""

    role_overhead = 4

    def count_text(self, text: str | None) -> int:
        return estimate_tokens(text)

    def count_message(self, message: Message) -> int:
        total = self.role_overhead + self.count_text(message.content)
        for call in message.tool_calls:
            total += self.count_text(call.name)
            total += self.count_text(json.dumps(call.args, ensure_ascii=False))
        return total

    def count_messages(self, messages: Iterable[Message]) -> int:
        return sum(self.count_message(m) for m in messages)
