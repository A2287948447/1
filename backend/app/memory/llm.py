"""记忆系统专用的单次模型调用（结构化 JSON 输出）。"""

from __future__ import annotations

import asyncio
import json
import re
from typing import Any

from pi_agent.agent_core import LlmContext, Model, TextContent, UserMessage
from pi_agent.pi_ai import complete

from ..agent_runtime import REGISTRY


def parse_json(text: str) -> dict[str, Any] | None:
    if not text:
        return None
    fenced = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    candidate = fenced.group(1) if fenced else text
    start = candidate.find("{")
    end = candidate.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        data = json.loads(candidate[start : end + 1])
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


async def complete_json(
    *,
    model: Model,
    api_key: str,
    system_prompt: str,
    user_prompt: str,
    timeout: float = 60.0,
) -> dict[str, Any] | None:
    context = LlmContext(
        messages=[UserMessage(content=user_prompt)],
        system_prompt=system_prompt,
    )
    message = await asyncio.wait_for(
        complete(
            model=model,
            context=context,
            registry=REGISTRY,
            api_key=api_key or None,
        ),
        timeout=timeout,
    )
    text = "".join(block.text for block in message.content if isinstance(block, TextContent))
    return parse_json(text)
