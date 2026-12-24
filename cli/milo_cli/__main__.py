"""CLI 入口：交互式 REPL + 与服务端同步。"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from dataclasses import dataclass, field
from pathlib import Path

from pi_agent.agent_core import AgentTool

from .agent import (
    CYAN,
    DIM,
    RESET,
    YELLOW,
    build_model,
    build_system_prompt,
    create_agent,
    run_turn,
)
from .config import CliConfig, load_config
from .server import ServerClient, ServerError
from .tools import build_local_tools

HELP_TEXT = """可用命令：
  /help            查看帮助
  /new             新建会话（清空本地上下文）
  /sessions        列出服务端会话
  /use <序号|id>   切换到已有会话并加载历史
  /memory <关键词> 查询服务端记忆图谱
  /tools           查看本地工具
  /config          查看当前配置
  /exit            退出

直接输入内容即与本地模型对话，模型可调用本地文件与命令工具。"""


@dataclass
class Runtime:
    config: CliConfig
    cwd: Path
    tools: list[AgentTool]
    server: ServerClient | None = None
    session_id: str | None = None
    history: list[tuple[str, str]] = field(default_factory=list)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="milo", description="Milo Graph 本地 CLI 客户端")
    parser.add_argument("--server", dest="server_url", help="服务端地址，例如 http://127.0.0.1:8000")
    parser.add_argument("--api-base", dest="base_url", help="模型接口 base_url")
    parser.add_argument("--api-key", dest="api_key", help="模型 API Key")
    parser.add_argument("--api-type", dest="api_type", help="接口类型：openai-completions / openai-responses")
    parser.add_argument("--model", help="模型名称")
    parser.add_argument("--config", help="配置文件路径（默认 ~/.milo/config.json）")
    parser.add_argument("--cwd", help="本地工作目录（默认当前目录）")
    parser.add_argument("--session", help="直接续用某个服务端会话 id")
    parser.add_argument("--once", help="只执行一轮对话后退出")
    parser.add_argument("--auto-approve", action="store_true", help="写入文件与执行命令不再确认")
    return parser.parse_args()


async def ask_approval(message: str) -> bool:
    if not sys.stdin.isatty():
        print(f"{YELLOW}非交互环境，已拒绝需要确认的操作{RESET}")
        return False
    print(f"\n{YELLOW}[需要确认]{RESET} {message}\n")
    answer = await asyncio.to_thread(input, "是否允许？[y/N] ")
    return answer.strip().lower() in {"y", "yes"}


def apply_overrides(config: CliConfig, args: argparse.Namespace) -> None:
    for name in ("server_url", "base_url", "api_key", "api_type", "model"):
        value = getattr(args, name)
        if value:
            setattr(config, name, value)
    if args.auto_approve:
        config.auto_approve = True


async def load_remote_session(runtime: Runtime, identifier: str) -> bool:
    if runtime.server is None:
        print(f"{YELLOW}未配置服务端，无法切换会话{RESET}")
        return False

    sessions = await runtime.server.list_sessions()
    target = next((item for item in sessions if item["id"].startswith(identifier)), None)
    if target is None:
        print(f"{YELLOW}未找到会话：{identifier}{RESET}")
        return False

    detail = await runtime.server.session_detail(target["id"])
    runtime.session_id = target["id"]
    runtime.history = [
        (message["role"], message["content"])
        for message in detail["messages"]
        if message["role"] in {"user", "assistant"} and message["content"].strip()
    ]
    print(f"{DIM}已切换到会话 {target['id'][:8]}：{target['title']}（{len(runtime.history)} 条历史）{RESET}")
    return True


async def show_sessions(runtime: Runtime) -> None:
    if runtime.server is None:
        print(f"{YELLOW}未配置服务端{RESET}")
        return

    sessions = await runtime.server.list_sessions()
    if not sessions:
        print(f"{DIM}服务端还没有会话{RESET}")
        return
    for index, session in enumerate(sessions, start=1):
        current = " *" if session["id"] == runtime.session_id else ""
        print(f"  {index}. {session['id'][:8]}  {session['title']}{current}")


async def show_memory(runtime: Runtime, query: str) -> None:
    if runtime.server is None:
        print(f"{YELLOW}未配置服务端{RESET}")
        return

    result = await runtime.server.retrieve_memory(query, runtime.config.model_config())
    if not result.get("used"):
        print(f"{DIM}没有命中记忆{RESET}")
        return

    for path in result.get("paths", []):
        titles = [node["title"] for node in path["nodes"]]
        print(f"  · {titles[0]}")
        for index, edge in enumerate(path["edges"], start=1):
            relation = (
                "支撑"
                if edge["relation"] == "support"
                else "引用" if edge["relation"] == "reference" else "推理"
            )
            print(f"      --{relation}（{edge['reason'] or '未说明'}）--> {titles[index]}")


async def do_turn(runtime: Runtime, text: str) -> None:
    config = runtime.config
    session_id = runtime.session_id
    memory_trace: dict[str, object] = {"used": False, "queries": [], "nodes": [], "paths": []}
    memory_context = ""

    if runtime.server is not None:
        if session_id is None:
            created = await runtime.server.create_session(text.strip().splitlines()[0][:30] or "CLI 会话")
            session_id = created["id"]
            runtime.session_id = session_id
            print(f"{DIM}已创建服务端会话 {session_id[:8]}{RESET}")
        await runtime.server.sync_message(session_id, "user", text)

        try:
            retrieved = await runtime.server.retrieve_memory(text, config.model_config())
        except ServerError as exc:
            print(f"{YELLOW}记忆检索失败，按无记忆继续：{exc}{RESET}")
            retrieved = {"used": False}

        if retrieved.get("used"):
            memory_context = retrieved.get("context", "")
            memory_trace = {
                "used": True,
                "queries": retrieved.get("queries", []),
                "nodes": retrieved.get("nodes", []),
                "paths": retrieved.get("paths", []),
            }
            print(f"{DIM}记忆命中 {len(retrieved.get('paths', []))} 条路径{RESET}")

    model = build_model(
        model_id=config.model,
        api_type=config.api_type,
        base_url=config.base_url,
    )
    agent = create_agent(
        model=model,
        api_key=config.api_key,
        tools=runtime.tools,
        system_prompt=build_system_prompt(runtime.cwd, memory_context),
        history=runtime.history,
    )

    print(f"\n{CYAN}助手{RESET}")
    answer, tool_notes = await run_turn(agent, text)
    runtime.history.append(("user", text))
    runtime.history.append(("assistant", answer))

    if runtime.server is None or session_id is None:
        return

    await runtime.server.sync_message(
        session_id,
        "assistant",
        answer,
        json.dumps(memory_trace, ensure_ascii=False) if memory_trace["used"] else "",
    )
    try:
        referenced_ids = [
            str(node.get("id"))
            for node in memory_trace.get("nodes", [])
            if isinstance(node, dict) and node.get("id")
        ]
        result = await runtime.server.ingest_memory(
            session_id=session_id,
            user_text=text,
            assistant_text=answer,
            tool_notes=tool_notes,
            model_config=config.model_config(),
            referenced_node_ids=referenced_ids,
        )
    except ServerError as exc:
        print(f"{YELLOW}记忆同步失败：{exc}{RESET}")
        return
    if result.get("stored"):
        print(
            f"{DIM}记忆已同步：节点 +{result.get('created_nodes', 0)} · "
            f"关系 +{result.get('created_edges', 0)}{RESET}"
        )


async def repl(runtime: Runtime) -> None:
    server_text = runtime.config.server_url or "离线"
    print(
        f"\n{CYAN}Milo CLI{RESET} · 模型 {runtime.config.model} · 目录 {runtime.cwd} · "
        f"服务端 {server_text}"
    )
    print(f"{DIM}输入 /help 查看命令，/exit 退出{RESET}")

    while True:
        try:
            line = (await asyncio.to_thread(input, "\n> ")).strip()
        except EOFError:
            break
        if not line:
            continue
        if line in {"/exit", "/quit"}:
            break
        if line == "/help":
            print(HELP_TEXT)
        elif line == "/new":
            runtime.session_id = None
            runtime.history.clear()
            print(f"{DIM}已新建会话，下一轮会创建服务端记录{RESET}")
        elif line == "/sessions":
            await show_sessions(runtime)
        elif line.startswith("/use "):
            await load_remote_session(runtime, line[5:].strip())
        elif line.startswith("/memory "):
            await show_memory(runtime, line[8:].strip())
        elif line == "/memory":
            print(f"{DIM}用法：/memory 关键词{RESET}")
        elif line == "/tools":
            for tool in runtime.tools:
                print(f"  · {tool.name} — {tool.description}")
        elif line == "/config":
            print(runtime.config.describe())
        elif line.startswith("/"):
            print(f"{YELLOW}未知命令：{line}{RESET}")
        else:
            try:
                await do_turn(runtime, line)
            except Exception as exc:  # noqa: BLE001
                print(f"\n{YELLOW}本轮失败：{exc}{RESET}")


async def run(args: argparse.Namespace) -> None:
    config = load_config(Path(args.config) if args.config else None)
    apply_overrides(config, args)

    if not config.api_key and "api.openai.com" in config.base_url:
        raise SystemExit(
            "未配置模型 API Key。请在 ~/.milo/config.json 写入 api_key/base_url/model，"
            "或设置环境变量 MILO_API_KEY / MILO_API_BASE / MILO_MODEL。"
        )

    cwd = Path(args.cwd or Path.cwd()).resolve()
    tools = build_local_tools(cwd, ask_approval, auto_approve=config.auto_approve)
    runtime = Runtime(config=config, cwd=cwd, tools=tools, session_id=args.session)

    if config.server_url:
        runtime.server = ServerClient(config.server_url)
        try:
            await runtime.server.health()
        except Exception as exc:  # noqa: BLE001
            print(f"{YELLOW}服务端不可用（{exc}），本次以离线模式运行{RESET}")
            await runtime.server.aclose()
            runtime.server = None

    if runtime.server is not None and runtime.session_id:
        await load_remote_session(runtime, runtime.session_id)

    try:
        if args.once:
            await do_turn(runtime, args.once)
            return
        await repl(runtime)
    finally:
        if runtime.server is not None:
            await runtime.server.aclose()


def main() -> None:
    args = parse_args()
    try:
        asyncio.run(run(args))
    except KeyboardInterrupt:
        print("\n已退出")


if __name__ == "__main__":
    main()
