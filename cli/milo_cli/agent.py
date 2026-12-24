"""本地 Agent 循环：模型调用 + 工具执行 + 终端流式输出。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from pi_agent.agent_core import (
    Agent,
    AgentState,
    AgentTool,
    AssistantMessage,
    Model,
    TextContent,
    UserMessage,
)
from pi_agent.pi_ai import create_agent_stream_fn, create_default_registry

REGISTRY = create_default_registry()
STREAM_FN = create_agent_stream_fn(REGISTRY)

DIM = "\033[2m"
CYAN = "\033[36m"
YELLOW = "\033[33m"
RESET = "\033[0m"

SYSTEM_PROMPT = """你是 Milo 的本地命令行助手，运行在用户的终端里。

工作目录：{cwd}

你可以使用这些本地工具：
- read_file：读取文件（带行号）
- write_file：写入文件（需要用户确认）
- list_files：浏览目录
- run_command：执行命令（需要用户确认）

要求：
- 需要查看或修改本地文件时直接调用工具，不要凭空猜测文件内容；
- 修改前先用 read_file 确认上下文，写入时给出完整内容；
- 回答保持简洁，代码与命令用代码块包裹；
- 用户偏好、稳定事实会由系统自动同步到知识图谱记忆。"""

History = list[tuple[str, str]]


def build_model(*, model_id: str, api_type: str, base_url: str) -> Model:
    api = api_type or "openai-completions"
    if REGISTRY.get(api) is None:
        raise ValueError(f"不支持的接口类型：{api}")
    return Model(id=model_id, provider=api, api=api, base_url=(base_url or "").rstrip("/"))


def build_system_prompt(cwd: Path, memory_context: str = "") -> str:
    prompt = SYSTEM_PROMPT.format(cwd=cwd)
    if memory_context:
        prompt += memory_context
    return prompt


def _history_messages(history: History, model: Model) -> list[object]:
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


def _result_text(result: object) -> str:
    content = getattr(result, "content", None)
    if isinstance(content, list):
        return "".join(block.text for block in content if isinstance(block, TextContent))
    return str(content or "")


def _format_args(args: Any) -> str:
    if not isinstance(args, dict):
        return ""
    text = json.dumps(args, ensure_ascii=False)
    return text if len(text) <= 120 else f"{text[:117]}..."


def create_agent(
    *,
    model: Model,
    api_key: str,
    tools: list[AgentTool],
    system_prompt: str,
    history: History,
) -> Agent:
    agent = Agent(
        initial_state=AgentState(
            system_prompt=system_prompt,
            model=model,
            messages=_history_messages(history, model),
        ),
        stream_fn=STREAM_FN,
        get_api_key=lambda _provider: api_key or None,
    )
    agent.set_tools(tools)
    return agent


async def run_turn(agent: Agent, prompt: str) -> tuple[str, list[str]]:
    """执行一轮对话，边流式打印边收集工具结果；返回 (最终回答, 工具结果列表)。"""

    queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    unsubscribe = agent.subscribe(lambda event: queue.put_nowait(event))
    task = asyncio.create_task(agent.prompt(prompt))

    collected = ""
    tool_notes: list[str] = []
    printed = False

    try:
        while True:
            event = await queue.get()
            event_type = event.get("type")

            if event_type == "message_update":
                inner = event.get("assistant_message_event") or {}
                if inner.get("type") == "text_delta" and inner.get("delta"):
                    if not printed:
                        print()
                        printed = True
                    print(inner["delta"], end="", flush=True)
                    collected += inner["delta"]
                continue

            if event_type == "tool_execution_start":
                args = _format_args(event.get("args"))
                print(f"\n{CYAN}  → {event.get('tool_name')}{DIM}({args}){RESET}", flush=True)
                continue

            if event_type == "tool_execution_end":
                text = _result_text(event.get("result"))
                first_line = (text.splitlines() or ["（无输出）"])[0][:110]
                mark = f"{YELLOW}✗{RESET}" if event.get("is_error") else f"{CYAN}✓{RESET}"
                print(f"  {mark} {DIM}{first_line}{RESET}", flush=True)
                tool_notes.append(f"[{event.get('tool_name')}]\n{text[:1500]}")
                continue

            if event_type != "agent_end":
                continue

            messages = event.get("messages") or []
            final = messages[-1] if messages else None
            if isinstance(final, AssistantMessage) and final.error_message:
                raise RuntimeError(final.error_message)
            answer = _final_text(final if isinstance(final, AssistantMessage) else None)
            await asyncio.gather(task, return_exceptions=True)
            return answer or collected, tool_notes
    finally:
        unsubscribe()
        if not task.done():
            agent.abort()
        await asyncio.gather(task, return_exceptions=True)
        if printed:
            print()
