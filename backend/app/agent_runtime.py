"""基于 pi-agent 的会话执行层：把一次用户输入变成可流式输出的助手回复。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

from pi_agent.agent_core import (
    Agent,
    AgentState,
    AssistantMessage,
    Model,
    TextContent,
    UserMessage,
)
from pi_agent.pi_ai import create_agent_stream_fn, create_default_registry

from .tools.agent_tools import build_tools

REGISTRY = create_default_registry()
STREAM_FN = create_agent_stream_fn(REGISTRY)


class AgentConfigError(RuntimeError):
    """无法构造可用的模型调用配置。"""


def build_model(*, model_id: str, api_type: str, base_url: str) -> Model:
    api = api_type or "openai-completions"
    if REGISTRY.get(api) is None:
        raise AgentConfigError(f"不支持的接口类型：{api}")
    return Model(
        id=model_id,
        provider=api,
        api=api,
        base_url=(base_url or "").rstrip("/"),
    )


def _history_messages(history: list[tuple[str, str]], model: Model) -> list[object]:
    messages: list[object] = []
    for role, content in history:
        if role == "user":
            messages.append(UserMessage(content=content))
        elif role == "assistant":
            messages.append(
                AssistantMessage(
                    content=[TextContent(text=content)],
                    api=model.api,
                    provider=model.provider,
                    model=model.id,
                )
            )
    return messages


def _final_text(message: AssistantMessage | None) -> str:
    if message is None:
        return ""
    return "".join(block.text for block in message.content if isinstance(block, TextContent))


def _tool_result_text(result: object) -> str:
    """把工具返回结果拼成纯文本，供前端展示与后续记忆抽取使用。"""
    content = getattr(result, "content", None)
    if isinstance(content, list):
        return "".join(
            block.text for block in content if isinstance(block, TextContent)
        )[:4000]
    return str(content or "")[:4000]


async def stream_reply(
    *,
    model: Model,
    api_key: str,
    system_prompt: str,
    history: list[tuple[str, str]],
    prompt: str,
    workspace_id: str | None = None,
    base_url: str = "",
) -> AsyncIterator[dict[str, object]]:
    """产出精简后的事件：start / delta / done / error。"""

    agent = Agent(
        initial_state=AgentState(
            system_prompt=system_prompt,
            model=model,
            messages=_history_messages(history, model),
        ),
        stream_fn=STREAM_FN,
        get_api_key=lambda _provider: api_key or None,
    )
    agent.set_tools(build_tools(workspace_id, base_url=base_url))

    queue: asyncio.Queue[dict[str, object]] = asyncio.Queue()
    unsubscribe = agent.subscribe(lambda event: queue.put_nowait(event))
    task = asyncio.create_task(agent.prompt(prompt))

    try:
        yield {"type": "start", "model": model.id}

        while True:
            event = await queue.get()
            event_type = event.get("type")

            if event_type == "tool_execution_start":
                yield {
                    "type": "tool_start",
                    "tool": event.get("tool_name"),
                    "args": event.get("args") or {},
                }
                continue

            if event_type == "tool_execution_end":
                text = _tool_result_text(event.get("result"))
                yield {
                    "type": "tool_end",
                    "tool": event.get("tool_name"),
                    "ok": not event.get("is_error"),
                    "content": text,
                    "preview": text[:180],
                }
                continue

            if event_type == "message_update":
                inner = event.get("assistant_message_event") or {}
                if inner.get("type") == "text_delta" and inner.get("delta"):
                    yield {"type": "delta", "text": inner["delta"]}
                continue

            if event_type != "agent_end":
                continue

            messages = event.get("messages") or []
            final = messages[-1] if messages else None
            if isinstance(final, AssistantMessage) and final.error_message:
                yield {"type": "error", "message": final.error_message}
            else:
                yield {
                    "type": "done",
                    "content": _final_text(final if isinstance(final, AssistantMessage) else None),
                    "stop_reason": getattr(final, "stop_reason", "stop"),
                }
            break
    finally:
        unsubscribe()
        if not task.done():
            agent.abort()
        await asyncio.gather(task, return_exceptions=True)
