"""本地工具：文件读写、目录浏览、命令执行（写/执行需要确认）。"""

from __future__ import annotations

import asyncio
import subprocess
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from typing import Any

from pi_agent.agent_core import AgentTool, AgentToolResult, TextContent

Approval = Callable[[str], Awaitable[bool]]

MAX_OUTPUT = 6000


def _content(text: str) -> list[TextContent]:
    return [TextContent(text=text[:MAX_OUTPUT])]


def _resolve(path_text: str, cwd: Path) -> Path:
    candidate = Path(path_text).expanduser()
    return candidate if candidate.is_absolute() else (cwd / candidate)


async def _confirm(approve: Approval, auto_approve: bool, message: str) -> bool:
    if auto_approve:
        return True
    return await approve(message)


def _format_size(content: str) -> str:
    return f"{len(content)} 字符 / {len(content.encode('utf-8'))} 字节"


def build_local_tools(
    cwd: Path,
    approve: Approval,
    *,
    auto_approve: bool = False,
) -> list[AgentTool]:
    """构造本地工具集合；文件写入与命令执行默认需要用户确认。"""

    async def read_file(
        tool_call_id: str,
        params: Mapping[str, Any],
        abort_event: Any = None,
        on_update: Any = None,
    ) -> AgentToolResult[dict[str, Any]]:
        path = _resolve(str(params.get("path") or ""), cwd)
        if not path.is_file():
            return AgentToolResult(
                content=_content(f"文件不存在：{path}"),
                details={"path": str(path), "error": "not_found"},
            )

        text = path.read_text(encoding="utf-8", errors="replace")
        lines = text.splitlines()
        start = max(1, int(params.get("start_line") or 1))
        end_raw = params.get("end_line")
        end = int(end_raw) if isinstance(end_raw, int) and end_raw >= start else len(lines)
        selected = lines[start - 1 : end]
        body = "\n".join(
            f"{number:>5}\t{line}" for number, line in enumerate(selected, start=start)
        )
        return AgentToolResult(
            content=_content(f"{path}（共 {len(lines)} 行）\n{body}"),
            details={"path": str(path), "lines": len(selected)},
        )

    async def write_file(
        tool_call_id: str,
        params: Mapping[str, Any],
        abort_event: Any = None,
        on_update: Any = None,
    ) -> AgentToolResult[dict[str, Any]]:
        path = _resolve(str(params.get("path") or ""), cwd)
        content = str(params.get("content") or "")
        if not await _confirm(
            approve,
            auto_approve,
            f"写入文件 {path}（{_format_size(content)}）\n预览：\n{content[:500]}",
        ):
            return AgentToolResult(
                content=_content("用户拒绝写入，文件未修改"),
                details={"path": str(path), "approved": False},
            )

        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return AgentToolResult(
            content=_content(f"已写入 {path}（{_format_size(content)}）"),
            details={"path": str(path), "approved": True},
        )

    async def list_files(
        tool_call_id: str,
        params: Mapping[str, Any],
        abort_event: Any = None,
        on_update: Any = None,
    ) -> AgentToolResult[dict[str, Any]]:
        base = _resolve(str(params.get("path") or "."), cwd)
        pattern = str(params.get("pattern") or "*")
        if not base.is_dir():
            return AgentToolResult(
                content=_content(f"目录不存在：{base}"),
                details={"path": str(base), "error": "not_found"},
            )

        entries = sorted(base.glob(pattern))[:200]
        lines = []
        for entry in entries:
            try:
                relative = entry.relative_to(base)
            except ValueError:
                relative = entry
            suffix = "/" if entry.is_dir() else ""
            lines.append(f"{relative}{suffix}")
        body = "\n".join(lines) or "（空目录）"
        return AgentToolResult(
            content=_content(f"{base} 下共 {len(entries)} 项：\n{body}"),
            details={"path": str(base), "count": len(entries)},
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

        timeout = params.get("timeout_seconds")
        seconds = int(timeout) if isinstance(timeout, int) else 120
        seconds = max(5, min(seconds, 600))

        if not await _confirm(
            approve, auto_approve, f"执行命令（{cwd}）：\n{command}"
        ):
            return AgentToolResult(
                content=_content("用户拒绝执行命令"),
                details={"command": command, "approved": False},
            )

        try:
            result = await asyncio.to_thread(
                subprocess.run,
                command,
                shell=True,
                cwd=str(cwd),
                capture_output=True,
                text=True,
                timeout=seconds,
            )
        except subprocess.TimeoutExpired:
            return AgentToolResult(
                content=_content(f"命令超时（>{seconds}s）：{command}"),
                details={"command": command, "error": "timeout"},
            )

        output = (
            f"退出码：{result.returncode}\n"
            f"STDOUT:\n{result.stdout[-4000:] or '（空）'}\n"
            f"STDERR:\n{result.stderr[-2000:] or '（空）'}"
        )
        return AgentToolResult(
            content=_content(output),
            details={
                "command": command,
                "exit_code": result.returncode,
                "cwd": str(cwd),
            },
        )

    return [
        AgentTool(
            name="read_file",
            label="读取文件",
            description="读取本地文本文件，可按行号范围截取。返回带行号的内容。",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "文件路径，相对当前工作目录或绝对路径"},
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
            description="创建或覆盖本地文本文件（会自动创建父目录）。执行前需要用户确认。",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "文件路径"},
                    "content": {"type": "string", "description": "完整文件内容"},
                },
                "required": ["path", "content"],
                "additionalProperties": False,
            },
            execute=write_file,
        ),
        AgentTool(
            name="list_files",
            label="浏览目录",
            description="列出目录下的文件与子目录，支持 glob 模式。",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "目录路径，默认当前目录"},
                    "pattern": {"type": "string", "description": "glob 模式，例如 **/*.py"},
                },
                "additionalProperties": False,
            },
            execute=list_files,
        ),
        AgentTool(
            name="run_command",
            label="执行命令",
            description="在当前工作目录执行 shell 命令并返回输出。执行前需要用户确认。",
            parameters={
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "要执行的命令"},
                    "timeout_seconds": {
                        "type": "integer",
                        "minimum": 5,
                        "maximum": 600,
                        "description": "超时秒数，默认 120",
                    },
                },
                "required": ["command"],
                "additionalProperties": False,
            },
            execute=run_command,
        ),
    ]
