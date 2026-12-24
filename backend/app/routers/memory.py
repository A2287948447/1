from __future__ import annotations

from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import settings
from ..db import get_db
from ..memory.daily import run_daily
from ..memory.embedding import (
    backfill_embeddings,
    embedding_stats,
    exported_embeddings,
)
from ..memory.retriever import prepare_context
from ..memory.writer import ingest_turn, refresh_session_summary
from ..memory.graph import (
    NODE_KINDS,
    SETTING_DAILY_TIME,
    SETTING_ENABLED,
    graph_payload,
    memory_config,
    node_detail,
    serialize_node,
    set_setting,
    stats,
    delete_node,
    delete_nodes,
)
from ..memory.service import model_from_config, resolve_chat_model
from ..models import MemoryJobRun
from ..schemas import (
    MemoryBatchDeleteRequest,
    MemoryGraphRead,
    MemoryIngestRequest,
    MemoryJobRead,
    MemoryRetrieveRequest,
    MemoryRetrieveResponse,
    MemorySettingsRead,
    MemorySettingsUpdate,
)

router = APIRouter(prefix="/api/memory", tags=["memory"])


def _settings_payload(db: Session) -> MemorySettingsRead:
    config = memory_config(db)
    resolved = resolve_chat_model(db)
    model_name = resolved[0].id if resolved else None
    return MemorySettingsRead(
        enabled=config["enabled"],
        daily_time=config["daily_time"],
        last_run_date=config["last_run_date"],
        device=settings.device_name,
        model=model_name,
    )


@router.get("/graph", response_model=MemoryGraphRead)
def get_graph(
    kinds: str | None = Query(default=None, description="逗号分隔：raw,fact,summary"),
    session_id: str | None = Query(default=None, description="按会话 id 过滤节点"),
    db: Session = Depends(get_db),
) -> MemoryGraphRead:
    selected = [kind for kind in (kinds or "").split(",") if kind in NODE_KINDS] or None
    payload = graph_payload(db, selected, session_id=(session_id or "").strip() or None)
    stats_payload = stats(db)
    stats_payload["embeddings"] = embedding_stats(db)
    nodes = [serialize_node(node) for node in payload["nodes"]]
    edges = [
        {
            "id": edge.id,
            "source_id": edge.source_id,
            "target_id": edge.target_id,
            "relation": edge.relation,
            "reason": edge.reason,
            "weight": edge.weight,
            "privacy": edge.privacy,
        }
        for edge in payload["edges"]
    ]
    return MemoryGraphRead(
        nodes=nodes,
        edges=edges,
        stats=stats_payload,
    )


@router.get("/stats")
def get_stats(db: Session = Depends(get_db)) -> dict[str, object]:
    stats_payload = stats(db)
    stats_payload["embeddings"] = embedding_stats(db)
    return stats_payload


@router.post("/embeddings/backfill")
async def backfill_memory_embeddings(
    force: bool = Query(default=False, description="忽略已有向量，全部重新生成"),
    limit: int = Query(default=500, ge=1, le=5000, description="本次最多处理的节点数"),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    """手动补全 / 重建记忆节点向量（老数据或切换模型后使用）。"""

    return await backfill_embeddings(db, limit=limit, force=force)


@router.get("/embeddings")
def list_memory_embeddings(
    limit: int = Query(default=500, ge=1, le=5000),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    """导出节点向量（供后续可视化降维 / 聚类使用）。"""

    info = embedding_stats(db, check_stale=False)
    return {
        "model": info["model"],
        "dim": info["dim"],
        "nodes": exported_embeddings(db, limit=limit),
    }


@router.get("/settings", response_model=MemorySettingsRead)
def get_settings(db: Session = Depends(get_db)) -> MemorySettingsRead:
    return _settings_payload(db)


@router.patch("/settings", response_model=MemorySettingsRead)
def update_settings(
    payload: MemorySettingsUpdate, db: Session = Depends(get_db)
) -> MemorySettingsRead:
    if payload.enabled is not None:
        set_setting(db, SETTING_ENABLED, "1" if payload.enabled else "0")
    if payload.daily_time is not None:
        set_setting(db, SETTING_DAILY_TIME, payload.daily_time)
    return _settings_payload(db)


@router.get("/nodes/{node_id}")
def get_node(node_id: str, db: Session = Depends(get_db)) -> dict[str, object]:
    detail = node_detail(db, node_id)
    if detail is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "记忆节点不存在")
    return detail


@router.delete("/nodes/{node_id}", status_code=status.HTTP_204_NO_CONTENT)
def remove_node(node_id: str, db: Session = Depends(get_db)) -> None:
    if not delete_node(db, node_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "记忆节点不存在")


@router.post("/nodes/batch-delete")
def remove_nodes(payload: MemoryBatchDeleteRequest, db: Session = Depends(get_db)) -> dict[str, int]:
    return {"deleted": delete_nodes(db, payload.ids)}


@router.get("/jobs", response_model=list[MemoryJobRead])
def list_jobs(limit: int = 10, db: Session = Depends(get_db)) -> list[MemoryJobRun]:
    stmt = select(MemoryJobRun).order_by(MemoryJobRun.started_at.desc()).limit(limit)
    return list(db.scalars(stmt).all())


@router.post("/jobs/run")
async def trigger_daily(day: str | None = None, db: Session = Depends(get_db)) -> dict[str, object]:
    resolved = resolve_chat_model(db)
    if resolved is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "还没有可用的 API 源，无法整理记忆")

    target = date.fromisoformat(day) if day else date.today()
    model, api_key = resolved
    return await run_daily(model=model, api_key=api_key, day=target)


@router.post("/retrieve", response_model=MemoryRetrieveResponse)
async def retrieve_memory(
    payload: MemoryRetrieveRequest, db: Session = Depends(get_db)
) -> MemoryRetrieveResponse:
    """本地 CLI 回答前调用：返回可追溯的记忆上下文。"""

    resolved = model_from_config(db, payload.llm)
    if resolved is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "没有可用的模型配置")
    if not memory_config(db)["enabled"]:
        return MemoryRetrieveResponse(used=False)

    model, api_key = resolved
    prepared = await prepare_context(
        db,
        model=model,
        api_key=api_key,
        question=payload.question,
        session_id=payload.session_id,
    )
    return MemoryRetrieveResponse(**prepared)


@router.post("/ingest")
async def ingest_memory(
    payload: MemoryIngestRequest, db: Session = Depends(get_db)
) -> dict[str, object]:
    """本地 CLI 回答后调用：把这一轮对话写入图谱（含工具结果）。"""

    resolved = model_from_config(db, payload.llm)
    if resolved is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "没有可用的模型配置")
    if not memory_config(db)["enabled"]:
        return {"stored": False, "created_nodes": 0, "created_edges": 0, "nodes": []}

    model, api_key = resolved
    result = await ingest_turn(
        db,
        model=model,
        api_key=api_key,
        session_id=payload.session_id or "",
        user_text=payload.user_text,
        assistant_text=payload.assistant_text,
        message_id=None,
        tool_notes=payload.tool_notes,
        referenced_nodes=[{"id": node_id} for node_id in payload.referenced_node_ids],
    )
    if payload.session_id:
        try:
            summary = await refresh_session_summary(
                db,
                model=model,
                api_key=api_key,
                session_id=payload.session_id,
            )
            if summary:
                result["session"] = summary
        except Exception:  # noqa: BLE001
            pass
    return result
