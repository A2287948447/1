"""工作区 REST API：文件树、读写、编辑、删除与命令执行、文件预览。"""

from __future__ import annotations

from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session

from .. import workspace as ws
from ..db import get_db
from ..models import ChatSession
from ..schemas import (
    WorkspaceEntry,
    WorkspaceExecRequest,
    WorkspaceExecResult,
    WorkspaceFileRead,
    WorkspaceFileWrite,
    WorkspacePathRequest,
    WorkspaceRenameRequest,
    WorkspaceTreeRead,
)

router = APIRouter(prefix="/api/workspaces", tags=["workspaces"])


def _ensure_workspace_exists(db: Session, workspace_id: str) -> None:
    if workspace_id == ws.COMMON_WORKSPACE_ID:
        return
    if db.get(ChatSession, workspace_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "会话不存在")


def _handle_error(exc: Exception) -> HTTPException:
    if isinstance(exc, ws.WorkspaceNotFound):
        return HTTPException(status.HTTP_404_NOT_FOUND, str(exc))
    if isinstance(exc, ws.WorkspacePathError):
        return HTTPException(status.HTTP_400_BAD_REQUEST, str(exc))
    if isinstance(exc, ws.WorkspaceError):
        return HTTPException(status.HTTP_400_BAD_REQUEST, str(exc))
    return HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, str(exc))


@router.get("/{workspace_id}/tree", response_model=WorkspaceTreeRead)
def get_tree(workspace_id: str, db: Session = Depends(get_db)) -> WorkspaceTreeRead:
    _ensure_workspace_exists(db, workspace_id)
    try:
        entries = ws.list_tree(workspace_id)
    except Exception as exc:  # noqa: BLE001
        raise _handle_error(exc) from exc
    return WorkspaceTreeRead(
        workspace_id=workspace_id,
        entries=[WorkspaceEntry.model_validate(item) for item in entries],
        truncated=False,
    )


@router.get("/{workspace_id}/file", response_model=WorkspaceFileRead)
def get_file(
    workspace_id: str,
    path: str = Query(...),
    db: Session = Depends(get_db),
) -> WorkspaceFileRead:
    _ensure_workspace_exists(db, workspace_id)
    try:
        return WorkspaceFileRead.model_validate(ws.read_file(workspace_id, path))
    except Exception as exc:  # noqa: BLE001
        raise _handle_error(exc) from exc


@router.put("/{workspace_id}/file", response_model=WorkspaceFileRead)
def put_file(
    workspace_id: str,
    payload: WorkspaceFileWrite,
    db: Session = Depends(get_db),
) -> WorkspaceFileRead:
    _ensure_workspace_exists(db, workspace_id)
    try:
        return WorkspaceFileRead.model_validate(
            ws.write_file(workspace_id, payload.path, payload.content)
        )
    except Exception as exc:  # noqa: BLE001
        raise _handle_error(exc) from exc


@router.post("/{workspace_id}/dir", status_code=status.HTTP_201_CREATED)
def create_dir(
    workspace_id: str,
    payload: WorkspacePathRequest,
    db: Session = Depends(get_db),
) -> dict[str, object]:
    _ensure_workspace_exists(db, workspace_id)
    try:
        return ws.make_dir(workspace_id, payload.path)
    except Exception as exc:  # noqa: BLE001
        raise _handle_error(exc) from exc


@router.post("/{workspace_id}/rename")
def rename_entry(
    workspace_id: str,
    payload: WorkspaceRenameRequest,
    db: Session = Depends(get_db),
) -> dict[str, object]:
    _ensure_workspace_exists(db, workspace_id)
    try:
        return ws.rename_entry(workspace_id, payload.path, payload.new_path)
    except Exception as exc:  # noqa: BLE001
        raise _handle_error(exc) from exc


@router.delete("/{workspace_id}/entry", status_code=status.HTTP_204_NO_CONTENT)
def delete_entry(
    workspace_id: str,
    path: str = Query(...),
    db: Session = Depends(get_db),
) -> None:
    _ensure_workspace_exists(db, workspace_id)
    try:
        ws.delete_entry(workspace_id, path)
    except Exception as exc:  # noqa: BLE001
        raise _handle_error(exc) from exc


@router.post("/{workspace_id}/exec", response_model=WorkspaceExecResult)
async def exec_command(
    workspace_id: str,
    payload: WorkspaceExecRequest,
    db: Session = Depends(get_db),
) -> WorkspaceExecResult:
    _ensure_workspace_exists(db, workspace_id)
    try:
        result = await ws.run_command(
            workspace_id,
            payload.command,
            cwd=payload.cwd,
            timeout=payload.timeout,
        )
    except Exception as exc:  # noqa: BLE001
        raise _handle_error(exc) from exc
    return WorkspaceExecResult.model_validate(result)


@router.get("/{workspace_id}/site/{file_path:path}")
def site_file(
    workspace_id: str,
    file_path: str = "",
    db: Session = Depends(get_db),
) -> FileResponse:
    """直接提供工作区内的 H5 / HTML 页面及其相对路径子资源（css / js / 图片）。

    访问 ``/api/workspaces/<id>/site/demo/index.html`` 时，页面里的
    ``style.css`` / ``app.js`` 等相对引用会自然解析为同目录下的文件，
    因此 H5 页面可以完整运行。目录默认指向其 ``index.html``。
    """
    _ensure_workspace_exists(db, workspace_id)
    try:
        _, target, _ = ws.resolve_path(workspace_id, file_path)
    except Exception as exc:  # noqa: BLE001
        raise _handle_error(exc) from exc
    if target.is_dir():
        target = target / "index.html"
    if not target.exists() or not target.is_file():
        raise HTTPException(status.HTTP_404_NOT_FOUND, "文件不存在")

    mime = ws.guess_mime(target)
    # 页面会被前端 iframe 以 sandbox 属性隔离预览；用户在新窗口直接打开时
    # 不额外限制脚本，保证 H5 的交互、动画与 localStorage 正常工作。
    headers: dict[str, str] = {
        "X-Content-Type-Options": "nosniff",
        "Cache-Control": "no-cache",
    }
    return FileResponse(target, media_type=mime, headers=headers)


@router.get("/{workspace_id}/raw")
def raw_file(
    workspace_id: str,
    path: str = Query(...),
    download: bool = Query(False),
    db: Session = Depends(get_db),
) -> FileResponse:
    """以内联方式返回工作区文件，供前台预览图片 / PDF / HTML 等。"""
    _ensure_workspace_exists(db, workspace_id)
    try:
        _, target, _ = ws.resolve_path(workspace_id, path)
    except Exception as exc:  # noqa: BLE001
        raise _handle_error(exc) from exc
    if not target.exists() or not target.is_file():
        raise HTTPException(status.HTTP_404_NOT_FOUND, "文件不存在")

    mime = ws.guess_mime(target)
    headers: dict[str, str] = {"X-Content-Type-Options": "nosniff"}
    disposition = "attachment" if download else "inline"
    headers["Content-Disposition"] = (
        f"{disposition}; filename*=UTF-8''{quote(target.name)}"
    )
    # HTML/SVG 直接打开时也禁止执行脚本，防止工作区文件影响主站
    if mime in ("text/html", "image/svg+xml", "application/xhtml+xml"):
        headers["Content-Security-Policy"] = "sandbox"
    return FileResponse(target, media_type=mime, headers=headers)
