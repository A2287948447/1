"""每日记忆整理：把当天的原始/事实节点收敛成总结节点，并支持定时触发。"""

from __future__ import annotations

import asyncio
import logging
from datetime import date, datetime, time, timedelta, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from pi_agent.agent_core import Model

from ..db import SessionLocal
from ..models import MemoryJobRun, MemoryNode, utcnow
from .graph import SETTING_LAST_RUN_DATE, memory_config, node_time_text, set_setting
from .embedding import embed_nodes
from .llm import complete_json
from .service import resolve_chat_model
from .writer import annotate_semantic_merges, apply_payload, session_meta

logger = logging.getLogger(__name__)

DAILY_SYSTEM = """你是记忆整理器，负责每日归档。输入是某一天产生的原始对话节点与事实资料节点，以及当天已经存在的记忆节点，请归纳出值得长期保留的记忆。

要求：
- 只输出总结节点（kind=summary），每个节点标题短、可复用，便于以后去重；
- 如果内容与“当天已有记忆”相同或相近，必须把旧节点 id 填进 merge_into（可补充内容，禁止另建重复节点）；
- 用 inference 关系把“证据节点 id”指向“总结节点的 ref”，reason 说明推理依据（不超过 60 字）；
- 事实资料节点 id 与总结之间用 support 关系，reason 说明它支撑了什么；
- 没有价值的内容不要生成节点，过程稿/中间排查步骤不要写入；
- 每个节点尽量给出稳定的 topic_key（同一主题复用同一 key，便于跨天去重合并）；
- privacy 取 public（默认，可跨会话注入）/ private（仅本会话）/ sensitive（不自动注入），weight 取 0-1。

严格只输出 JSON：
{"nodes": [{"ref": "s1", "kind": "summary", "title": "...", "content": "...", "privacy": "public", "weight": 0.7, "topic_key": "topic:xxx", "merge_into": ""}], "edges": [{"source": "证据节点 id", "target": "s1", "relation": "inference", "reason": "..."}]}"""


def _to_naive_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value
    return value.astimezone(timezone.utc).replace(tzinfo=None)


def day_bounds(day: date) -> tuple[datetime, datetime]:
    local_start = datetime.combine(day, time.min).astimezone()
    local_end = local_start + timedelta(days=1)
    return _to_naive_utc(local_start), _to_naive_utc(local_end)


def collect_day_nodes(db: Session, day: date) -> list[MemoryNode]:
    start, end = day_bounds(day)
    stmt = (
        select(MemoryNode)
        .where(
            MemoryNode.kind.in_(("raw", "tool", "fact")),
            MemoryNode.enabled.is_(True),
            MemoryNode.superseded_by.is_(None),
            MemoryNode.created_at >= start,
            MemoryNode.created_at < end,
        )
        .order_by(MemoryNode.created_at)
    )
    return list(db.scalars(stmt).all())


def collect_day_memories(db: Session, day: date) -> list[MemoryNode]:
    """当天已经存在的记忆节点（供每日整理参考并合并，避免同一批内容归档时重复新建）。"""

    start, end = day_bounds(day)
    stmt = (
        select(MemoryNode)
        .where(
            MemoryNode.kind.in_(("fact", "summary", "task")),
            MemoryNode.enabled.is_(True),
            MemoryNode.superseded_by.is_(None),
            MemoryNode.created_at >= start,
            MemoryNode.created_at < end,
        )
        .order_by(MemoryNode.created_at.desc())
        .limit(200)
    )
    return list(db.scalars(stmt).all())


