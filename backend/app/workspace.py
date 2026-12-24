"""会话工作区：每个对话一个独立目录 + 一个通用公共工作区。

所有工作区目录都位于实体磁盘目录（默认 ``backend/data/workspaces``）下，
容器部署时随 ``backend/data`` 一并挂载，重启后不会丢失。
"""

from __future__ import annotations

import asyncio
import mimetypes
import os
import re
import shutil
import signal
import time
from pathlib import Path
from typing import Any, Literal

from .config import settings

COMMON_WORKSPACE_ID = "common"

_WORKSPACE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
# 浏览文件树时跳过的重型/隐藏目录，避免一次性扫描过多文件
_SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", ".idea", ".vscode"}
MAX_TREE_DEPTH = 8
MAX_TREE_ENTRIES = 2000
MAX_OUTPUT_CHARS = 120_000


class WorkspaceError(Exception):
    """工作区操作失败（消息可直接展示给用户）。"""


class WorkspacePathError(WorkspaceError):
    """非法的路径（越界、绝对路径等）。"""


class WorkspaceNotFound(WorkspaceError):
    """文件或目录不存在。"""


def workspaces_root() -> Path:
    root = Path(settings.workspace_dir).expanduser()
    root.mkdir(parents=True, exist_ok=True)
    return root.resolve()


def workspace_dir(workspace_id: str) -> Path:
    """返回工作区根目录（自动创建），避免重启后目录丢失。"""
    workspace_id = (workspace_id or "").strip()
    if not _WORKSPACE_ID_RE.match(workspace_id):
        raise WorkspacePathError("非法的工作区标识")
    root = workspaces_root()
    if workspace_id == COMMON_WORKSPACE_ID:
        path = root / COMMON_WORKSPACE_ID
    else:
        path = root / "sessions" / workspace_id
    path.mkdir(parents=True, exist_ok=True)
    return path


def ensure_workspace(workspace_id: str) -> Path:
    return workspace_dir(workspace_id)


def _normalize_rel(rel: str | None) -> str:
    raw = (rel or "").replace("\\", "/").strip()
    if raw in ("", ".", "./"):
        return ""
    # 绝对路径 / Windows 盘符路径一律拒绝
    if raw.startswith("/") or re.match(r"^[A-Za-z]:", raw):
        raise WorkspacePathError("必须使用工作区内的相对路径")
    text = raw
    while text.startswith("./"):
        text = text[2:]
    text = text.rstrip("/")
    if not text:
        return ""
    if any(part in ("", ".", "..") for part in text.split("/")):
        raise WorkspacePathError("路径中不允许包含 .. 或空段")
    return text


def resolve_path(workspace_id: str, rel: str | None = None) -> tuple[Path, Path, str]:
    """把相对路径解析到工作区内，返回 (工作区根目录, 目标路径, 规范化相对路径)。

    通过 resolve() 检查符号链接，确保无法通过符号链接逃逸出工作区。
    """
    root = workspace_dir(workspace_id)
    rel_text = _normalize_rel(rel)
    target = (root / rel_text).resolve() if rel_text else root
    root_resolved = root.resolve()
    if target != root_resolved and not target.is_relative_to(root_resolved):
        raise WorkspacePathError("路径超出工作区范围")
    return root_resolved, target, rel_text


def _mtime(path: Path) -> str | None:
    try:
        from datetime import datetime, timezone

        return datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc).isoformat()
    except OSError:
        return None


def _entry_payload(path: Path, root: Path) -> dict[str, Any]:
    rel = path.relative_to(root).as_posix()
    try:
        stat = path.stat()
        size = stat.st_size
        modified = _mtime(path)
    except OSError:
        size = 0
        modified = None
    return {
        "name": path.name,
        "path": rel,
        "type": "dir" if path.is_dir() else "file",
        "size": size,
        "modified_at": modified,
    }


