"""定时任务的 HTTP 接口（网页端管理 + 手动立即执行）。"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session

from ..db import get_db
from ..memory.tasks import (
    create_task,
    delete_task,
    embed_task_node,
    get_task,
    list_tasks,
    run_task_now,
    serialize_task,
    update_task,
)
from ..schemas import (
    ScheduledTaskCreate,
    ScheduledTaskRead,
    ScheduledTaskRunResult,
    ScheduledTaskUpdate,
)

router = APIRouter(prefix="/api/tasks", tags=["tasks"])


@router.get("", response_model=list[ScheduledTaskRead])
def get_tasks(db: Session = Depends(get_db)) -> list[ScheduledTaskRead]:
    return [ScheduledTaskRead(**serialize_task(task)) for task in list_tasks(db)]


@router.post("", response_model=ScheduledTaskRead, status_code=status.HTTP_201_CREATED)
async def post_task(
    payload: ScheduledTaskCreate, db: Session = Depends(get_db)
) -> ScheduledTaskRead:
    try:
        task = create_task(
            db,
            prompt=payload.prompt,
            title=payload.title,
            schedule_type=payload.schedule_type,
            run_at=payload.run_at,
            time_of_day=payload.time,
            weekday=payload.weekday,
            session_id=payload.session_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    await embed_task_node(db, task)
    return ScheduledTaskRead(**serialize_task(task))


@router.patch("/{task_id}", response_model=ScheduledTaskRead)
async def patch_task(
    task_id: str, payload: ScheduledTaskUpdate, db: Session = Depends(get_db)
) -> ScheduledTaskRead:
    task = get_task(db, task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="定时任务不存在")
    try:
        updated = update_task(
            db,
            task,
            title=payload.title,
            prompt=payload.prompt,
            schedule_type=payload.schedule_type,
            run_at=payload.run_at,
            time_of_day=payload.time,
            weekday=payload.weekday,
            enabled=payload.enabled,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    await embed_task_node(db, updated)
    return ScheduledTaskRead(**serialize_task(updated))


@router.delete("/{task_id}", status_code=status.HTTP_204_NO_CONTENT)
def remove_task(task_id: str, db: Session = Depends(get_db)) -> None:
    if not delete_task(db, task_id):
        raise HTTPException(status_code=404, detail="定时任务不存在")


@router.post("/{task_id}/run", response_model=ScheduledTaskRunResult)
async def run_task(task_id: str) -> ScheduledTaskRunResult:
    result = await run_task_now(task_id)
    if result.get("message") == "定时任务不存在":
        raise HTTPException(status_code=404, detail="定时任务不存在")
    return ScheduledTaskRunResult(**result)
