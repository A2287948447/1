"""定时任务：按设定时间执行指定 prompt，并作为 task 节点纳入知识图谱记忆。

支持三种执行计划（时间均按北京时间解释）：
- once：一次性，在指定日期时间执行一次；
- daily：每天固定时刻执行；
- weekly：每周固定星期几的固定时刻执行。

任务定义同时写入 ``memory_nodes``（kind=task）作为图谱节点，Agent 可以通过工具
创建 / 读取 / 修改 / 删除任务；任务执行结果也会写入同一个专用会话并计入记忆。
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..db import SessionLocal
from ..models import ChatSession, MemoryNode, ScheduledTask, Message, utcnow
from ..workspace import ensure_workspace
from .embedding import embed_nodes
from .graph import (
    channel_from_external_key,
    channel_label,
    normalize_channel,
    to_display_tz,
    upsert_node,
    ensure_edge,
)

logger = logging.getLogger(__name__)

# 与知识图谱展示一致：任务时间统一按北京时间（UTC+8）解释
TASK_TZ = timezone(timedelta(hours=8))
SCHEDULE_TYPES = ("once", "daily", "weekly")
WEEKDAY_LABELS = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")
_WEEKDAY_ALIASES = {
    "周一": 0,
    "星期一": 0,
    "一": 0,
    "monday": 0,
    "mon": 0,
    "周二": 1,
    "星期二": 1,
    "二": 1,
    "tuesday": 1,
    "tue": 1,
    "周三": 2,
    "星期三": 2,
    "三": 2,
    "wednesday": 2,
    "wed": 2,
    "周四": 3,
    "星期四": 3,
    "四": 3,
    "thursday": 3,
    "thu": 3,
    "周五": 4,
    "星期五": 4,
    "五": 4,
    "friday": 4,
    "fri": 4,
    "周六": 5,
    "星期六": 5,
    "六": 5,
    "saturday": 5,
    "sat": 5,
    "周日": 6,
    "周天": 6,
    "星期日": 6,
    "星期天": 6,
    "日": 6,
    "天": 6,
    "sunday": 6,
    "sun": 6,
}


# ---------------------------------------------------------------------------
# 时间工具
# ---------------------------------------------------------------------------


def _naive_utc_now() -> datetime:
    """当前 UTC 时间（naive）。数据库 SQLite 读回的时间也是 naive UTC。"""

    return datetime.now(timezone.utc).replace(tzinfo=None)


def _aware_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _local_from_utc(value: datetime | None) -> datetime | None:
    aware = _aware_utc(value)
    if aware is None:
        return None
    return aware.astimezone(TASK_TZ)


def _utc_naive_from_local(value: datetime) -> datetime:
    if value.tzinfo is None:
        value = value.replace(tzinfo=TASK_TZ)
    return value.astimezone(timezone.utc).replace(tzinfo=None)


def _iso_utc(value: datetime | None) -> str:
    aware = _aware_utc(value)
    return aware.isoformat() if aware else ""


def format_local_time(value: datetime | None) -> str:
    local = _local_from_utc(value)
    if local is None:
        return ""
    return local.strftime("%Y-%m-%d %H:%M")


def parse_run_at(value: Any) -> datetime:
    """解析一次性执行时间，返回 naive UTC；未带时区的时间按北京时间解释。"""

    text = str(value or "").strip()
    if not text:
        raise ValueError("缺少执行时间 run_at")
    normalized = text.replace("Z", "+00:00").replace("/", "-")
    dt: datetime | None = None
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError:
        for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d", "%m-%d %H:%M"):
            try:
                dt = datetime.strptime(normalized, fmt)
                break
            except ValueError:
                continue
    if dt is None:
        raise ValueError(f"无法识别的时间格式：{text}（示例：2025-06-01 09:00）")
    if dt.year == 1900:
        # 支持省略年份的「MM-DD HH:MM」：按当前年份补齐，已过则顺延一年
        now_local = datetime.now(TASK_TZ)
        dt = dt.replace(year=now_local.year)
        if _utc_naive_from_local(dt) <= _naive_utc_now():
            dt = dt.replace(year=now_local.year + 1)
    return _utc_naive_from_local(dt)


def parse_time_of_day(value: Any) -> str:
    text = str(value or "").strip()
    match = re.match(r"^(\d{1,2})[:：](\d{2})$", text)
    if not match:
        raise ValueError(f"无法识别的时间：{text}（请使用 HH:MM，例如 09:00）")
    hour, minute = int(match.group(1)), int(match.group(2))
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"时间超出范围：{text}")
    return f"{hour:02d}:{minute:02d}"


def parse_weekday(value: Any) -> int:
    if isinstance(value, bool):
        raise ValueError("星期格式不正确")
    if isinstance(value, int):
        if 0 <= value <= 6:
            return value
        if value == 7:
            return 6
        raise ValueError("weekday 需为 0（周一）到 6（周日）")
    text = str(value or "").strip().lower()
    if text in _WEEKDAY_ALIASES:
        return _WEEKDAY_ALIASES[text]
    if text.isdigit():
        number = int(text)
        if 0 <= number <= 6:
            return number
        if number == 7:
            return 6
    # 兼容「周五」「每周五」等写法
    for alias, index in _WEEKDAY_ALIASES.items():
        if alias and alias in text:
            return index
    raise ValueError(f"无法识别的星期：{value}（可用：周一 ~ 周日）")


def _next_occurrence(task: ScheduledTask, now_naive_utc: datetime | None = None) -> datetime | None:
    """计算任务在给定时刻之后的下一次执行时间（naive UTC）。"""

    now_utc = now_naive_utc or _naive_utc_now()
    if task.schedule_type == "once":
        run_at = task.run_at
        if run_at is None:
            return None
        return run_at if run_at > now_utc else None

    now_local = _aware_utc(now_utc)
    assert now_local is not None
    local = now_local.astimezone(TASK_TZ)
    try:
        time_text = parse_time_of_day(task.time_of_day)
    except ValueError:
        return None
    hour, minute = (int(part) for part in time_text.split(":"))

    if task.schedule_type == "weekly":
        weekday = task.weekday if task.weekday is not None else 0
        weekday = max(0, min(6, int(weekday)))
        days_ahead = (weekday - local.weekday()) % 7
        candidate = (local + timedelta(days=days_ahead)).replace(
            hour=hour, minute=minute, second=0, microsecond=0
        )
        if candidate <= local:
            candidate += timedelta(days=7)
    else:
        candidate = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if candidate <= local:
            candidate += timedelta(days=1)
    return _utc_naive_from_local(candidate)


def describe_schedule(task: ScheduledTask) -> str:
    if task.schedule_type == "once":
        stamp = format_local_time(task.run_at)
        return f"一次性 · {stamp}（北京时间）" if stamp else "一次性"
    if task.schedule_type == "weekly":
        weekday = task.weekday if task.weekday is not None else 0
        label = WEEKDAY_LABELS[weekday] if 0 <= weekday < len(WEEKDAY_LABELS) else "周一"
        return f"每周{label} {task.time_of_day}（北京时间）"
    return f"每天 {task.time_of_day}（北京时间）"


# ---------------------------------------------------------------------------
# 任务节点（kind=task）
# ---------------------------------------------------------------------------


def _base_title(title: str, prompt: str) -> str:
    text = (title or "").strip()
    if not text:
        first = (prompt or "").strip().splitlines()[0] if (prompt or "").strip() else ""
        text = first[:60] or "未命名任务"
    return text[:120]


def _node_title(task: ScheduledTask) -> str:
    base = _base_title(task.title, task.prompt)
    return f"定时任务：{base}"[:300]


def _node_content(task: ScheduledTask) -> str:
    lines = [
        "定时任务节点",
        f"执行计划：{describe_schedule(task)}",
        f"状态：{'启用' if task.enabled else '停用'}",
        f"下次执行：{format_local_time(task.next_run_at) or '—'}",
    ]
    if task.last_run_at is not None:
        status_text = {
            "success": "成功",
            "error": "失败",
            "running": "执行中",
        }.get(task.last_status or "", task.last_status or "未知")
        lines.append(
            f"上次执行：{format_local_time(task.last_run_at)}（{status_text}，累计 {task.run_count} 次）"
        )
    if task.source_channel:
        lines.append(f"创建来源：{channel_label(task.source_channel)}")
    lines.append("")
    lines.append("Prompt：")
    lines.append((task.prompt or "").strip())
    result_text = (task.last_result or "").strip()
    if result_text:
        lines.append("")
        lines.append("最近结果：")
        lines.append(result_text[:2000])
    return "\n".join(lines)


def _reset_embedding(node: MemoryNode) -> None:
    node.embedding = None
    node.embedding_model = None
    node.embedding_dim = None
    node.embedding_text_hash = None
    node.embedded_at = None


def refresh_task_node(db: Session, task: ScheduledTask) -> MemoryNode | None:
    """把任务定义与最近执行状态同步到对应的 task 记忆节点。"""

    node = db.get(MemoryNode, task.id)
    if node is None:
        return None
    title = _node_title(task)
    content = _node_content(task)
    if node.title != title:
        node.title = title
    if node.content != content:
        node.content = content
        _reset_embedding(node)
        node.updated_at = utcnow()
    if node.kind != "task":
        node.kind = "task"
    db.flush()
    return node


def serialize_task(task: ScheduledTask) -> dict[str, Any]:
    return {
        "id": task.id,
        "node_id": task.id,
        "title": task.title or _base_title(task.title, task.prompt),
        "prompt": task.prompt,
        "schedule_type": task.schedule_type,
        "run_at": _iso_utc(task.run_at),
        "time_of_day": task.time_of_day,
        "weekday": task.weekday,
        "weekday_label": (
            WEEKDAY_LABELS[task.weekday]
            if task.weekday is not None and 0 <= task.weekday < len(WEEKDAY_LABELS)
            else ""
        ),
        "schedule_text": describe_schedule(task),
        "enabled": task.enabled,
        "next_run_at": _iso_utc(task.next_run_at),
        "next_run_text": format_local_time(task.next_run_at),
        "last_run_at": _iso_utc(task.last_run_at),
        "last_run_text": format_local_time(task.last_run_at),
        "last_status": task.last_status,
        "last_result": task.last_result,
        "run_count": task.run_count,
        "session_id": task.session_id or "",
        "source_session_id": task.source_session_id or "",
        "source_channel": task.source_channel or "",
        "created_at": _iso_utc(task.created_at),
        "updated_at": _iso_utc(task.updated_at),
    }


# ---------------------------------------------------------------------------
# 任务增删改查
# ---------------------------------------------------------------------------


def _resolve_schedule(
    *,
    schedule_type: str | None,
    run_at: Any,
    time_of_day: Any,
    weekday: Any,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """校验并规范化任务计划，返回字段与下次执行时间。"""

    raw_type = str(schedule_type or "").strip().lower()
    if raw_type not in SCHEDULE_TYPES:
        if run_at not in (None, ""):
            raw_type = "once"
        elif weekday not in (None, ""):
            raw_type = "weekly"
        elif time_of_day not in (None, ""):
            raw_type = "daily"
        else:
            raise ValueError("请指定执行计划：once（run_at）/ daily（time）/ weekly（time + weekday）")

    now = now_utc or _naive_utc_now()
    result: dict[str, Any] = {
        "schedule_type": raw_type,
        "run_at": None,
        "time_of_day": "",
        "weekday": None,
        "next_run_at": None,
    }
    if raw_type == "once":
        parsed = parse_run_at(run_at)
        if parsed <= now:
            local_text = format_local_time(parsed)
            raise ValueError(f"一次性任务的执行时间必须晚于当前时间（{local_text} 已过）")
        result["run_at"] = parsed
        result["next_run_at"] = parsed
    elif raw_type == "daily":
        parsed_time = parse_time_of_day(time_of_day)
        result["time_of_day"] = parsed_time
        probe = ScheduledTask(
            schedule_type="daily", time_of_day=parsed_time, prompt="", title=""
        )
        result["next_run_at"] = _next_occurrence(probe, now)
    else:
        parsed_time = parse_time_of_day(time_of_day)
        parsed_weekday = parse_weekday(weekday)
        result["time_of_day"] = parsed_time
        result["weekday"] = parsed_weekday
        probe = ScheduledTask(
            schedule_type="weekly",
            time_of_day=parsed_time,
            weekday=parsed_weekday,
            prompt="",
            title="",
        )
        result["next_run_at"] = _next_occurrence(probe, now)
    return result


def create_task(
    db: Session,
    *,
    prompt: str,
    schedule_type: str | None = None,
    run_at: Any = None,
    time_of_day: Any = None,
    weekday: Any = None,
    title: str = "",
    session_id: str | None = None,
) -> ScheduledTask:
    """创建定时任务：建立专用执行会话 + 写入 task 记忆节点 + 任务记录。"""

    prompt_text = (prompt or "").strip()
    if not prompt_text:
        raise ValueError("任务 prompt 不能为空")
    schedule = _resolve_schedule(
        schedule_type=schedule_type,
        run_at=run_at,
        time_of_day=time_of_day,
        weekday=weekday,
    )

    source: ChatSession | None = None
    if session_id:
        source = db.get(ChatSession, session_id)
    source_channel = ""
    notify_key = ""
    if source is not None:
        source_channel = normalize_channel(
            source.channel or channel_from_external_key(source.external_key)
        )
        external_key = (source.external_key or "").strip()
        if external_key.startswith("qq:"):
            notify_key = external_key

    base_title = _base_title(title, prompt_text)
    task_session = ChatSession(
        title=f"定时任务 · {base_title[:40]}"[:200],
        api_source_id=source.api_source_id if source else None,
        model=source.model if source else None,
        system_prompt=source.system_prompt if source else None,
        channel="task",
    )
    db.add(task_session)
    db.flush()
    ensure_workspace(task_session.id)

    node, _ = upsert_node(
        db,
        kind="task",
        title=f"定时任务：{base_title}",
        content="",
        privacy="public",
        weight=0.6,
        session_id=task_session.id,
        session_title=task_session.title,
        session_channel="task",
        dedupe=False,
    )
    task = ScheduledTask(
        id=node.id,
        title=base_title,
        prompt=prompt_text,
        schedule_type=schedule["schedule_type"],
        run_at=schedule["run_at"],
        time_of_day=schedule["time_of_day"],
        weekday=schedule["weekday"],
        enabled=True,
        next_run_at=schedule["next_run_at"],
        session_id=task_session.id,
        source_session_id=source.id if source else None,
        source_channel=source_channel or None,
        notify_external_key=notify_key or None,
    )
    db.add(task)
    db.flush()
    refresh_task_node(db, task)
    db.commit()
    db.refresh(task)
    logger.info(
        "已创建定时任务 %s：%s（下次执行 %s）",
        task.id,
        describe_schedule(task),
        format_local_time(task.next_run_at),
    )
    return task


def update_task(
    db: Session,
    task: ScheduledTask,
    *,
    title: Any = None,
    prompt: Any = None,
    schedule_type: Any = None,
    run_at: Any = None,
    time_of_day: Any = None,
    weekday: Any = None,
    enabled: Any = None,
) -> ScheduledTask:
    """修改任务定义 / 启用状态，并同步图谱节点。"""

    if prompt is not None:
        text = str(prompt).strip()
        if not text:
            raise ValueError("任务 prompt 不能为空")
        task.prompt = text
    if title is not None:
        task.title = _base_title(str(title), task.prompt)

    schedule_touched = any(
        value is not None for value in (schedule_type, run_at, time_of_day, weekday)
    )
    if schedule_touched:
        # 未传入的字段沿用任务现有设置
        next_type = (
            str(schedule_type).strip().lower()
            if schedule_type not in (None, "")
            else task.schedule_type
        )
        if next_type == "once":
            next_run_at = run_at if run_at not in (None, "") else task.run_at
            next_time = ""
            next_weekday = None
        elif next_type == "daily":
            next_run_at = None
            next_time = (
                time_of_day if time_of_day not in (None, "") else task.time_of_day
            )
            next_weekday = None
        else:
            next_run_at = None
            next_time = (
                time_of_day if time_of_day not in (None, "") else task.time_of_day
            )
            next_weekday = (
                weekday if weekday not in (None, "") else task.weekday
            )
        schedule = _resolve_schedule(
            schedule_type=next_type,
            run_at=next_run_at,
            time_of_day=next_time,
            weekday=next_weekday,
        )
        task.schedule_type = schedule["schedule_type"]
        task.run_at = schedule["run_at"]
        task.time_of_day = schedule["time_of_day"]
        task.weekday = schedule["weekday"]
        task.next_run_at = schedule["next_run_at"]

    if enabled is not None:
        task.enabled = bool(enabled)
        if task.enabled:
            if task.schedule_type == "once":
                if task.run_at is None or task.run_at <= _naive_utc_now():
                    raise ValueError("一次性任务的执行时间已过，无法重新启用")
                task.next_run_at = task.run_at
            else:
                task.next_run_at = _next_occurrence(task)

    task.updated_at = utcnow()
    db.flush()
    refresh_task_node(db, task)
    if task.session_id:
        session = db.get(ChatSession, task.session_id)
        if session is not None:
            session.title = f"定时任务 · {_base_title(task.title, task.prompt)[:40]}"[:200]
            node = db.get(MemoryNode, task.id)
            if node is not None:
                node.session_title = session.title
    db.commit()
    db.refresh(task)
    return task


def delete_task(db: Session, task_id: str) -> bool:
    task = db.get(ScheduledTask, task_id)
    node = db.get(MemoryNode, task.id) if task is not None else None
    if task is None and node is None:
        return False
    if node is not None:
        # 删除图谱节点，scheduled_tasks 通过外键级联删除
        db.delete(node)
    elif task is not None:
        db.delete(task)
    db.commit()
    return True


def get_task(db: Session, task_id: str) -> ScheduledTask | None:
    return db.get(ScheduledTask, task_id.strip()) if task_id else None


def list_tasks(db: Session, *, enabled_only: bool = False) -> list[ScheduledTask]:
    stmt = select(ScheduledTask).order_by(ScheduledTask.created_at.desc())
    if enabled_only:
        stmt = stmt.where(ScheduledTask.enabled.is_(True))
    return list(db.scalars(stmt).all())


# ---------------------------------------------------------------------------
# 任务执行
# ---------------------------------------------------------------------------


async def embed_task_node(db: Session, task: ScheduledTask) -> None:
    try:
        node = db.get(MemoryNode, task.id)
        if node is not None:
            await embed_nodes(db, [node])
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001
        logger.exception("定时任务节点向量生成失败")


def _ensure_task_session(db: Session, task: ScheduledTask) -> ChatSession:
    session = db.get(ChatSession, task.session_id) if task.session_id else None
    if session is not None:
        return session
    source = db.get(ChatSession, task.source_session_id) if task.source_session_id else None
    session = ChatSession(
        title=f"定时任务 · {_base_title(task.title, task.prompt)[:40]}"[:200],
        api_source_id=source.api_source_id if source else None,
        model=source.model if source else None,
        system_prompt=source.system_prompt if source else None,
        channel="task",
    )
    db.add(session)
    db.flush()
    ensure_workspace(session.id)
    task.session_id = session.id
    node = db.get(MemoryNode, task.id)
    if node is not None and not node.session_id:
        node.session_id = session.id
        node.session_title = session.title
        node.session_channel = "task"
    db.commit()
    return session


def _parse_sse(chunk: str) -> dict[str, Any] | None:
    for line in (chunk or "").splitlines():
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if not payload:
            continue
        try:
            data = json.loads(payload)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict):
            return data
    return None


async def _run_prompt_in_session(
    db_session_id: str, prompt: str
) -> tuple[str, int | None, str]:
    """在任务专用会话里执行一轮完整 Agent 对话（含工具、记忆检索与写入）。"""

    from ..agent_runtime import AgentConfigError, build_model
    from ..config import settings
    from ..routers.sessions import resolve_source
    from ..streaming import stream_session_reply

    with SessionLocal() as db:
        session = db.get(ChatSession, db_session_id)
        if session is None:
            raise RuntimeError("定时任务的执行会话不存在")
        source = resolve_source(db, session)
        if source is None:
            raise RuntimeError("尚未配置可用的 API 源，无法执行定时任务")
        model_id = session.model or source.default_model
        try:
            model = build_model(
                model_id=model_id,
                api_type=source.api_type,
                base_url=source.base_url,
            )
        except AgentConfigError as exc:
            raise RuntimeError(f"模型配置有误：{exc}") from exc
        api_key = source.api_key
        system_prompt = session.system_prompt
        rows = list(
            db.scalars(
                select(Message)
                .where(Message.session_id == session.id)
                .order_by(Message.id.desc())
                .limit(30)
            ).all()
        )
        rows.reverse()
        history = [(row.role, row.content) for row in rows]
        user_message = Message(session_id=session.id, role="user", content=prompt)
        db.add(user_message)
        session.updated_at = utcnow()
        db.flush()
        user_message_id = user_message.id
        db.commit()

    collected = ""
    done_content = ""
    error_message = ""
    async for chunk in stream_session_reply(
        session_id=db_session_id,
        model=model,
        api_key=api_key,
        history=history,
        prompt=prompt,
        system_prompt=system_prompt,
        user_message_id=user_message_id,
        base_url=settings.public_base_url or "",
    ):
        data = _parse_sse(chunk)
        if not data:
            continue
        event_type = data.get("type")
        if event_type == "delta":
            collected += str(data.get("text") or "")
        elif event_type == "done":
            done_content = str(data.get("content") or "")
        elif event_type == "error":
            error_message = str(data.get("message") or "调用失败")

    reply = (done_content or collected).strip()
    if error_message:
        raise RuntimeError(error_message)
    if not reply:
        raise RuntimeError("模型未返回任何内容")
    return reply, user_message_id, error_message


def _find_raw_node(db: Session, session_id: str, message_id: int | None) -> MemoryNode | None:
    if message_id is None:
        return None
    stmt = (
        select(MemoryNode)
        .where(
            MemoryNode.kind == "raw",
            MemoryNode.session_id == session_id,
            MemoryNode.message_id == message_id,
        )
        .order_by(MemoryNode.created_at.desc())
    )
    return db.scalar(stmt)


def _find_latest_raw_node(db: Session, session_id: str) -> MemoryNode | None:
    """取任务会话里最新的一条原始对话节点（message_id 对不上时兜底）。"""

    stmt = (
        select(MemoryNode)
        .where(
            MemoryNode.kind == "raw",
            MemoryNode.session_id == session_id,
        )
        .order_by(MemoryNode.created_at.desc())
        .limit(1)
    )
    return db.scalar(stmt)


def _link_task_conversation(
    db: Session,
    task_node: MemoryNode,
    raw_node: MemoryNode,
    task_title: str,
) -> None:
    """把定时任务节点与它发起的 Agent 对话（raw 节点）连起来。"""

    ensure_edge(
        db,
        source=task_node,
        target=raw_node,
        relation="reference",
        reason=f"定时任务「{task_title}」的执行对话",
        weight=0.5,
        privacy="private",
    )


async def _notify_result(task: ScheduledTask, reply: str, *, failed: bool = False) -> None:
    key = (task.notify_external_key or "").strip()
    if not key.startswith("qq:"):
        return
    title = _base_title(task.title, task.prompt)
    header = f"【定时任务】{title}"
    body = f"{header}\n\n执行失败：{reply[:1200]}" if failed else f"{header}\n\n{reply}"
    try:
        from ..channels.qq import send_proactive_message

        await send_proactive_message(key, body, workspace_id=task.session_id)
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001
        logger.exception("定时任务结果推送到 QQ 失败")


async def _record_task_failure(task_id: str, message: str) -> None:
    text = (message or "执行失败").strip()[:4000]
    task: ScheduledTask | None = None
    with SessionLocal() as db:
        task = db.get(ScheduledTask, task_id)
        if task is None:
            return
        task.last_run_at = _naive_utc_now()
        task.last_status = "error"
        task.last_result = text
        task.run_count = (task.run_count or 0) + 1
        task.updated_at = utcnow()
        refresh_task_node(db, task)
        db.commit()
        await embed_task_node(db, task)
        snapshot = task
    await _notify_result(snapshot, text, failed=True)


async def execute_task(task_id: str) -> dict[str, Any]:
    """执行一次任务（定时触发或手动立即执行），记录结果并同步节点。"""

    with SessionLocal() as db:
        task = db.get(ScheduledTask, task_id)
        if task is None:
            raise RuntimeError("定时任务不存在")
        session = _ensure_task_session(db, task)
        session_id = session.id
        task_session_id = session.id
        prompt = task.prompt
        title = _base_title(task.title, task.prompt)

    # 先记录为执行中
    with SessionLocal() as db:
        task = db.get(ScheduledTask, task_id)
        if task is not None:
            task.last_status = "running"
            task.last_run_at = _naive_utc_now()
            task.updated_at = utcnow()
            refresh_task_node(db, task)
            db.commit()

    try:
        reply, user_message_id, _ = await _run_prompt_in_session(session_id, prompt)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.exception("定时任务 %s 执行失败", task_id)
        await _record_task_failure(task_id, str(exc))
        return {
            "status": "error",
            "task_id": task_id,
            "message": str(exc),
            "session_id": task_session_id,
        }

    with SessionLocal() as db:
        task = db.get(ScheduledTask, task_id)
        if task is None:
            return {"status": "error", "task_id": task_id, "message": "任务已被删除"}
        task.last_run_at = _naive_utc_now()
        task.last_status = "success"
        task.last_result = reply[:4000]
        task.run_count = (task.run_count or 0) + 1
        task.updated_at = utcnow()

        raw_node = _find_raw_node(db, session_id, user_message_id)
        if raw_node is None:
            raw_node = _find_latest_raw_node(db, session_id)
        task_node = db.get(MemoryNode, task.id)
        if raw_node is not None and task_node is not None:
            _link_task_conversation(
                db,
                task_node,
                raw_node,
                _base_title(task.title, task.prompt),
            )
        refresh_task_node(db, task)
        db.commit()
        await embed_task_node(db, task)
        snapshot = task

    logger.info("定时任务 %s 执行成功：%s", task_id, title)
    await _notify_result(snapshot, reply)
    return {
        "status": "success",
        "task_id": task_id,
        "title": title,
        "reply": reply,
        "session_id": session_id,
    }


async def run_task_now(task_id: str) -> dict[str, Any]:
    """手动立即执行任务（不改变原有下次执行时间）。"""

    with SessionLocal() as db:
        task = db.get(ScheduledTask, task_id)
        if task is None:
            return {"status": "error", "task_id": task_id, "message": "定时任务不存在"}
    return await execute_task(task_id)


def claim_due_tasks(now: datetime | None = None, limit: int = 5) -> list[str]:
    """找出到期任务并推进到下一次执行时间，返回需要执行的任务 id。"""

    now_utc = now or _naive_utc_now()
    claimed: list[str] = []
    with SessionLocal() as db:
        due = list(
            db.scalars(
                select(ScheduledTask)
                .where(
                    ScheduledTask.enabled.is_(True),
                    ScheduledTask.next_run_at.is_not(None),
                    ScheduledTask.next_run_at <= now_utc,
                )
                .order_by(ScheduledTask.next_run_at)
                .limit(limit)
            ).all()
        )
        for task in due:
            if task.schedule_type == "once":
                task.next_run_at = None
                task.enabled = False
            else:
                task.next_run_at = _next_occurrence(task, now_utc)
                if task.next_run_at is not None and task.next_run_at <= now_utc:
                    # 极端情况下（时间配置异常）避免同一任务被反复触发
                    task.next_run_at = now_utc + timedelta(minutes=1)
            task.last_status = "running"
            task.updated_at = utcnow()
            refresh_task_node(db, task)
            claimed.append(task.id)
        db.commit()
    return claimed


async def run_due_tasks(now: datetime | None = None) -> list[dict[str, Any]]:
    claimed = claim_due_tasks(now)
    results: list[dict[str, Any]] = []
    for task_id in claimed:
        try:
            results.append(await execute_task(task_id))
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.exception("定时任务 %s 执行异常", task_id)
            await _record_task_failure(task_id, str(exc))
            results.append({"status": "error", "task_id": task_id, "message": str(exc)})
    return results


async def scheduled_task_loop(stop_event: asyncio.Event, interval: float = 20.0) -> None:
    while not stop_event.is_set():
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=interval)
        except asyncio.TimeoutError:
            pass
        if stop_event.is_set():
            break
        try:
            await run_due_tasks()
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            logger.exception("定时任务调度循环异常")