def list_tree(workspace_id: str, rel: str | None = None) -> list[dict[str, Any]]:
    """返回目录树（嵌套结构，限制深度与条目数）。"""
    root, target, _ = resolve_path(workspace_id, rel)
    if not target.exists():
        raise WorkspaceNotFound("目录不存在")
    if not target.is_dir():
        raise WorkspaceError("目标不是目录")

    counter = {"total": 0}

    def build(current: Path, depth: int) -> list[dict[str, Any]]:
        if depth > MAX_TREE_DEPTH or counter["total"] >= MAX_TREE_ENTRIES:
            return []
        try:
            children = list(current.iterdir())
        except OSError:
            return []
        entries: list[dict[str, Any]] = []
        children.sort(key=lambda item: (not item.is_dir(), item.name.lower()))
        for child in children:
            if counter["total"] >= MAX_TREE_ENTRIES:
                break
            if child.name in _SKIP_DIRS:
                continue
            try:
                is_dir = child.is_dir()
                is_symlink = child.is_symlink()
            except OSError:
                continue
            counter["total"] += 1
            payload = _entry_payload(child, root)
            if is_dir and not is_symlink:
                payload["children"] = build(child, depth + 1)
            entries.append(payload)
        return entries

    return build(target, 0)


def list_paths(
    workspace_id: str,
    rel: str | None = None,
    *,
    recursive: bool = True,
    limit: int = 500,
) -> list[str]:
    """返回工作区内的相对路径列表（供 agent 浏览目录使用）。"""
    root, target, rel_text = resolve_path(workspace_id, rel)
    if not target.exists():
        raise WorkspaceNotFound("目录不存在")
    if not target.is_dir():
        return [rel_text]

    results: list[str] = []

    def walk(current: Path) -> None:
        if len(results) >= limit:
            return
        try:
            children = sorted(current.iterdir(), key=lambda item: (not item.is_dir(), item.name.lower()))
        except OSError:
            return
        for child in children:
            if len(results) >= limit:
                return
            if child.name in _SKIP_DIRS:
                continue
            results.append(child.relative_to(root).as_posix() + ("/" if child.is_dir() else ""))
            if recursive and child.is_dir() and not child.is_symlink():
                walk(child)

    walk(target)
    return results


def guess_mime(path: Path) -> str:
    custom = {
        ".md": "text/markdown",
        ".markdown": "text/markdown",
        ".vue": "text/plain",
        ".ts": "text/plain",
        ".tsx": "text/plain",
        ".jsx": "text/plain",
        ".py": "text/plain",
        ".json": "application/json",
        ".yaml": "text/plain",
        ".yml": "text/plain",
        ".toml": "text/plain",
        ".html": "text/html",
        ".htm": "text/html",
        ".svg": "image/svg+xml",
        ".csv": "text/csv",
    }
    suffix = path.suffix.lower()
    if suffix in custom:
        return custom[suffix]
    mime, _ = mimetypes.guess_type(str(path))
    return mime or "application/octet-stream"


def read_file(workspace_id: str, rel: str) -> dict[str, Any]:
    _, target, rel_text = resolve_path(workspace_id, rel)
    if not rel_text:
        raise WorkspacePathError("必须指定文件路径")
    if not target.exists():
        raise WorkspaceNotFound("文件不存在")
    if target.is_dir():
        raise WorkspaceError("目标是目录，不能作为文件读取")

    size = target.stat().st_size
    limit = settings.workspace_max_file_size
    too_large = size > limit
    binary = False
    content = ""
    if not too_large:
        raw = target.read_bytes()
        if b"\x00" in raw[:8192]:
            binary = True
        else:
            try:
                content = raw.decode("utf-8")
            except UnicodeDecodeError:
                binary = True
    else:
        # 超过大小限制时不加载正文，仅返回元信息
        binary = False

    return {
        "path": rel_text,
        "name": target.name,
        "size": size,
        "modified_at": _mtime(target),
        "binary": binary,
        "too_large": too_large,
        "content": content,
        "mime": guess_mime(target),
    }


def write_file(workspace_id: str, rel: str, content: str) -> dict[str, Any]:
    _, target, rel_text = resolve_path(workspace_id, rel)
    if not rel_text:
        raise WorkspacePathError("必须指定文件路径")
    if target.exists() and target.is_dir():
        raise WorkspaceError("目标是目录，不能写入文件")
    target.parent.mkdir(parents=True, exist_ok=True)
    # 二次校验，防止父目录中存在指向外部的符号链接
    root_resolved = workspace_dir(workspace_id).resolve()
    resolved = target.resolve()
    if resolved != root_resolved and not resolved.is_relative_to(root_resolved):
        raise WorkspacePathError("路径超出工作区范围")
    target.write_text(content, encoding="utf-8")
    return read_file(workspace_id, rel_text)