async def run_daily(
    *,
    model: Model,
    api_key: str,
    day: date | None = None,
) -> dict[str, Any]:
    target_day = day or date.today()

    with SessionLocal() as db:
        run = MemoryJobRun(kind="daily", status="running", note=target_day.isoformat())
        db.add(run)
        db.commit()
        run_id = run.id
        nodes = collect_day_nodes(db, target_day)
        run.scanned = len(nodes)
        db.commit()
        existing_nodes = collect_day_memories(db, target_day)
        items = [
            {
                "id": node.id,
                "kind": node.kind,
                "title": node.title,
                "content": (node.content or "")[:300],
                "time": node_time_text(node),
            }
            for node in nodes
        ]
        existing_items = [
            {
                "id": node.id,
                "kind": node.kind,
                "title": node.title,
                "content": (node.content or "")[:300],
                "time": node_time_text(node),
            }
            for node in existing_nodes
        ]

    if not items:
        with SessionLocal() as db:
            run = db.get(MemoryJobRun, run_id)
            if run is not None:
                run.status = "success"
                run.note = f"{target_day.isoformat()} 没有需要整理的原始数据"
                run.finished_at = utcnow()
                db.commit()
            set_setting(db, SETTING_LAST_RUN_DATE, target_day.isoformat())
        return {"status": "empty", "scanned": 0, "created_nodes": 0, "created_edges": 0}

    existing_block = ""
    if existing_items:
        existing_block = (
            "\n\n当天已有记忆（相同/相近内容请填 merge_into 合并到这些 id，禁止重复新建）：\n"
            + "\n".join(
                f"- id={item['id']} [{item['kind']}] {item['title']}"
                + (f"（记录于 {item['time']}）" if item.get("time") else "")
                + f"\n  内容：{item['content']}"
                for item in existing_items
            )[:4000]
        )
    prompt = (
        f"日期：{target_day.isoformat()}\n节点列表：\n"
        + "\n".join(
            f"- id={item['id']} [{item['kind']}] {item['title']}"
            + (f"（记录于 {item['time']}）" if item.get("time") else "")
            + f"\n  内容：{item['content']}"
            for item in items
        )
        + existing_block
    )

    try:
        payload = await complete_json(
            model=model,
            api_key=api_key,
            system_prompt=DAILY_SYSTEM,
            user_prompt=prompt,
            timeout=120.0,
        )
    except Exception as exc:  # noqa: BLE001
        logger.exception("每日记忆整理调用失败")
        with SessionLocal() as db:
            run = db.get(MemoryJobRun, run_id)
            if run is not None:
                run.status = "error"
                run.note = str(exc)[:500]
                run.finished_at = utcnow()
                db.commit()
        return {"status": "error", "message": str(exc)}

    if not payload:
        with SessionLocal() as db:
            run = db.get(MemoryJobRun, run_id)
            if run is not None:
                run.status = "error"
                run.note = "模型未返回可解析的 JSON"
                run.finished_at = utcnow()
                db.commit()
        return {"status": "error", "message": "模型未返回可解析的 JSON"}

    session_ids = {node.session_id for node in nodes if node.session_id}
    single_session_id = next(iter(session_ids)) if len(session_ids) == 1 else None

    with SessionLocal() as db:
        session_title = session_channel = None
        if single_session_id:
            session_title, session_channel = session_meta(db, single_session_id)
        await annotate_semantic_merges(db, payload)
        applied = apply_payload(
            db,
            payload,
            session_id=single_session_id,
            session_title=session_title,
            session_channel=session_channel,
        )
        # 为本次归档新增的节点生成向量（失败不影响归档）
        try:
            touched_nodes = [
                db.get(MemoryNode, str(item.get("id") or ""))
                for item in applied.get("nodes") or []
                if isinstance(item, dict)
            ]
            await embed_nodes(db, touched_nodes)
        except Exception:  # noqa: BLE001
            logger.exception("每日整理节点向量生成失败")
        run = db.get(MemoryJobRun, run_id)
        if run is not None:
            run.status = "success"
            run.created_nodes = applied["created_nodes"]
            run.created_edges = applied["created_edges"]
            run.note = f"{target_day.isoformat()} 归档完成"
            run.finished_at = utcnow()
            db.commit()
        set_setting(db, SETTING_LAST_RUN_DATE, target_day.isoformat())

    return {
        "status": "success",
        "scanned": len(items),
        "created_nodes": applied["created_nodes"],
        "created_edges": applied["created_edges"],
    }


async def maybe_run_daily() -> None:
    with SessionLocal() as db:
        config = memory_config(db)
        if not config["enabled"]:
            return

        now = datetime.now()
        if now.strftime("%H:%M") < config["daily_time"]:
            return
        if config["last_run_date"] == now.date().isoformat():
            return

        resolved = resolve_chat_model(db)
        if resolved is None:
            logger.info("记忆整理跳过：没有可用的 API 源")
            return
        model, api_key = resolved

    logger.info("开始每日记忆整理：%s", now.date().isoformat())
    await run_daily(model=model, api_key=api_key, day=now.date())


async def scheduler_loop(stop_event: asyncio.Event, interval: float = 30.0) -> None:
    while not stop_event.is_set():
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=interval)
        except asyncio.TimeoutError:
            pass
        if stop_event.is_set():
            break
        try:
            await maybe_run_daily()
        except Exception:  # noqa: BLE001
            logger.exception("每日记忆整理任务异常")
