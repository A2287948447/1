"""注册给 pi-agent 的工具集合：联网搜索 + 会话工作区文件/命令操作 + 定时任务 + 长期记忆。"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from typing import Any
from urllib.parse import quote

from pi_agent.agent_core import AgentTool, AgentToolResult, TextContent

from .. import workspace as ws
from ..config import settings
from .web_search import format_results, search_web

logger = logging.getLogger(__name__)

MAX_TOOL_TEXT = 20_000

KIND_LABELS = {
    "raw": "原始对话",
    "tool": "工具调用",
    "fact": "事实资料",
    "summary": "AI 总结",
    "task": "定时任务",
}

WEB_SEARCH_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "query": {
            "type": "string",
            "description": (
                "搜索关键词，用 2-5 个核心词，避免整句提问，"
                "例如「巴赫 勃兰登堡协奏曲」「高铁 延误 退票规定」；"
                "国内外的产品或项目名直接用原名（如 Paperscape、Nomic Atlas）"
            ),
        },
        "max_results": {
            "type": "integer",
            "description": "返回条数，默认 5，最多 8",
            "minimum": 1,
            "maximum": 8,
        },
    },
    "required": ["query"],
    "additionalProperties": False,
}


def _trim(text: str, limit: int = MAX_TOOL_TEXT) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n…（内容过长，已截断，共 {len(text)} 字符）"


async def _execute_web_search(
    tool_call_id: str,
    params: Mapping[str, Any],
    abort_event: Any = None,
    on_update: Any = None,
) -> AgentToolResult[dict[str, Any]]:
    query = str(params.get("query") or "").strip()
    if not query:
        raise RuntimeError("搜索关键词不能为空")

    limit = params.get("max_results")
    count = int(limit) if isinstance(limit, int) else settings.search_max_results
    count = max(1, min(count, 8))

    try:
        results = await search_web(query, count)
    except Exception as exc:  # noqa: BLE001
        return AgentToolResult(
            content=[TextContent(text=f"搜索失败：{exc}")],
            details={"query": query, "error": str(exc), "results": []},
        )

    return AgentToolResult(
        content=[TextContent(text=format_results(query, results))],
        details={"query": query, "results": results},
    )


def _workspace_tools(workspace_id: str, base_url: str = "") -> list[AgentTool]:
    """会话工作区工具：浏览/读写文件、执行命令、生成文件预览/下载链接。"""

    base = (settings.public_base_url or base_url or "").strip().rstrip("/")

    async def list_files(
        tool_call_id: str,
        params: Mapping[str, Any],
        abort_event: Any = None,
        on_update: Any = None,
    ) -> AgentToolResult[dict[str, Any]]:
        rel = str(params.get("path") or ".").strip() or "."
        recursive = bool(params.get("recursive", True))
        try:
            paths = ws.list_paths(workspace_id, rel, recursive=recursive, limit=500)
        except Exception as exc:  # noqa: BLE001
            return AgentToolResult(
                content=[TextContent(text=f"浏览目录失败：{exc}")],
                details={"path": rel, "error": str(exc)},
            )
        body = "\n".join(paths) or "（空目录）"
        return AgentToolResult(
            content=[TextContent(text=_trim(f"工作区路径 {rel} 下共 {len(paths)} 项：\n{body}"))],
            details={"path": rel, "count": len(paths)},
        )

    async def read_file(
        tool_call_id: str,
        params: Mapping[str, Any],
        abort_event: Any = None,
        on_update: Any = None,
    ) -> AgentToolResult[dict[str, Any]]:
        path = str(params.get("path") or "").strip()
        if not path:
            raise RuntimeError("文件路径不能为空")
        try:
            info = ws.read_file(workspace_id, path)
        except Exception as exc:  # noqa: BLE001
            return AgentToolResult(
                content=[TextContent(text=f"读取文件失败：{exc}")],
                details={"path": path, "error": str(exc)},
            )
        if info["binary"]:
            return AgentToolResult(
                content=[TextContent(text=f"{info['path']} 是二进制文件（{info['size']} 字节），无法按文本读取。")],
                details={"path": info["path"], "binary": True},
            )
        if info["too_large"]:
            return AgentToolResult(
                content=[TextContent(text=f"{info['path']} 过大（{info['size']} 字节），超过文本读取上限。")],
                details={"path": info["path"], "too_large": True},
            )
        text = info["content"]
        lines = text.splitlines()
        start = max(1, int(params.get("start_line") or 1))
        end_raw = params.get("end_line")
        end = int(end_raw) if isinstance(end_raw, int) and end_raw >= start else len(lines)
        selected = lines[start - 1 : end]
        numbered = "\n".join(
            f"{number:>5}\t{line}" for number, line in enumerate(selected, start=start)
        )
        body = _trim(f"{info['path']}（共 {len(lines)} 行）\n{numbered}")
        return AgentToolResult(
            content=[TextContent(text=body)],
            details={"path": info["path"], "lines": len(selected)},
        )

    async def write_file(
        tool_call_id: str,
        params: Mapping[str, Any],
        abort_event: Any = None,
        on_update: Any = None,
    ) -> AgentToolResult[dict[str, Any]]:
        path = str(params.get("path") or "").strip()
        content = str(params.get("content") or "")
        if not path:
            raise RuntimeError("文件路径不能为空")
        try:
            info = ws.write_file(workspace_id, path, content)
        except Exception as exc:  # noqa: BLE001
            return AgentToolResult(
                content=[TextContent(text=f"写入文件失败：{exc}")],
                details={"path": path, "error": str(exc)},
            )
        return AgentToolResult(
            content=[
                TextContent(
                    text=f"已写入 {info['path']}（{len(content)} 字符 / {info['size']} 字节）。"
                )
            ],
            details={"path": info["path"], "size": info["size"]},
        )

    async def run_command(
        tool_call_id: str,
        params: Mapping[str, Any],
        abort_event: Any = None,
        on_update: Any = None,
    ) -> AgentToolResult[dict[str, Any]]:
        command = str(params.get("command") or "").strip()
        if not command:
            raise RuntimeError("命令不能为空")
        cwd = str(params.get("cwd") or ".")
        timeout = params.get("timeout_seconds")
        seconds = float(timeout) if isinstance(timeout, (int, float)) else settings.workspace_exec_timeout
        seconds = max(1.0, min(seconds, 120.0))
        try:
            result = await ws.run_command(workspace_id, command, cwd=cwd, timeout=seconds)
        except Exception as exc:  # noqa: BLE001
            return AgentToolResult(
                content=[TextContent(text=f"执行命令失败：{exc}")],
                details={"command": command, "error": str(exc)},
            )
        status_text = "超时终止" if result["timed_out"] else f"退出码 {result['exit_code']}"
        output = (
            f"命令：{command}\n目录：{result['cwd']}\n{status_text}（{result['duration_ms']}ms）\n"
            f"STDOUT:\n{result['stdout'] or '（空）'}\n"
            f"STDERR:\n{result['stderr'] or '（空）'}"
        )
        return AgentToolResult(
            content=[TextContent(text=_trim(output))],
            details={
                "command": command,
                "cwd": result["cwd"],
                "exit_code": result["exit_code"],
                "timed_out": result["timed_out"],
            },
        )

    async def get_file_links(
        tool_call_id: str,
        params: Mapping[str, Any],
        abort_event: Any = None,
        on_update: Any = None,
    ) -> AgentToolResult[dict[str, Any]]:
        path = str(params.get("path") or "").strip()
        if not path:
            raise RuntimeError("文件路径不能为空")
        try:
            _, target, rel = ws.resolve_path(workspace_id, path)
        except Exception as exc:  # noqa: BLE001
            return AgentToolResult(
                content=[TextContent(text=f"获取文件链接失败：{exc}")],
                details={"path": path, "error": str(exc)},
            )
        if not rel:
            return AgentToolResult(
                content=[TextContent(text="必须指定具体文件路径，不能是工作区根目录。")],
                details={"path": path, "error": "empty path"},
            )
        if not target.exists() or not target.is_file():
            return AgentToolResult(
                content=[TextContent(text=f"文件不存在：{rel}")],
                details={"path": rel, "error": "not found"},
            )

        ws_quoted = quote(workspace_id, safe="")
        path_quoted = quote(rel, safe="")
        preview_url = (
            f"{base}/workspace?ws={ws_quoted}&file={path_quoted}&mode=preview"
        )
        download_url = (
            f"{base}/api/workspaces/{ws_quoted}/raw?path={path_quoted}&download=1"
        )
        site_url = f"{base}/api/workspaces/{ws_quoted}/site/{quote(rel, safe='/')}"
        raw_url = f"{base}/api/workspaces/{ws_quoted}/raw?path={path_quoted}"
        mime = ws.guess_mime(target)
        is_html = mime == "text/html" or target.suffix.lower() in (".html", ".htm")
        is_image = mime.startswith("image/")

        lines = [
            f"文件：{rel}（{target.stat().st_size} 字节）",
            f"- 预览：[在预览页打开 {rel}]({preview_url})",
            f"- 下载：[下载 {target.name}]({download_url})",
        ]
        if is_html:
            lines.append(f"- 直接打开（H5 页面，新窗口）：[在新窗口打开 {rel}]({site_url})")
        if is_image:
            lines.append(f"- 直接显示图片：![{target.name}]({raw_url})")
            lines.append(
                "图片文件请在回复里直接使用上面这行 Markdown 图片语法，"
                "网页端会内嵌显示，QQ 端会作为图片消息发出。"
            )
        else:
            lines.append(
                "以上链接可直接作为 Markdown 链接写进回复，用户点击即可查看或下载。"
            )
        return AgentToolResult(
            content=[TextContent(text="\n".join(lines))],
            details={
                "path": rel,
                "preview_url": preview_url,
                "download_url": download_url,
                "direct_url": site_url,
                "raw_url": raw_url,
                "mime": mime,
            },
        )

    return [
        AgentTool(
            name="list_files",
            label="浏览目录",
            description="列出当前会话工作区内的文件与子目录（返回相对路径）。",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "目录相对路径，默认工作区根目录"},
                    "recursive": {"type": "boolean", "description": "是否递归列出，默认 true"},
                },
                "additionalProperties": False,
            },
            execute=list_files,
        ),
        AgentTool(
            name="read_file",
            label="读取文件",
            description="读取当前会话工作区内的文本文件，可按行号范围截取。",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "相对工作区根目录的文件路径"},
                    "start_line": {"type": "integer", "minimum": 1, "description": "起始行（可选）"},
                    "end_line": {"type": "integer", "minimum": 1, "description": "结束行（可选）"},
                },
                "required": ["path"],
                "additionalProperties": False,
            },
            execute=read_file,
        ),
        AgentTool(
            name="write_file",
            label="写入文件",
            description="在当前会话工作区内创建或覆盖文本文件（自动创建父目录）。",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "相对工作区根目录的文件路径"},
                    "content": {"type": "string", "description": "完整文件内容"},
                },
                "required": ["path", "content"],
                "additionalProperties": False,
            },
            execute=write_file,
        ),
        AgentTool(
            name="run_command",
            label="执行命令",
            description="在当前会话工作区内执行 shell 命令并返回标准输出、错误输出与退出码。",
            parameters={
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "要执行的命令"},
                    "cwd": {"type": "string", "description": "相对工作区根目录的工作目录，默认根目录"},
                    "timeout_seconds": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 120,
                        "description": "超时秒数，默认 30",
                    },
                },
                "required": ["command"],
                "additionalProperties": False,
            },
            execute=run_command,
        ),
        AgentTool(
            name="get_file_links",
            label="生成文件链接",
            description=(
                "获取当前会话工作区内某个文件的预览链接和下载链接，用户可直接点击打开。"
                "当你在工作区里生成或修改了文件（尤其是 HTML / H5 页面、图片、PDF、Markdown、"
                "数据文件）并需要展示给用户时，先用本工具拿到链接，再把链接以 Markdown 格式写进回复。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "相对工作区根目录的文件路径，例如 demo/index.html",
                    },
                },
                "required": ["path"],
                "additionalProperties": False,
            },
            execute=get_file_links,
        ),
    ]



def _scheduled_task_tools(source_session_id: str) -> list[AgentTool]:
    """定时任务工具：Agent 可以创建、查看、修改、删除定时任务。"""

    async def create_scheduled_task(
        tool_call_id: str,
        params: Mapping[str, Any],
        abort_event: Any = None,
        on_update: Any = None,
    ) -> AgentToolResult[dict[str, Any]]:
        prompt = str(params.get("prompt") or "").strip()
        title = str(params.get("title") or "").strip()
        schedule_type = params.get("schedule_type")
        try:
            from ..db import SessionLocal
            from ..memory.tasks import create_task, embed_task_node, serialize_task

            with SessionLocal() as db:
                task = create_task(
                    db,
                    prompt=prompt,
                    title=title,
                    schedule_type=str(schedule_type) if schedule_type else None,
                    run_at=params.get("run_at"),
                    time_of_day=params.get("time") or params.get("time_of_day"),
                    weekday=params.get("weekday"),
                    session_id=source_session_id,
                )
                await embed_task_node(db, task)
                payload = serialize_task(task)
        except Exception as exc:  # noqa: BLE001
            return AgentToolResult(
                content=[TextContent(text=f"创建定时任务失败：{exc}")],
                details={"error": str(exc)},
            )
        text = (
            f"已创建定时任务：{payload['title']}\n"
            f"执行计划：{payload['schedule_text']}\n"
            f"下次执行：{payload['next_run_text'] or '—'}\n"
            f"任务节点 id：{payload['node_id']}"
        )
        return AgentToolResult(content=[TextContent(text=text)], details=payload)

    async def list_scheduled_tasks(
        tool_call_id: str,
        params: Mapping[str, Any],
        abort_event: Any = None,
        on_update: Any = None,
    ) -> AgentToolResult[dict[str, Any]]:
        try:
            from ..db import SessionLocal
            from ..memory.tasks import list_tasks, serialize_task

            with SessionLocal() as db:
                tasks = list_tasks(db, enabled_only=bool(params.get("enabled_only", False)))
                payloads = [serialize_task(task) for task in tasks]
        except Exception as exc:  # noqa: BLE001
            return AgentToolResult(
                content=[TextContent(text=f"读取定时任务失败：{exc}")],
                details={"error": str(exc), "tasks": []},
            )
        if not payloads:
            return AgentToolResult(
                content=[TextContent(text="当前没有定时任务。")],
                details={"tasks": []},
            )
        lines = [f"共 {len(payloads)} 个定时任务："]
        for item in payloads:
            status = "启用" if item["enabled"] else "停用"
            lines.append(
                f"- [{item['id']}] {item['title']} | {item['schedule_text']} | {status} | "
                f"下次执行：{item['next_run_text'] or '—'}"
                + (f" | 上次：{item['last_run_text']}" if item["last_run_text"] else "")
            )
            lines.append(f"  Prompt：{_trim(item['prompt'], 240)}")
        return AgentToolResult(
            content=[TextContent(text="\n".join(lines))],
            details={"tasks": payloads},
        )

    async def get_scheduled_task(
        tool_call_id: str,
        params: Mapping[str, Any],
        abort_event: Any = None,
        on_update: Any = None,
    ) -> AgentToolResult[dict[str, Any]]:
        task_id = str(params.get("task_id") or params.get("id") or "").strip()
        if not task_id:
            return AgentToolResult(
                content=[TextContent(text="缺少 task_id")],
                details={"error": "missing task_id"},
            )
        try:
            from ..db import SessionLocal
            from ..memory.tasks import get_task, serialize_task

            with SessionLocal() as db:
                task = get_task(db, task_id)
                if task is None:
                    return AgentToolResult(
                        content=[TextContent(text=f"未找到定时任务：{task_id}")],
                        details={"error": "not_found", "task_id": task_id},
                    )
                payload = serialize_task(task)
        except Exception as exc:  # noqa: BLE001
            return AgentToolResult(
                content=[TextContent(text=f"读取定时任务失败：{exc}")],
                details={"error": str(exc)},
            )
        status = "启用" if payload["enabled"] else "停用"
        lines = [
            f"任务：{payload['title']}",
            f"节点 id：{payload['node_id']}",
            f"执行计划：{payload['schedule_text']}",
            f"状态：{status}",
            f"下次执行：{payload['next_run_text'] or '—'}",
            f"累计执行：{payload['run_count']} 次",
            f"Prompt：{payload['prompt']}",
        ]
        if payload["last_result"]:
            lines.append(f"上次结果：{_trim(payload['last_result'], 1200)}")
        return AgentToolResult(
            content=[TextContent(text="\n".join(lines))],
            details=payload,
        )

    async def update_scheduled_task(
        tool_call_id: str,
        params: Mapping[str, Any],
        abort_event: Any = None,
        on_update: Any = None,
    ) -> AgentToolResult[dict[str, Any]]:
        task_id = str(params.get("task_id") or params.get("id") or "").strip()
        if not task_id:
            return AgentToolResult(
                content=[TextContent(text="缺少 task_id")],
                details={"error": "missing task_id"},
            )
        try:
            from ..db import SessionLocal
            from ..memory.tasks import embed_task_node, get_task, serialize_task, update_task

            with SessionLocal() as db:
                task = get_task(db, task_id)
                if task is None:
                    return AgentToolResult(
                        content=[TextContent(text=f"未找到定时任务：{task_id}")],
                        details={"error": "not_found", "task_id": task_id},
                    )
                updated = update_task(
                    db,
                    task,
                    title=params.get("title"),
                    prompt=params.get("prompt"),
                    schedule_type=params.get("schedule_type"),
                    run_at=params.get("run_at"),
                    time_of_day=params.get("time") or params.get("time_of_day"),
                    weekday=params.get("weekday"),
                    enabled=params.get("enabled"),
                )
                await embed_task_node(db, updated)
                payload = serialize_task(updated)
        except Exception as exc:  # noqa: BLE001
            return AgentToolResult(
                content=[TextContent(text=f"修改定时任务失败：{exc}")],
                details={"error": str(exc)},
            )
        status = "启用" if payload["enabled"] else "停用"
        text = (
            f"已更新定时任务：{payload['title']}\n"
            f"执行计划：{payload['schedule_text']}\n"
            f"状态：{status}，下次执行：{payload['next_run_text'] or '—'}"
        )
        return AgentToolResult(content=[TextContent(text=text)], details=payload)

    async def delete_scheduled_task(
        tool_call_id: str,
        params: Mapping[str, Any],
        abort_event: Any = None,
        on_update: Any = None,
    ) -> AgentToolResult[dict[str, Any]]:
        task_id = str(params.get("task_id") or params.get("id") or "").strip()
        if not task_id:
            return AgentToolResult(
                content=[TextContent(text="缺少 task_id")],
                details={"error": "missing task_id"},
            )
        try:
            from ..db import SessionLocal
            from ..memory.tasks import delete_task

            with SessionLocal() as db:
                removed = delete_task(db, task_id)
        except Exception as exc:  # noqa: BLE001
            return AgentToolResult(
                content=[TextContent(text=f"删除定时任务失败：{exc}")],
                details={"error": str(exc)},
            )
        if not removed:
            return AgentToolResult(
                content=[TextContent(text=f"未找到定时任务：{task_id}")],
                details={"error": "not_found", "task_id": task_id},
            )
        return AgentToolResult(
            content=[TextContent(text=f"已删除定时任务：{task_id}")],
            details={"deleted": task_id},
        )

    schedule_type_schema = {
        "type": "string",
        "enum": ["once", "daily", "weekly"],
        "description": "执行计划：once 一次性 / daily 每天 / weekly 每周",
    }
    time_schema = {
        "type": "string",
        "description": "每天或每周的执行时刻（北京时间 HH:MM，例如 09:00）",
    }
    weekday_schema = {
        "type": "string",
        "enum": ["周一", "周二", "周三", "周四", "周五", "周六", "周日"],
        "description": "每周执行时的星期（配合 schedule_type=weekly）",
    }
    return [
        AgentTool(
            name="create_scheduled_task",
            label="创建定时任务",
            description=(
                "创建一个定时任务：在指定时间或周期自动执行 prompt。任务会作为「定时任务」节点"
                "写入知识图谱记忆，之后可用 list_scheduled_tasks / get_scheduled_task 读取。"
                "所有时间均按北京时间（UTC+8）理解：\n"
                "- 一次性：schedule_type=once，run_at=\"2025-06-01 09:00\"；\n"
                "- 每天：schedule_type=daily，time=\"09:00\"；\n"
                "- 每周：schedule_type=weekly，time=\"09:00\"，weekday=\"周一\"。\n"
                "prompt 必须写成独立可执行的完整指令（例如「收集 XXX 股票今日的行情、公告与新闻并汇总」），"
                "不要包含「以后每天」之类的对话上下文；任务执行时会自动使用当前日期时间与可用工具。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "title": {"type": "string", "description": "任务名称，简短明了"},
                    "prompt": {"type": "string", "description": "到点要执行的完整 prompt"},
                    "schedule_type": schedule_type_schema,
                    "run_at": {
                        "type": "string",
                        "description": "一次性任务的执行时间（北京时间），如 2025-06-01 09:00",
                    },
                    "time": time_schema,
                    "weekday": weekday_schema,
                },
                "required": ["prompt"],
                "additionalProperties": False,
            },
            execute=create_scheduled_task,
        ),
        AgentTool(
            name="list_scheduled_tasks",
            label="查看定时任务",
            description="列出当前所有定时任务（含执行计划、启用状态、下次执行时间与 prompt）。",
            parameters={
                "type": "object",
                "properties": {
                    "enabled_only": {
                        "type": "boolean",
                        "description": "是否只列出启用中的任务，默认 false",
                    }
                },
                "additionalProperties": False,
            },
            execute=list_scheduled_tasks,
        ),
        AgentTool(
            name="get_scheduled_task",
            label="读取定时任务",
            description="读取某个定时任务的详细定义、执行状态与最近一次执行结果。",
            parameters={
                "type": "object",
                "properties": {
                    "task_id": {"type": "string", "description": "任务节点 id"},
                },
                "required": ["task_id"],
                "additionalProperties": False,
            },
            execute=get_scheduled_task,
        ),
        AgentTool(
            name="update_scheduled_task",
            label="修改定时任务",
            description=(
                "修改定时任务：可修改 title / prompt / schedule_type / run_at / time / weekday，"
                "或传 enabled=false 暂停、enabled=true 恢复。只传需要修改的字段。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "task_id": {"type": "string", "description": "任务节点 id"},
                    "title": {"type": "string", "description": "新的任务名称"},
                    "prompt": {"type": "string", "description": "新的执行 prompt"},
                    "schedule_type": schedule_type_schema,
                    "run_at": {"type": "string", "description": "一次性任务的新执行时间（北京时间）"},
                    "time": time_schema,
                    "weekday": weekday_schema,
                    "enabled": {"type": "boolean", "description": "是否启用"},
                },
                "required": ["task_id"],
                "additionalProperties": False,
            },
            execute=update_scheduled_task,
        ),
        AgentTool(
            name="delete_scheduled_task",
            label="删除定时任务",
            description="删除指定定时任务（同时移除图谱中的「定时任务」节点）。",
            parameters={
                "type": "object",
                "properties": {
                    "task_id": {"type": "string", "description": "任务节点 id"},
                },
                "required": ["task_id"],
                "additionalProperties": False,
            },
            execute=delete_scheduled_task,
        ),
    ]

def _memory_tools(source_session_id: str) -> list[AgentTool]:
    """长期记忆工具：Agent 可以主动检索、写入、列出、删除知识图谱记忆节点。"""

    session_id = source_session_id or ""

    def _node_lines(node: Any, content_limit: int = 300) -> list[str]:
        from ..memory.graph import (
            channel_label,
            node_time_text,
            normalize_write_path,
            truncate_text,
        )

        source_parts: list[str] = []
        if node.session_channel:
            source_parts.append(f"来源端={channel_label(node.session_channel)}")
        if node.session_title:
            source_parts.append(f"会话名称=「{node.session_title[:30]}」")
        meta = [node_time_text(node)]
        meta.extend(source_parts)
        meta.append(f"权重={round(node.weight, 2)}")
        if getattr(node, "topic_key", None):
            meta.append(f"主题={node.topic_key}")
        if normalize_write_path(getattr(node, "write_path", "")) == "explicit":
            meta.append("写入=显式")
        if getattr(node, "superseded_by", None):
            meta.append(f"已被取代→{node.superseded_by}")
        if getattr(node, "supersedes", None):
            meta.append(f"取代了→{node.supersedes}")
        if not bool(getattr(node, "enabled", True)):
            meta.append("已停用（不参与检索）")
        lines = [
            f"- id={node.id} [{node.kind}] {node.title}",
            "  " + "｜".join(part for part in meta if part),
        ]
        content = truncate_text(node.content or "", content_limit)
        if content:
            lines.append(f"  内容：{content}")
        return lines

    async def save_memory(
        tool_call_id: str,
        params: Mapping[str, Any],
        abort_event: Any = None,
        on_update: Any = None,
    ) -> AgentToolResult[dict[str, Any]]:
        title = str(params.get("title") or "").strip()
        content = str(params.get("content") or "").strip()
        if not title:
            title = content[:40]
        if not title:
            return AgentToolResult(
                content=[TextContent(text="写入记忆失败：title 与 content 不能同时为空")],
                details={"error": "empty"},
            )
        kind = str(params.get("kind") or "summary").strip().lower()
        if kind not in {"summary", "fact"}:
            kind = "summary"
        privacy = str(params.get("privacy") or "public").strip().lower()
        topic_key = params.get("topic_key")
        topic_key = str(topic_key).strip() if topic_key is not None else None
        supersedes = str(params.get("supersedes") or "").strip() or None
        weight = params.get("weight")
        raw_enabled = params.get("enabled")
        if isinstance(raw_enabled, str):
            lowered = raw_enabled.strip().lower()
            raw_enabled = True if lowered in {"true", "1", "yes", "on", "启用", "是"} else (
                False if lowered in {"false", "0", "no", "off", "停用", "禁用", "否"} else None
            )
        enabled = None if raw_enabled is None else bool(raw_enabled)

        created = False
        payload: dict[str, Any] = {}
        similar_nodes: list[dict[str, Any]] = []
        try:
            from ..db import SessionLocal
            from ..memory.embedding import (
                embed_nodes,
                embedding_config,
                semantic_similar_nodes,
            )
            from ..memory.graph import (
                find_similar_nodes,
                memory_config,
                normalize_enabled,
                serialize_node,
                upsert_node,
            )
            from ..memory.writer import session_meta

            with SessionLocal() as db:
                if not memory_config(db)["enabled"]:
                    return AgentToolResult(
                        content=[TextContent(text="写入记忆失败：知识图谱记忆功能当前已关闭")],
                        details={"error": "memory_disabled"},
                    )
                before_similar = find_similar_nodes(
                    db,
                    title=title,
                    content=content,
                    topic_key=topic_key,
                    kind=kind,
                    limit=5,
                )
                # 向量语义相似：既用于相似记忆提示，也用于跨措辞自动去重合并
                semantic_matches = await semantic_similar_nodes(
                    db,
                    title=title,
                    content=content,
                    kind=kind,
                    threshold=0.75,
                    limit=5,
                )
                dedupe_threshold = embedding_config().dedupe_semantic_threshold
                semantic_target = next(
                    (other for score, other in semantic_matches if score >= dedupe_threshold),
                    None,
                )
                sess_title, sess_channel = session_meta(db, session_id or None)
                node, created = upsert_node(
                    db,
                    kind=kind,
                    title=title,
                    content=content,
                    privacy=privacy,
                    weight=weight if weight is not None else 0.75,
                    enabled=None if enabled is None else normalize_enabled(enabled, True),
                    session_id=session_id or None,
                    session_title=sess_title,
                    session_channel=sess_channel,
                    dedupe=True,
                    topic_key=topic_key,
                    supersedes=supersedes,
                    write_path="explicit",
                    prefer_node_id=semantic_target.id if semantic_target else None,
                )
                db.commit()
                similar_candidates: list[tuple[float, Any]] = [
                    (1.0, other) for other in before_similar
                ] + list(semantic_matches)
                similar_ids = {node.id}
                for _, other in similar_candidates:
                    if other.id in similar_ids:
                        continue
                    similar_ids.add(other.id)
                    similar_nodes.append(
                        {
                            "id": other.id,
                            "title": other.title,
                            "kind": other.kind,
                            "weight": round(other.weight, 3),
                        }
                    )
                if len(similar_nodes) < 5:
                    for other in find_similar_nodes(
                        db,
                        title=node.title,
                        content=node.content,
                        topic_key=node.topic_key,
                        kind=node.kind,
                        exclude_id=node.id,
                        limit=5,
                    ):
                        if other.id in similar_ids:
                            continue
                        similar_ids.add(other.id)
                        similar_nodes.append(
                            {
                                "id": other.id,
                                "title": other.title,
                                "kind": other.kind,
                                "weight": round(other.weight, 3),
                            }
                        )
                        if len(similar_nodes) >= 5:
                            break
                try:
                    await embed_nodes(db, [node])
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001
                    logger.exception("记忆节点向量生成失败")
                payload = serialize_node(node)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            return AgentToolResult(
                content=[TextContent(text=f"写入记忆失败：{exc}")],
                details={"error": str(exc)},
            )

        label = KIND_LABELS.get(kind, kind)
        enabled_now = bool(payload.get("enabled", True))
        status_line = (
            "该记忆已启用，已纳入知识图谱长期记忆，之后的对话（包括其他会话）都可以检索到它。"
            if enabled_now
            else "该记忆当前处于停用状态，不会被检索到；需要时可用 update_memory 重新启用。"
        )
        if similar_nodes:
            similar_lines = [
                "similar_existing（相似已有记忆，如需合并/调整请用 update_memory 或 merge_memory）："
            ]
            for item in similar_nodes:
                similar_lines.append(
                    f"- id={item['id']} [{item['kind']}] {item['title']}（权重 {item['weight']}）"
                )
            similar_text = "\n" + "\n".join(similar_lines)
        else:
            similar_text = "\nsimilar_existing：[]（没有相似已有记忆）"
        text = (
            f"已{'新建' if created else '更新'}记忆节点：{payload['title']}\n"
            f"类型：{label}\n"
            f"记忆节点 id：{payload['id']}\n"
            f"{status_line}"
            f"{similar_text}"
        )
        return AgentToolResult(
            content=[TextContent(text=text)],
            details={**payload, "similar_existing": similar_nodes},
        )

    async def search_memory(
        tool_call_id: str,
        params: Mapping[str, Any],
        abort_event: Any = None,
        on_update: Any = None,
    ) -> AgentToolResult[dict[str, Any]]:
        query = str(params.get("query") or "").strip()
        if not query:
            return AgentToolResult(
                content=[TextContent(text="检索记忆失败：query 不能为空")],
                details={"error": "empty_query", "nodes": []},
            )
        raw_limit = params.get("limit")
        limit = int(raw_limit) if isinstance(raw_limit, int) else 8
        limit = max(1, min(limit, 20))
        kind = str(params.get("kind") or "").strip().lower()

        try:
            from ..db import SessionLocal
            from ..memory.graph import memory_config, serialize_node
            from ..memory.retriever import search_nodes_hybrid, semantic_search

            with SessionLocal() as db:
                if not memory_config(db)["enabled"]:
                    return AgentToolResult(
                        content=[TextContent(text="检索记忆失败：知识图谱记忆功能当前已关闭")],
                        details={"error": "memory_disabled", "nodes": []},
                    )
                kinds = [kind] if kind else None
                nodes = await search_nodes_hybrid(
                    db, [query], limit=max(limit * 2, 12), kinds=kinds
                )
                if not nodes:
                    nodes = await semantic_search(
                        db, query, limit=max(limit * 2, 12), kinds=kinds
                    )
                if kind:
                    nodes = [node for node in nodes if node.kind == kind]
                nodes = nodes[:limit]
                payloads = [serialize_node(node) for node in nodes]
                lines: list[str] = []
                for node in nodes:
                    lines.extend(_node_lines(node))
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            return AgentToolResult(
                content=[TextContent(text=f"检索记忆失败：{exc}")],
                details={"error": str(exc), "nodes": []},
            )

        if not lines:
            text = f"没有检索到与「{query}」相关的记忆。"
        else:
            text = (
                f"检索到 {len(payloads)} 条与「{query}」相关的记忆：\n"
                + "\n".join(lines)
            )
        return AgentToolResult(
            content=[TextContent(text=_trim(text))],
            details={"query": query, "nodes": payloads},
        )

    async def list_memories(
        tool_call_id: str,
        params: Mapping[str, Any],
        abort_event: Any = None,
        on_update: Any = None,
    ) -> AgentToolResult[dict[str, Any]]:
        raw_limit = params.get("limit")
        limit = int(raw_limit) if isinstance(raw_limit, int) else 20
        limit = max(1, min(limit, 50))
        kind = str(params.get("kind") or "").strip().lower()
        kinds = [kind] if kind else ["fact", "summary", "task"]
        raw_include = params.get("include_superseded")
        if isinstance(raw_include, str):
            include_superseded = raw_include.strip().lower() in {
                "1",
                "true",
                "yes",
                "on",
                "是",
            }
        else:
            include_superseded = bool(raw_include)

        try:
            from ..db import SessionLocal
            from ..memory.graph import all_nodes, memory_config, serialize_node

            with SessionLocal() as db:
                if not memory_config(db)["enabled"]:
                    return AgentToolResult(
                        content=[TextContent(text="读取记忆失败：知识图谱记忆功能当前已关闭")],
                        details={"error": "memory_disabled", "nodes": []},
                    )
                nodes = all_nodes(
                    db,
                    kinds,
                    limit=limit,
                    exclude_superseded=True,
                )
                if include_superseded:
                    # 单独取回被取代的旧版本，避免它们因创建时早于当前版本
                    # 而被 limit 截断在列表外；按更新时间排序合并展示。
                    superseded_nodes = [
                        node
                        for node in all_nodes(
                            db,
                            kinds,
                            limit=max(limit * 4, 200),
                            exclude_superseded=False,
                        )
                        if node.superseded_by
                    ]
                    merged: dict[str, Any] = {node.id: node for node in nodes}
                    for node in superseded_nodes:
                        merged.setdefault(node.id, node)
                    nodes = sorted(
                        merged.values(),
                        key=lambda node: (
                            node.updated_at or node.created_at,
                            node.created_at,
                        ),
                        reverse=True,
                    )[:limit]
                payloads = [serialize_node(node) for node in nodes]
                lines: list[str] = []
                for node in nodes:
                    lines.extend(_node_lines(node, content_limit=160))
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            return AgentToolResult(
                content=[TextContent(text=f"读取记忆失败：{exc}")],
                details={"error": str(exc), "nodes": []},
            )

        if not lines:
            text = "当前没有符合条件的记忆节点。"
        else:
            scope = "（含已被取代的旧版本）" if include_superseded else "（仅未取代的当前版本）"
            text = f"最近的 {len(payloads)} 条记忆{scope}：\n" + "\n".join(lines)
        return AgentToolResult(
            content=[TextContent(text=_trim(text))],
            details={"nodes": payloads},
        )

    async def update_memory(
        tool_call_id: str,
        params: Mapping[str, Any],
        abort_event: Any = None,
        on_update: Any = None,
    ) -> AgentToolResult[dict[str, Any]]:
        node_id = str(params.get("node_id") or params.get("id") or "").strip()
        if not node_id:
            return AgentToolResult(
                content=[TextContent(text="修改记忆失败：缺少 node_id")],
                details={"error": "missing_node_id"},
            )

        content = params.get("content")
        if content is not None:
            content = str(content)
        title = params.get("title")
        if title is not None:
            title = str(title)
        kind = params.get("kind")
        if kind is not None:
            kind = str(kind).strip().lower()
            if kind not in {"summary", "fact"}:
                return AgentToolResult(
                    content=[TextContent(text="修改记忆失败：kind 只能是 summary 或 fact")],
                    details={"error": "invalid_kind"},
                )
        weight = params.get("weight")
        if weight is not None:
            try:
                weight = float(weight)
            except (TypeError, ValueError):
                return AgentToolResult(
                    content=[TextContent(text="修改记忆失败：weight 必须是 0-1 之间的数字")],
                    details={"error": "invalid_weight"},
                )
            if weight < 0 or weight > 1:
                return AgentToolResult(
                    content=[TextContent(text="修改记忆失败：weight 必须在 0-1 之间")],
                    details={"error": "invalid_weight"},
                )
        privacy = params.get("privacy")
        if privacy is not None:
            privacy = str(privacy).strip().lower()
            if privacy not in {"public", "private", "sensitive"}:
                return AgentToolResult(
                    content=[TextContent(text="修改记忆失败：privacy 只能是 public / private / sensitive")],
                    details={"error": "invalid_privacy"},
                )
        topic_key = params.get("topic_key")
        if topic_key is not None:
            topic_key = str(topic_key)
        supersedes = params.get("supersedes")
        if supersedes is not None:
            supersedes = str(supersedes)
        enabled = params.get("enabled")
        if enabled is not None:
            if isinstance(enabled, str):
                lowered = enabled.strip().lower()
                if lowered in {"true", "1", "yes", "on", "启用", "是"}:
                    enabled = True
                elif lowered in {"false", "0", "no", "off", "停用", "禁用", "否"}:
                    enabled = False
                else:
                    return AgentToolResult(
                        content=[TextContent(text="修改记忆失败：enabled 必须是布尔值（true / false）")],
                        details={"error": "invalid_enabled"},
                    )
            elif not isinstance(enabled, bool):
                return AgentToolResult(
                    content=[TextContent(text="修改记忆失败：enabled 必须是布尔值（true / false）")],
                    details={"error": "invalid_enabled"},
                )
        if (
            title is None
            and content is None
            and kind is None
            and weight is None
            and privacy is None
            and enabled is None
            and topic_key is None
            and supersedes is None
        ):
            return AgentToolResult(
                content=[
                    TextContent(
                        text="修改记忆失败：至少需要提供 title / content / kind / weight / privacy / "
                        "enabled / topic_key / supersedes 中的一项"
                    )
                ],
                details={"error": "no_changes"},
            )

        try:
            from ..db import SessionLocal
            from ..memory.embedding import embed_nodes
            from ..memory.graph import memory_config, serialize_node, update_node

            with SessionLocal() as db:
                if not memory_config(db)["enabled"]:
                    return AgentToolResult(
                        content=[TextContent(text="修改记忆失败：知识图谱记忆功能当前已关闭")],
                        details={"error": "memory_disabled"},
                    )
                node, changed = update_node(
                    db,
                    node_id,
                    title=title,
                    content=content,
                    kind=kind,
                    weight=weight,
                    privacy=privacy,
                    enabled=enabled,
                    topic_key=topic_key,
                    supersedes=supersedes,
                )
                if node is None:
                    db.rollback()
                    return AgentToolResult(
                        content=[TextContent(text=f"未找到记忆节点：{node_id}")],
                        details={"error": "not_found", "node_id": node_id},
                    )
                db.commit()
                if "content" in changed or "title" in changed:
                    try:
                        await embed_nodes(db, [node])
                    except asyncio.CancelledError:
                        raise
                    except Exception:  # noqa: BLE001
                        logger.exception("记忆节点向量生成失败")
                payload = serialize_node(node)
        except asyncio.CancelledError:
            raise
        except ValueError as exc:
            return AgentToolResult(
                content=[TextContent(text=f"修改记忆失败：{exc}")],
                details={"error": "conflict", "message": str(exc)},
            )
        except Exception as exc:  # noqa: BLE001
            return AgentToolResult(
                content=[TextContent(text=f"修改记忆失败：{exc}")],
                details={"error": str(exc)},
            )

        field_labels = {
            "title": "标题",
            "content": "内容",
            "kind": "类型",
            "weight": "权重",
            "privacy": "隐私级别",
            "enabled": "启用状态",
            "topic_key": "主题键",
            "supersedes": "取代关系",
        }
        if changed:
            changed_text = "、".join(field_labels.get(name, name) for name in changed)
        else:
            changed_text = "无（传入的值与现有内容一致）"
        text = (
            f"已更新记忆节点：{payload['title']}\n"
            f"记忆节点 id：{payload['id']}\n"
            f"修改字段：{changed_text}\n"
            f"当前类型：{KIND_LABELS.get(payload['kind'], payload['kind'])}｜"
            f"权重：{payload['weight']}｜隐私：{payload['privacy']}｜"
            f"启用：{'是' if payload.get('enabled', True) else '否（不参与检索）'}"
        )
        return AgentToolResult(
            content=[TextContent(text=text)],
            details={**payload, "changed": changed},
        )

    async def delete_memory(
        tool_call_id: str,
        params: Mapping[str, Any],
        abort_event: Any = None,
        on_update: Any = None,
    ) -> AgentToolResult[dict[str, Any]]:
        node_id = str(params.get("node_id") or params.get("id") or "").strip()
        if not node_id:
            return AgentToolResult(
                content=[TextContent(text="删除记忆失败：缺少 node_id")],
                details={"error": "missing node_id"},
            )
        references: list[dict[str, str]] = []
        try:
            from ..db import SessionLocal
            from ..memory.graph import (
                delete_node,
                find_node_references,
                memory_config,
            )

            with SessionLocal() as db:
                if not memory_config(db)["enabled"]:
                    return AgentToolResult(
                        content=[TextContent(text="删除记忆失败：知识图谱记忆功能当前已关闭")],
                        details={"error": "memory_disabled"},
                    )
                references = [
                    {"id": ref.id, "title": ref.title}
                    for ref in find_node_references(db, node_id)
                ]
                removed = delete_node(db, node_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            return AgentToolResult(
                content=[TextContent(text=f"删除记忆失败：{exc}")],
                details={"error": str(exc)},
            )
        if not removed:
            return AgentToolResult(
                content=[TextContent(text=f"未找到记忆节点：{node_id}")],
                details={"error": "not_found", "node_id": node_id},
            )
        text = f"已删除记忆节点：{node_id}"
        if references:
            text += (
                "\n注意：已有其他记忆引用了该节点，已自动加注「已删除」标记，涉及 "
                f"{len(references)} 条："
                + "、".join(f"{item['id']}（{item['title']}）" for item in references[:5])
            )
        return AgentToolResult(
            content=[TextContent(text=text)],
            details={"deleted": node_id, "references_annotated": references},
        )

    async def merge_memory(
        tool_call_id: str,
        params: Mapping[str, Any],
        abort_event: Any = None,
        on_update: Any = None,
    ) -> AgentToolResult[dict[str, Any]]:
        raw_ids = params.get("node_ids") or params.get("ids") or []
        if isinstance(raw_ids, str):
            raw_ids = [raw_ids]
        node_ids = [str(item).strip() for item in raw_ids if str(item).strip()]
        if not node_ids:
            return AgentToolResult(
                content=[TextContent(text="合并记忆失败：node_ids 不能为空")],
                details={"error": "missing_node_ids"},
            )
        target_id = str(params.get("target_id") or "").strip() or None
        title = str(params.get("title") or "").strip() or None
        content = params.get("content")
        content = str(content) if content is not None else None
        try:
            from ..db import SessionLocal
            from ..memory.embedding import embed_nodes
            from ..memory.graph import (
                memory_config,
                merge_nodes,
                serialize_node,
            )

            with SessionLocal() as db:
                if not memory_config(db)["enabled"]:
                    return AgentToolResult(
                        content=[TextContent(text="合并记忆失败：知识图谱记忆功能当前已关闭")],
                        details={"error": "memory_disabled"},
                    )
                target, merged_ids, warnings = merge_nodes(
                    db,
                    node_ids,
                    target_id=target_id,
                    title=title,
                    content=content,
                )
                if target is None:
                    db.rollback()
                    return AgentToolResult(
                        content=[TextContent(text="合并记忆失败：未找到有效的目标记忆节点")],
                        details={"error": "not_found", "warnings": warnings},
                    )
                db.commit()
                try:
                    await embed_nodes(db, [target])
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001
                    logger.exception("合并后的记忆向量生成失败")
                payload = serialize_node(target)
        except asyncio.CancelledError:
            raise
        except ValueError as exc:
            return AgentToolResult(
                content=[TextContent(text=f"合并记忆失败：{exc}")],
                details={"error": "invalid", "message": str(exc)},
            )
        except Exception as exc:  # noqa: BLE001
            return AgentToolResult(
                content=[TextContent(text=f"合并记忆失败：{exc}")],
                details={"error": str(exc)},
            )

        lines = [
            f"已合并 {len(merged_ids)} 条记忆到目标节点：{payload['title']}",
            f"目标记忆节点 id：{payload['id']}",
            f"被合并节点：{'、'.join(merged_ids) if merged_ids else '无'}",
        ]
        if warnings:
            lines.append("提示：" + "；".join(warnings))
        return AgentToolResult(
            content=[TextContent(text="\n".join(lines))],
            details={
                **payload,
                "merged_node_ids": merged_ids,
                "warnings": warnings,
            },
        )

    return [
        AgentTool(
            name="save_memory",
            label="写入记忆",
            description=(
                "把一条信息写入长期记忆知识图谱（跨对话共享）。当用户说「记住」「以后都…」"
                "「把我的偏好记下来」或提供了值得长期保留的稳定偏好、事实、约定时，必须调用本工具写入，"
                "不要回答「没有写入记忆的工具」。系统会自动按标题、topic_key 与正文相似度去重并合并，"
                "不会重复新建；请尽量填 topic_key（如 pref:reply_style）以保证同一主题稳定归并；"
                "若本条结论推翻了旧记忆，用 supersedes 传入旧节点 id。返回值会给出 similar_existing 相似节点列表。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "title": {"type": "string", "description": "记忆标题，简短概括，如「用户的回复风格偏好」"},
                    "content": {"type": "string", "description": "记忆的完整内容，写清具体细节，便于以后直接使用"},
                    "kind": {
                        "type": "string",
                        "enum": ["summary", "fact"],
                        "description": "节点类型：summary 用户偏好/结论（默认），fact 需要外部资料得到的事实资料",
                    },
                    "weight": {"type": "number", "description": "重要程度 0-1，默认 0.75"},
                    "privacy": {
                        "type": "string",
                        "enum": ["public", "private", "sensitive"],
                        "description": "隐私级别，默认 public（private 仅本会话可见，sensitive 不自动注入）",
                    },
                    "enabled": {
                        "type": "boolean",
                        "description": "是否启用，默认 true（启用）；false 表示写入后不参与检索",
                    },
                    "topic_key": {
                        "type": "string",
                        "description": "主题去重键，如 pref:reply_style / env:container_font；同一主题请复用相同 key",
                    },
                    "supersedes": {
                        "type": "string",
                        "description": "被本条新结论取代的旧记忆节点 id（可选）",
                    },
                },
                "required": ["title", "content"],
                "additionalProperties": False,
            },
            execute=save_memory,
        ),
        AgentTool(
            name="search_memory",
            label="检索记忆",
            description=(
                "主动检索长期记忆知识图谱（跨对话共享）。当需要回忆用户偏好、历史结论或其他对话里的信息，"
                "而系统自动注入的「长期记忆」上下文里没有时，调用本工具按关键词检索。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "检索关键词，如「回复风格 可爱 颜文字」"},
                    "limit": {"type": "integer", "description": "返回条数，默认 8，最多 20", "minimum": 1, "maximum": 20},
                    "kind": {
                        "type": "string",
                        "enum": ["raw", "tool", "fact", "summary", "task"],
                        "description": "只检索某一种节点类型，默认全部",
                    },
                },
                "required": ["query"],
                "additionalProperties": False,
            },
            execute=search_memory,
        ),
        AgentTool(
            name="list_memories",
            label="查看记忆",
            description="列出最近写入的长期记忆节点（默认 fact / summary / task，可按类型过滤）。",
            parameters={
                "type": "object",
                "properties": {
                    "limit": {"type": "integer", "description": "返回条数，默认 20，最多 50", "minimum": 1, "maximum": 50},
                    "kind": {
                        "type": "string",
                        "enum": ["raw", "tool", "fact", "summary", "task"],
                        "description": "节点类型，默认 fact / summary / task",
                    },
                    "include_superseded": {
                        "type": "boolean",
                        "description": "是否包含已被新结论取代的旧版本，默认 false",
                    },
                },
                "additionalProperties": False,
            },
            execute=list_memories,
        ),
        AgentTool(
            name="update_memory",
            label="修改记忆",
            description=(
                "按 node_id 精确修改一条已有记忆节点：可修改标题、内容、类型、权重、隐私级别、"
                "是否启用（enabled），只传需要修改的字段。用户要求「把某条记忆的权重调高」「改成敏感」"
                "「更新内容」「关闭/停用这条记忆」「启用这条记忆」时使用；"
                "enabled=false 关闭后该记忆不会再被检索到（但节点仍保留在图谱中），enabled=true 可重新启用。"
                "先用 search_memory / list_memories 拿到 node_id。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "node_id": {"type": "string", "description": "要修改的记忆节点 id"},
                    "title": {"type": "string", "description": "新的记忆标题"},
                    "content": {"type": "string", "description": "新的记忆完整内容"},
                    "kind": {
                        "type": "string",
                        "enum": ["summary", "fact"],
                        "description": "新的节点类型：summary 或 fact",
                    },
                    "weight": {
                        "type": "number",
                        "minimum": 0,
                        "maximum": 1,
                        "description": "新的重要程度 0-1",
                    },
                    "privacy": {
                        "type": "string",
                        "enum": ["public", "private", "sensitive"],
                        "description": "新的隐私级别",
                    },
                    "enabled": {
                        "type": "boolean",
                        "description": "是否启用：true 启用并可被检索，false 停用且不再被检索",
                    },
                    "topic_key": {
                        "type": "string",
                        "description": "新的主题去重键（可选，传空字符串可清除）",
                    },
                    "supersedes": {
                        "type": "string",
                        "description": "被本节点取代的旧记忆节点 id（可选，传空字符串可清除）",
                    },
                },
                "required": ["node_id"],
                "additionalProperties": False,
            },
            execute=update_memory,
        ),
        AgentTool(
            name="merge_memory",
            label="合并记忆",
            description=(
                "把多条同主题的记忆节点合并到目标节点：合并正文（自动去重）、取最高权重与最严格隐私，"
                "并把其他节点标记为已被取代（superseded_by，降权且不再被检索）。"
                "当巡检发现重复条目或模型希望把多条相似记忆收敛成一条时使用。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "node_ids": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "要合并的记忆节点 id 列表（包含目标节点）",
                    },
                    "target_id": {
                        "type": "string",
                        "description": "目标节点 id，默认取 node_ids 的第一个",
                    },
                    "title": {"type": "string", "description": "可选：合并后的新标题"},
                    "content": {"type": "string", "description": "可选：手动指定合并后的完整内容"},
                },
                "required": ["node_ids"],
                "additionalProperties": False,
            },
            execute=merge_memory,
        ),
        AgentTool(
            name="delete_memory",
            label="删除记忆",
            description=(
                "删除指定记忆节点（当用户明确要求忘掉某条记忆或删除错误记忆时使用）。"
                "若其他记忆正文引用了该节点 id，系统会自动加注「已删除」标记并在结果中告知。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "node_id": {"type": "string", "description": "记忆节点 id"},
                },
                "required": ["node_id"],
                "additionalProperties": False,
            },
            execute=delete_memory,
        ),
    ]


def build_tools(workspace_id: str | None = None, base_url: str = "") -> list[AgentTool]:
    tools: list[AgentTool] = [
        AgentTool(
            name="web_search",
            label="联网搜索",
            description=(
                "联网搜索网页信息。当问题涉及实时新闻、最新数据、"
                "你不确定的事实，或用户明确要求查资料时使用。"
                "关键词要简短具体；若返回结果不相关，请换用更精准的关键词再搜一次。"
                "回答时必须基于搜索结果，并标注来源链接。"
            ),
            parameters=WEB_SEARCH_SCHEMA,
            execute=_execute_web_search,
        )
    ]
    if workspace_id:
        tools.extend(_workspace_tools(workspace_id, base_url=base_url))
        tools.extend(_scheduled_task_tools(workspace_id))
        tools.extend(_memory_tools(workspace_id))
    return tools