def make_dir(workspace_id: str, rel: str) -> dict[str, Any]:
    root, target, rel_text = resolve_path(workspace_id, rel)
    if not rel_text:
        raise WorkspacePathError("必须指定目录路径")
    if target.exists() and not target.is_dir():
        raise WorkspaceError("已存在同名文件")
    target.mkdir(parents=True, exist_ok=True)
    return {"path": rel_text, "name": target.name, "type": "dir", "modified_at": _mtime(target)}


def delete_entry(workspace_id: str, rel: str) -> None:
    root, target, rel_text = resolve_path(workspace_id, rel)
    if not rel_text or target == root:
        raise WorkspacePathError("不能删除工作区根目录")
    if not target.exists():
        raise WorkspaceNotFound("文件或目录不存在")
    if target.is_dir():
        shutil.rmtree(target)
    else:
        target.unlink()


def rename_entry(workspace_id: str, rel: str, new_rel: str) -> dict[str, Any]:
    root, source, rel_text = resolve_path(workspace_id, rel)
    if not rel_text or source == root:
        raise WorkspacePathError("不能重命名工作区根目录")
    if not source.exists():
        raise WorkspaceNotFound("文件或目录不存在")
    _, destination, new_rel_text = resolve_path(workspace_id, new_rel)
    if not new_rel_text:
        raise WorkspacePathError("必须指定新路径")
    if destination.exists():
        raise WorkspaceError("目标路径已存在")
    destination.parent.mkdir(parents=True, exist_ok=True)
    source.rename(destination)
    return _entry_payload(destination, root)


def _decode_output(data: bytes | None) -> tuple[str, bool]:
    text = (data or b"").decode("utf-8", errors="replace")
    if len(text) > MAX_OUTPUT_CHARS:
        return text[-MAX_OUTPUT_CHARS:], True
    return text, False


async def run_command(
    workspace_id: str,
    command: str,
    *,
    cwd: str | None = ".",
    timeout: float | None = None,
) -> dict[str, Any]:
    """在工作区内执行 shell 命令（带超时与输出上限）。"""
    workspace = workspace_dir(workspace_id)
    _, cwd_path, cwd_rel = resolve_path(workspace_id, cwd or ".")
    if not cwd_path.exists():
        cwd_path.mkdir(parents=True, exist_ok=True)
    if not cwd_path.is_dir():
        raise WorkspaceError("工作目录不存在")

    command_text = (command or "").strip()
    if not command_text:
        raise WorkspaceError("命令不能为空")

    seconds = float(timeout) if timeout else float(settings.workspace_exec_timeout)
    seconds = max(1.0, min(seconds, 120.0))

    env = os.environ.copy()
    env["MILO_WORKSPACE"] = str(workspace)
    env.setdefault("PYTHONUNBUFFERED", "1")

    is_windows = os.name == "nt"
    kwargs: dict[str, Any] = {}
    if not is_windows:
        kwargs["start_new_session"] = True

    started = time.monotonic()
    proc = await asyncio.create_subprocess_shell(
        command_text,
        cwd=str(cwd_path),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
        **kwargs,
    )

    timed_out = False
    try:
        stdout_bytes, stderr_bytes = await asyncio.wait_for(proc.communicate(), timeout=seconds)
    except asyncio.TimeoutError:
        timed_out = True
        try:
            if is_windows:
                proc.kill()
            else:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            try:
                proc.kill()
            except ProcessLookupError:
                pass
        try:
            stdout_bytes, stderr_bytes = await asyncio.wait_for(proc.communicate(), timeout=5)
        except (asyncio.TimeoutError, OSError):
            stdout_bytes, stderr_bytes = b"", b""

    stdout, stdout_truncated = _decode_output(stdout_bytes)
    stderr, stderr_truncated = _decode_output(stderr_bytes)
    duration_ms = int((time.monotonic() - started) * 1000)

    return {
        "command": command_text,
        "cwd": cwd_rel or ".",
        "stdout": stdout,
        "stderr": stderr,
        "exit_code": None if timed_out else proc.returncode,
        "timed_out": timed_out,
        "truncated": stdout_truncated or stderr_truncated,
        "duration_ms": duration_ms,
    }
